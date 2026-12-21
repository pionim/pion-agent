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
from pion_agent.config import load_config, redaction_values
from pion_agent.errors import UserFacingError
from pion_agent.kanban import boards
from pion_agent.kanban.db import KanbanError
from pion_agent.kanban.dispatcher import Dispatcher
from pion_agent.profiles import list_profiles

ARGUMENT_ERROR = "看板命令或参数有误，请用 --help 查看用法。"
_STATES = ("triage", "todo", "ready", "running", "blocked", "review", "done", "archived")


class _LineParser(argparse.ArgumentParser):
    def error(self, message):
        raise KanbanError(ARGUMENT_ERROR)

    def format_help(self):
        return "用法：" + super().format_help().removeprefix("usage: ")


class _HelpRequested(Exception):
    pass


class _Help(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        raise _HelpRequested(parser.format_help())


def _add_help(parser):
    parser.add_argument("-h", "--help", action=_Help, nargs=0, help="显示帮助")


def register(commands):
    _configure(commands.add_parser("kanban", help="管理任务看板"), cli=True)


def _configure(parser, *, cli=False):
    if not cli:
        _add_help(parser)
    parser.add_argument("--board", metavar="名字")
    actions = parser.add_subparsers(dest="action", title="子命令")

    def add(name, *positionals, **kwargs):
        sub = actions.add_parser(name, **({} if cli else {"add_help": False}), **kwargs)
        if not cli:
            _add_help(sub)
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


def _assignee(home, name):
    if name is not None:
        names = [profile.name for profile in _profiles(home)]
        if name not in names:
            raise KanbanError(f"受让的 profile 不存在：{name}；可选：{'、'.join(names)}")
    return name


def _duration(value):
    if value is None:
        return None
    match = re.fullmatch(r"([0-9]{1,19})([mh]?)", value)
    if match:
        seconds = int(match[1]) * {"": 1, "m": 60, "h": 3600}[match[2]]
        if 0 < seconds < 2**63:
            return seconds
    raise KanbanError("最长运行时间须为正整数秒数，或用 m 表示分钟、h 表示小时。")


def _catalog(args, home, out):
    if args.operation == "list":
        if args.name is not None or args.yes:
            raise KanbanError("列出看板不需要名字或确认。")
        print("\n".join(boards.list_boards(home)), file=out)
        return
    if not args.name:
        raise KanbanError("请指定看板名字。")
    if args.operation == "remove" and not args.yes:
        raise KanbanError("请加 --yes 确认删除看板。")
    if args.operation != "remove" and args.yes:
        raise KanbanError("只有删除看板需要 --yes。")
    operation, label = {
        "create": (boards.create_board, "已创建"),
        "use": (boards.use_board, "已切换到"),
        "remove": (boards.remove_board, "已删除"),
    }[args.operation]
    operation(home, args.name)
    print(f"{label}看板 {args.name}", file=out)


def _task_line(task):
    return f"#{task.id} {task.status} {task.assignee or '未指派'} {task.title}"


def _run_line(run):
    return f"#{run.id} {run.kind} {run.status} {run.profile} {run.started_at} {run.summary}"


def _show(board, task_id, out):
    task = board.get(task_id)
    print(_task_line(task), task.body, f"优先级：{task.priority}；工作区：{task.workspace}",
          sep="\n", file=out)
    for label, value in (
        ("租户", task.tenant), ("评审人", task.reviewer), ("阻塞原因", task.block_reason),
        ("结果", task.result), ("交付文件", "、".join(task.artifacts)),
    ):
        if value:
            print(f"{label}：{value}", file=out)
    for label, tasks in (("父任务", board.parents(task_id)), ("子任务", board.children(task_id))):
        for related in tasks:
            print(f"{label} {_task_line(related)} {related.result or ''}".rstrip(), file=out)
    for comment in board.comments(task_id):
        print(f"评论 {comment.author}：{comment.body}", file=out)
    for run in board.runs(task_id):
        print(f"运行 {_run_line(run)}", file=out)


def _log(board, home, task_id, tail, out):
    board.get(task_id)
    if tail is not None and tail <= 0:
        raise KanbanError("日志行数必须大于零。")
    directory = boards.board_dir(home, board.slug) / "logs"
    path = directory / f"{task_id}.log"
    if directory.is_symlink() or path.is_symlink() or not path.is_file():
        raise KanbanError(f"任务 #{task_id} 没有可读取的日志。")
    secret_values = set()
    for profile in _profiles(home):
        secret_values.update(redaction_values(profile.home, load_config(profile.home)))
    with path.open(encoding="utf-8", errors="replace") as log:
        content = log.read() if tail is None else "".join(deque(log, maxlen=tail))
    if content:
        print(redact_secrets(content, secret_values), end="", file=out)
    else:
        print("日志为空。", file=out)


def _mutate(args, board, home, actor, out):
    action = args.action
    if action in {"link", "unlink"}:
        getattr(board, action)(args.parent_id, args.child_id, actor=actor)
        print(f"已更新依赖：#{args.parent_id} → #{args.child_id}", file=out)
    elif action == "comment":
        board.comment(args.task_id, actor, args.body)
        print(f"已评论任务 #{args.task_id}", file=out)
    elif action in {"unblock", "archive"}:
        for task_id in args.task_ids:
            print(_task_line(getattr(board, action)(task_id, actor=actor)), file=out)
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
            parameters = [_assignee(home, None if args.assignee == "none" else args.assignee)]
        print(_task_line(method(args.task_id, *parameters, actor=actor)), file=out)


def _dispatch(args, home, out):
    if args.board is not None:
        raise KanbanError("调度节拍会扫描全部看板，请去掉 --board。")
    config = load_config(home)
    if args.dry_run:
        print("调度预演（待检查的候选任务）：", file=out)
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
                        print(f"{slug} {_task_line(task)}", file=out)
        return
    dispatcher = Dispatcher(home, lambda: config, gateway_socket=home.console_socket)
    result = asyncio.run(dispatcher.run_once())
    print(
        f"调度完成：就绪 {len(result['promoted'])}，启动 {len(result['spawned'])}，"
        f"回收 {len(result['reclaimed'])}，阻塞 {len(result['blocked'])}。",
        file=out,
    )


def _execute(args, home, out, actor, origin):
    action = args.action or "list"
    if action == "boards":
        _catalog(args, home, out)
        return
    if action == "dispatch":
        _dispatch(args, home, out)
        return
    if action in {"subscribe", "unsubscribe"} and origin is None:
        raise KanbanError("订阅操作请在对话中使用 /kanban。")
    with closing(boards.open_board(home, args.board)) as board:
        if action == "create":
            subscriptions = ((*origin, load_config(home).kanban_subscribe_mode),) if origin else ()
            task, created = board.create_task(
                args.title, created_by=actor, body=args.body, assignee=_assignee(home, args.assignee),
                parents=args.parent, priority=args.priority, workspace=args.workspace, triage=args.triage,
                idempotency_key=args.idempotency_key, max_runtime=_duration(args.max_runtime),
                tenant=args.tenant, subscriptions=subscriptions,
            )
            print(f"{'已创建' if created else '已有任务'} {_task_line(task)}", file=out)
        elif action == "list":
            tasks = board.list(status=args.status, assignee=args.assignee,
                               include_archived=args.all, limit=2**63 - 1)
            lines = [_task_line(task) for task in tasks
                     if args.all or args.status or task.status != "done"]
            empty_message = "没有符合条件的任务。"
            if not lines and not args.all and args.status is None and args.assignee is None:
                counts = board.stats()
                hidden = counts["done"] + counts["archived"]
                if hidden:
                    empty_message = f"有 {hidden} 个已完成或已归档的任务，使用 --all 查看。"
            print("\n".join(lines) or empty_message, file=out)
        elif action == "show":
            _show(board, args.task_id, out)
        elif action == "runs":
            print("\n".join(map(_run_line, board.runs(args.task_id))) or "没有运行记录。", file=out)
        elif action == "events":
            if args.task_id is not None:
                board.get(args.task_id)
            events = board.events(task_id=args.task_id, limit=args.limit)
            rows = [f"#{e.id} 任务 #{e.task_id} {e.kind} {e.actor} {e.detail}" for e in events]
            print("\n".join(rows) or "没有事件。", file=out)
        elif action == "log":
            _log(board, home, args.task_id, args.tail, out)
        elif action == "subscribe":
            mode = args.mode or load_config(home).kanban_subscribe_mode
            board.subscribe(args.task_id, *origin, mode)
            print(f"已订阅任务 #{args.task_id}（{mode}）", file=out)
        elif action == "unsubscribe":
            board.get(args.task_id)
            removed = board.unsubscribe(args.task_id, *origin)
            print(f"{'已取消订阅' if removed else '当前对话未订阅'}任务 #{args.task_id}", file=out)
        else:
            _mutate(args, board, home, actor, out)


def run(args, home, out, *, actor: str = "cli", origin: tuple[str, str, str] | None = None) -> int:
    output = StringIO()
    try:
        _execute(args, home, output, actor, origin)
    except UserFacingError as error:
        print(" ".join(str(error).splitlines()), file=out)
        return 1
    except (OSError, sqlite3.Error, subprocess.SubprocessError, OverflowError, ValueError):
        print("看板操作失败，请检查参数、文件权限或数据库状态。", file=out)
        return 1
    out.write(output.getvalue())
    return 0


def run_line(home, line: str, *, actor, origin) -> tuple[int, str]:
    parser = _LineParser(prog="kanban", add_help=False)
    _configure(parser)
    try:
        words = shlex.split(line)
    except ValueError:
        return 1, "看板命令的引号未闭合或转义不完整。\n"
    try:
        args = parser.parse_args(words)
    except _HelpRequested as help_text:
        return 0, str(help_text)
    except KanbanError as error:
        return 1, f"{error}\n"
    out = StringIO()
    code = run(args, home, out, actor=actor, origin=origin)
    return code, out.getvalue()
