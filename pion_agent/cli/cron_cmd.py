import socket
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, tzinfo

from pion_agent.apikeys import redact_secrets
from pion_agent.config import redaction_values
from pion_agent.cron.jobs import NO_DELIVERY, JobStore, Origin, Run
from pion_agent.cron.schedule import parse_schedule
from pion_agent.errors import UserFacingError
from pion_agent.grants import chat_grant
from pion_agent.i18n import Lang, resolve_language, t
from pion_agent.identity import Role
from pion_agent.store import Store
from pion_agent.tools.cron import (
    NO_JOB,
    format_job,
    job_timezone,
    manage_job,
    run_message,
)


def register(commands, *, lang: Lang = "zh") -> None:
    parser = commands.add_parser("cron", help=t(lang, "cli.cron"))
    actions = parser.add_subparsers(dest="action", required=True, title=t(lang, 'cron.actions'))
    listing = actions.add_parser("list", help=t(lang, 'cron.list'))
    listing.add_argument("--all", action="store_true", help=t(lang, 'cron.include_completed'))
    add = actions.add_parser("add", help=t(lang, 'cron.add'))
    add.add_argument("--schedule", required=True, metavar=t(lang, 'cron.schedule'))
    add.add_argument("--prompt", required=True, metavar=t(lang, 'cron.prompt'))
    add.add_argument("--name", metavar=t(lang, 'cron.name'))
    add.add_argument("--skill", action="append", default=[], metavar=t(lang, 'cron.skill'))
    add.add_argument("--deliver", metavar=t(lang, 'cron.target'), help=t(lang, 'cron.target_help'))
    for action, help_text in (
        ("show", t(lang, 'cron.show')), ("pause", t(lang, 'cron.pause')),
        ("resume", t(lang, 'cron.resume')), ("remove", t(lang, 'cron.remove')), ("run", t(lang, 'cron.run')),
    ):
        command = actions.add_parser(action, help=help_text)
        command.add_argument("job_id", metavar="ID")


def _target(value, config, identity) -> tuple[str, str, str]:
    lang = resolve_language(config.language)
    if value == "none":
        return NO_DELIVERY
    if value is None:
        home_chat = config.home_chat or next(
            ((owner.channel, owner.chat_id) for owner in identity.owners() if owner.chat_id),
            None,
        )
        if home_chat is None:
            return NO_DELIVERY
        return home_chat[0], "dm", home_chat[1]

    parts = value.split(":", 2)
    if len(parts) != 3 or parts[1] not in ("dm", "group") or not parts[2].strip():
        raise UserFacingError(t(lang, 'cron.target_invalid'))
    channel, kind, chat_id = parts
    if channel not in ("pion", "telegram", "feishu") or not getattr(config, channel).enabled:
        raise UserFacingError(
            t(lang, 'cron.target_disabled')
        )
    return channel, kind, chat_id


def _gateway_running(path) -> bool:
    # CLI 与控制台管理请求共用同步入口，Unix 套接字只需建立连接即可探测。
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(0.5)
        try:
            connection.connect(str(path))
        except OSError:
            return False
    return True


def _line(item: dict) -> str:
    return (
        f"{item['id']}  {item['state']}  {' '.join(item['schedule'].splitlines())}  "
        f"{item['next_run_at'] or '—'}  {' '.join(item['name'].splitlines())}"
    )


def _latest_reply(home, records: list[Run], values) -> str:
    session_id = next((run.session_id for run in records if run.session_id is not None), None)
    try:
        if session_id is None or not home.state_db.is_file():
            return ""
        with closing(Store(home.state_db)) as sessions:
            messages = sessions.messages(session_id)
        content = next(
            (message.get("content") for message in reversed(messages)
             if message.get("role") == "assistant"),
            None,
        )
        if isinstance(content, str) and content.strip():
            return redact_secrets(content, values)
    except (OSError, sqlite3.Error, ValueError, UserFacingError):
        return ""
    return ""


