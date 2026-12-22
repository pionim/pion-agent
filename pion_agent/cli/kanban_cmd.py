"""命令行与聊天共用的看板操作。"""

import argparse
import asyncio
import os
import re
import shlex
import sqlite3
import subprocess
from collections import deque
from contextlib import closing
from io import StringIO

from pion_agent.apikeys import redact_secrets
from pion_agent.config import load_config, profile_language, redaction_values
from pion_agent.errors import UserFacingError
from pion_agent.i18n import Lang, localize_error, t
from pion_agent.kanban import boards
from pion_agent.kanban.db import KanbanError
from pion_agent.kanban.dispatcher import Dispatcher
from pion_agent.profiles import list_profiles

_STATES = ("triage", "todo", "ready", "running", "blocked", "review", "done", "archived")


class _LineParser(argparse.ArgumentParser):
    def __init__(self, *args, lang: Lang = "zh", **kwargs):
        super().__init__(*args, **kwargs)
        self.lang = lang

    def error(self, message):
        raise KanbanError(t(self.lang, "kanban.arguments"))

    def format_help(self):
        help_text = super().format_help()
        return "用法：" + help_text.removeprefix("usage: ") if self.lang == "zh" else help_text


class _HelpRequested(Exception):
    pass


class _Help(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        raise _HelpRequested(parser.format_help())


def _add_help(parser, lang: Lang):
    parser.add_argument("-h", "--help", action=_Help, nargs=0, help=t(lang, 'kanban.help'))


def register(commands, *, lang: Lang = "zh"):
    _configure(commands.add_parser("kanban", help=t(lang, "cli.kanban")), cli=True, lang=lang)


def _configure(parser, *, cli=False, lang: Lang = "zh"):
    if not cli:
        _add_help(parser, lang)
    parser.add_argument("--board", metavar=t(lang, 'kanban.name'))
    actions = parser.add_subparsers(dest="action", title=t(lang, 'kanban.subcommands'))

    def add(name, *positionals, **kwargs):
        sub = actions.add_parser(name, **({} if cli else {"add_help": False}), **kwargs)
        if not cli:
            _add_help(sub, lang)
        for parameter in positionals:
            sub.add_argument(parameter, type=int)
        return sub

    listing = add("list")
    listing.add_argument("--status", choices=_STATES)
    listing.add_argument("--assignee")
    listing.add_argument("--all", action="store_true")
    add("show", "task_id")
    create = add("create")
    create.add_argument("title")
    create.add_argument("--body", default="")
    create.add_argument("--assignee")
    create.add_argument("--parent", action="append", type=int, default=[])
    create.add_argument("--priority", type=int, default=0)
    create.add_argument("--workspace", default="scratch")
    create.add_argument("--triage", action="store_true")
    create.add_argument("--idempotency-key")
    create.add_argument("--max-runtime")
    create.add_argument("--tenant")
    add("assign", "task_id").add_argument("assignee")
    add("comment", "task_id").add_argument("body")
    add("link", "parent_id", "child_id")
    add("unlink", "parent_id", "child_id")
    add("move", "task_id").add_argument("status", choices=_STATES)
    add("block", "task_id").add_argument("--reason", required=True)
    add("request-changes", "task_id").add_argument("--reason", required=True)
    add("complete", "task_id").add_argument("--summary", default="")
    add("approve", "task_id")
    for action in ("unblock", "archive"):
        add(action).add_argument("task_ids", type=int, nargs="+")
    add("runs", "task_id")
    add("log", "task_id").add_argument("--tail", type=int)
    events = add("events")
    events.add_argument("task_id", type=int, nargs="?")
    events.add_argument("--limit", type=int, default=500)
    add("subscribe", "task_id").add_argument("--mode", choices=("notify", "wake", "both"))
    add("unsubscribe", "task_id")
    catalog = add("boards")
    catalog.add_argument("operation", choices=("list", "create", "use", "remove"))
    catalog.add_argument("name", nargs="?")
    catalog.add_argument("--yes", action="store_true")
    add("dispatch").add_argument("--dry-run", action="store_true")
    parser.set_defaults(status=None, assignee=None, all=False)


def _profiles(home):
    return list_profiles({**os.environ, "PION_AGENT_HOME": str(home.base_root)})


def _assignee(home, name, lang: Lang = "zh"):
    if name is not None:
        names = [profile.name for profile in _profiles(home)]
        if name not in names:
            raise KanbanError(t(lang, 'kanban.assignee_missing', name=name, profiles=("、" if lang == "zh" else ", ").join(names)))
    return name


def _duration(value, lang: Lang = "zh"):
    if value is None:
        return None
    match = re.fullmatch(r"([0-9]{1,19})([mh]?)", value)
    if match:
        seconds = int(match[1]) * {"": 1, "m": 60, "h": 3600}[match[2]]
        if 0 < seconds < 2**63:
            return seconds
    raise KanbanError(t(lang, 'kanban.invalid_duration'))


def _catalog(args, home, out, lang: Lang = "zh"):
    if args.operation == "list":
        if args.name is not None or args.yes:
            raise KanbanError(t(lang, 'kanban.list_usage'))
        print("\n".join(boards.list_boards(home)), file=out)
        return
    if not args.name:
        raise KanbanError(t(lang, 'kanban.name_required'))
    if args.operation == "remove" and not args.yes:
        raise KanbanError(t(lang, 'kanban.confirm_remove'))
    if args.operation != "remove" and args.yes:
        raise KanbanError(t(lang, 'kanban.confirm_only_required'))
    operation, label = {
        "create": (boards.create_board, t(lang, 'kanban.created')),
        "use": (boards.use_board, t(lang, 'kanban.selected')),
        "remove": (boards.remove_board, t(lang, 'kanban.removed')),
    }[args.operation]
    operation(home, args.name)
    print(t(lang, 'kanban.board_changed', action=label, name=args.name), file=out)


def _task_line(task, lang: Lang = "zh"):
    return f"#{task.id} {task.status} {task.assignee or t(lang, 'kanban.unassigned')} {task.title}"


def _run_line(run):
    return f"#{run.id} {run.kind} {run.status} {run.profile} {run.started_at} {run.summary}"


def _show(board, task_id, out, lang: Lang = "zh"):
    task = board.get(task_id)
    print(_task_line(task, lang), task.body, t(lang, 'kanban.task_details', priority=task.priority, workspace=task.workspace),
          sep="\n", file=out)
    for label, value in (
        (t(lang, 'kanban.tenant'), task.tenant), (t(lang, 'kanban.reviewer'), task.reviewer), (t(lang, 'kanban.blocked_reason'), task.block_reason),
        (t(lang, 'kanban.result'), task.result), (t(lang, 'kanban.deliverables'), "、".join(task.artifacts)),
    ):
        if value:
            print(f"{label}：{value}", file=out)
    for label, tasks in ((t(lang, 'kanban.parents'), board.parents(task_id)), (t(lang, 'kanban.children'), board.children(task_id))):
        for related in tasks:
            print(f"{label} {_task_line(related, lang)} {related.result or ''}".rstrip(), file=out)
    for comment in board.comments(task_id):
        print(t(lang, 'kanban.comment', author=comment.author, body=comment.body), file=out)
    for run in board.runs(task_id):
        print(t(lang, 'kanban.run', record=_run_line(run)), file=out)


def _log(board, home, task_id, tail, out, lang: Lang = "zh"):
    board.get(task_id)
    if tail is not None and tail <= 0:
        raise KanbanError(t(lang, 'kanban.log_limit'))
    directory = boards.board_dir(home, board.slug) / "logs"
    path = directory / f"{task_id}.log"
    if directory.is_symlink() or path.is_symlink() or not path.is_file():
        raise KanbanError(t(lang, 'kanban.no_log', id=task_id))
    secret_values = set()
    for profile in _profiles(home):
        secret_values.update(redaction_values(profile.home, load_config(profile.home)))
    with path.open(encoding="utf-8", errors="replace") as log:
        content = log.read() if tail is None else "".join(deque(log, maxlen=tail))
    if content:
        print(redact_secrets(content, secret_values), end="", file=out)
    else:
        print(t(lang, 'kanban.empty_log'), file=out)


def _mutate(args, board, home, actor, out, lang: Lang = "zh"):
    action = args.action
    if action in {"link", "unlink"}:
        getattr(board, action)(args.parent_id, args.child_id, actor=actor)
        print(t(lang, 'kanban.dependency_changed', parent=args.parent_id, child=args.child_id), file=out)
    elif action == "comment":
        board.comment(args.task_id, actor, args.body)
        print(t(lang, 'kanban.commented', id=args.task_id), file=out)
    elif action in {"unblock", "archive"}:
        for task_id in args.task_ids:
            print(_task_line(getattr(board, action)(task_id, actor=actor), lang), file=out)
    else:
        method, values = {
            "assign": (board.assign, ("assignee",)),
            "move": (board.move, ("status",)),
            "block": (board.block, ("reason",)),
            "complete": (board.complete, ("summary",)),
            "approve": (board.approve, ()),
            "request-changes": (board.request_changes, ("reason",)),
        }[action]
        parameters = [getattr(args, key) for key in values]
        if action == "assign":
            parameters = [_assignee(home, None if args.assignee == "none" else args.assignee, lang)]
        print(_task_line(method(args.task_id, *parameters, actor=actor), lang), file=out)


def _dispatch(args, home, out, lang: Lang = "zh"):
    if args.board is not None:
        raise KanbanError(t(lang, 'kanban.dispatch_scope'))
    config = load_config(home)
    if args.dry_run:
        print(t(lang, 'kanban.dry_run'), file=out)
        for slug in boards.list_boards(home):
            if not (boards.board_dir(home, slug) / "board.db").is_file():
                continue
            with closing(boards.open_board(home, slug)) as board:
                for task in board.list(limit=2**63 - 1):
                    ready = task.status == "ready" and task.assignee
                    promotable = task.status == "todo" and all(
                        parent.status in {"done", "archived"} for parent in board.parents(task.id)
                    )
                    reviewable = (config.kanban_auto_review and task.status == "review"
                                  and task.reviewer and task.current_run is None)
                    if ready or promotable or reviewable:
                        print(f"{slug} {_task_line(task, lang)}", file=out)
        return
    dispatcher = Dispatcher(home, lambda: config, gateway_socket=home.console_socket)
    result = asyncio.run(dispatcher.run_once())
    print(
        t(lang, 'kanban.dispatch_result', ready=len(result['promoted']), started=len(result['spawned']), reclaimed=len(result['reclaimed']), blocked=len(result['blocked'])),
        file=out,
    )


def _execute(args, home, out, actor, origin, lang: Lang = "zh"):
    action = args.action or "list"
    if action == "boards":
        _catalog(args, home, out, lang)
        return
    if action == "dispatch":
        _dispatch(args, home, out, lang)
        return
    if action in {"subscribe", "unsubscribe"} and origin is None:
        raise KanbanError(t(lang, 'kanban.subscription_scope'))
    with closing(boards.open_board(home, args.board)) as board:
        if action == "create":
            subscriptions = ((*origin, load_config(home).kanban_subscribe_mode),) if origin else ()
            task, created = board.create_task(
                args.title, created_by=actor, body=args.body, assignee=_assignee(home, args.assignee, lang),
                parents=args.parent, priority=args.priority, workspace=args.workspace, triage=args.triage,
                idempotency_key=args.idempotency_key, max_runtime=_duration(args.max_runtime, lang),
                tenant=args.tenant, subscriptions=subscriptions,
            )
            print(f"{t(lang, 'kanban.task_created') if created else t(lang, 'kanban.task_exists')} {_task_line(task, lang)}", file=out)
        elif action == "list":
            tasks = board.list(status=args.status, assignee=args.assignee,
                               include_archived=args.all, limit=2**63 - 1)
            lines = [_task_line(task, lang) for task in tasks
                     if args.all or args.status or task.status != "done"]
            empty_message = t(lang, 'kanban.no_tasks')
            if not lines and not args.all and args.status is None and args.assignee is None:
                counts = board.stats()
                hidden = counts["done"] + counts["archived"]
                if hidden:
                    empty_message = t(lang, 'kanban.hidden_tasks', count=hidden)
            print("\n".join(lines) or empty_message, file=out)
        elif action == "show":
            _show(board, args.task_id, out, lang)
        elif action == "runs":
            print("\n".join(map(_run_line, board.runs(args.task_id))) or t(lang, 'kanban.no_runs'), file=out)
        elif action == "events":
            if args.task_id is not None:
                board.get(args.task_id)
            events = board.events(task_id=args.task_id, limit=args.limit)
            rows = [t(lang, 'kanban.event', id=e.id, task=e.task_id, kind=e.kind, actor=e.actor, detail=e.detail) for e in events]
            print("\n".join(rows) or t(lang, 'kanban.no_events'), file=out)
        elif action == "log":
            _log(board, home, args.task_id, args.tail, out, lang)
        elif action == "subscribe":
            mode = args.mode or load_config(home).kanban_subscribe_mode
            board.subscribe(args.task_id, *origin, mode)
            print(t(lang, 'kanban.subscribed', id=args.task_id, mode=mode), file=out)
        elif action == "unsubscribe":
            board.get(args.task_id)
            removed = board.unsubscribe(args.task_id, *origin)
            print(t(lang, 'kanban.unsubscribed', state=t(lang, 'kanban.removed_subscription') if removed else t(lang, 'kanban.no_subscription'), id=args.task_id), file=out)
        else:
            _mutate(args, board, home, actor, out, lang)


def run(args, home, out, *, actor: str = "cli", origin: tuple[str, str, str] | None = None) -> int:
    lang = profile_language(home)
    output = StringIO()
    try:
        _execute(args, home, output, actor, origin, lang)
    except UserFacingError as error:
        print(" ".join(localize_error(lang, error).splitlines()), file=out)
        return 1
    except (OSError, sqlite3.Error, subprocess.SubprocessError, OverflowError, ValueError):
        print(t(lang, 'kanban.error'), file=out)
        return 1
    out.write(output.getvalue())
    return 0


def run_line(home, line: str, *, actor, origin) -> tuple[int, str]:
    lang = profile_language(home)
    parser = _LineParser(prog="kanban", add_help=False, lang=lang)
    _configure(parser, lang=lang)
    try:
        words = shlex.split(line)
    except ValueError:
        return 1, t(lang, 'kanban.invalid_quote')
    try:
        args = parser.parse_args(words)
    except _HelpRequested as help_text:
        return 0, str(help_text)
    except KanbanError as error:
        return 1, f"{error}\n"
    out = StringIO()
    code = run(args, home, out, actor=actor, origin=origin)
    return code, out.getvalue()