def _show(store: JobStore, job, tz: tzinfo, out, home, config) -> None:
    lang = resolve_language(config.language)
    def when(value: datetime | None) -> str:
        return value.astimezone(tz).isoformat(sep=" ", timespec="seconds") if value else "—"

    item = format_job(job, tz=tz)
    print(_line(item), file=out)
    print(t(lang, 'cron.prompt_value', prompt=job.prompt), file=out)
    print(t(lang, 'cron.skills', skills=', '.join(job.skills) or t(lang, 'cron.none')), file=out)
    print(t(lang, 'cron.delivery', target=item['deliver']), file=out)
    origin = job.origin
    print(t(lang, 'cron.creator', name=origin.sender_name, channel=origin.channel, id=origin.sender_id, role=origin.role),
          file=out)
    records = store.runs(job.id, limit=None)
    if not records:
        print(t(lang, 'cron.no_records'), file=out)
    values = redaction_values(home, config) if records else ()
    for record in records[:10]:
        delivery = t(lang, 'cron.no_delivery') if record.delivery == "none" else record.delivery
        print(
            t(lang, 'cron.record', scheduled=when(record.scheduled_at), started=when(record.started_at), ended=when(record.finished_at), status=record.status, catch_up=t(lang, 'cron.yes') if record.catch_up else t(lang, 'cron.no'), delivery=delivery, detail=redact_secrets(record.detail, values) if record.detail else t(lang, 'cron.none')), file=out,
        )
    reply = _latest_reply(home, records, values)
    if reply:
        suffix = t(lang, 'cron.truncated') if len(reply) > 2000 else ""
        print(t(lang, 'cron.recent_reply', reply=reply[:2000], suffix=suffix), file=out)


def run(args, home, config, identity, out=sys.stdout) -> int:
    lang = resolve_language(config.language)
    store = JobStore(home.cron_dir, max_jobs=config.cron_max_jobs)
    tz = job_timezone(config)
    try:
        if args.action == "list":
            jobs = store.list(include_completed=args.all)
            for job in jobs:
                item = format_job(job, tz=tz)
                suffix = t(lang, 'cron.no_delivery_suffix') if job.deliver == NO_DELIVERY else ""
                print(_line(item) + suffix, file=out)
            if not jobs:
                print(t(lang, 'cron.empty'), file=out)
        elif args.action == "add":
            if not args.prompt.strip() or (args.name is not None and not args.name.strip()):
                raise UserFacingError(t(lang, 'cron.required'))
            now = datetime.now(tz)
            job = store.create(
                name=args.name or args.prompt[:20], prompt=args.prompt,
                schedule=parse_schedule(args.schedule, now=now, tz=tz), skills=args.skill,
                origin=Origin("local", "dm", "local", "local", "本机主人", "owner"),
                deliver=_target(args.deliver, config, identity), now=now,
            )
            print(_line(format_job(job, tz=tz)), file=out)
            if args.skill:
                allowed, _ = chat_grant(config, "dm", "local", "local", Role.OWNER)
                if allowed is not None and (ungranted := sorted(set(args.skill) - allowed)):
                    print(t(lang, 'cron.grants_missing') + "、".join(ungranted), file=out)
            if args.deliver is None and job.deliver == NO_DELIVERY:
                print(
                    t(lang, 'cron.no_home_chat', id=job.id),
                    file=out,
                )
        else:
            job = store.get(args.job_id)
            if job is None:
                raise UserFacingError(NO_JOB)
            if args.action == "show":
                _show(store, job, tz, out, home, config)
            else:
                job = manage_job(store, job, args.action, max_jobs=config.cron_max_jobs)
                print(_line(format_job(job, tz=tz)), file=out)
                if args.action == "remove":
                    print(t(lang, 'cron.removed'), file=out)
                if args.action == "run":
                    print(run_message(job), file=out)
                    if not _gateway_running(home.console_socket):
                        print(t(lang, 'cron.gateway_stopped'), file=out)
    except UserFacingError as error:
        print(error, file=out)
        return 1
    return 0
