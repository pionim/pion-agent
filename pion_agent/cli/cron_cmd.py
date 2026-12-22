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
from pion_agent.identity import Role
from pion_agent.store import Store
from pion_agent.tools.cron import (
    NO_JOB,
    format_job,
    job_timezone,
    manage_job,
    run_message,
)


def register(commands) -> None:
    parser = commands.add_parser("cron", help="管理定时任务")
    actions = parser.add_subparsers(dest="action", required=True, title="操作")
    listing = actions.add_parser("list", help="列出定时任务")
    listing.add_argument("--all", action="store_true", help="包括已完成的任务")
    add = actions.add_parser("add", help="创建定时任务")
    add.add_argument("--schedule", required=True, metavar="时间")
    add.add_argument("--prompt", required=True, metavar="提示词")
    add.add_argument("--name", metavar="名字")
    add.add_argument("--skill", action="append", default=[], metavar="名字")
    add.add_argument("--deliver", metavar="目标", help="渠道:dm|group:对话标识，或 none（不投递）")
    for action, help_text in (
        ("show", "查看任务详情与最近的运行记录"), ("pause", "暂停"),
        ("resume", "恢复"), ("remove", "删除"), ("run", "标记立即运行"),
    ):
        command = actions.add_parser(action, help=help_text)
        command.add_argument("job_id", metavar="ID")


def _target(value, config, identity) -> tuple[str, str, str]:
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
        raise UserFacingError("--deliver 的格式应为 渠道:dm|group:对话标识，或使用 --deliver none")
    channel, kind, chat_id = parts
    if channel not in ("pion", "telegram", "feishu") or not getattr(config, channel).enabled:
        raise UserFacingError(
            "--deliver 必须指定已启用的Pion IM、飞书或 Telegram 渠道，也可用 --deliver none"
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
    def when(value: datetime | None) -> str:
        return value.astimezone(tz).isoformat(sep=" ", timespec="seconds") if value else "—"

    item = format_job(job, tz=tz)
    print(_line(item), file=out)
    print(f"提示词：{job.prompt}", file=out)
    print(f"技能：{', '.join(job.skills) or '无'}", file=out)
    print(f"投递目标：{item['deliver']}", file=out)
    origin = job.origin
    print(f"创建者：{origin.sender_name}（{origin.channel}:{origin.sender_id}，{origin.role}）",
          file=out)
    records = store.runs(job.id, limit=None)
    if not records:
        print("还没有运行记录", file=out)
    values = redaction_values(home, config) if records else ()
    for record in records[:10]:
        delivery = "不投递" if record.delivery == "none" else record.delivery
        print(
            f"计划 {when(record.scheduled_at)} · 开始 {when(record.started_at)} · "
            f"结束 {when(record.finished_at)} · 状态 {record.status} · "
            f"补跑 {'是' if record.catch_up else '否'} · 投递 {delivery} · "
            f"说明 {redact_secrets(record.detail, values) if record.detail else '无'}", file=out,
        )
    reply = _latest_reply(home, records, values)
    if reply:
        suffix = "\n…（已截断）" if len(reply) > 2000 else ""
        print(f"最近运行的回复：\n{reply[:2000]}{suffix}", file=out)


def run(args, home, config, identity, out=sys.stdout) -> int:
    store = JobStore(home.cron_dir, max_jobs=config.cron_max_jobs)
    tz = job_timezone(config)
    try:
        if args.action == "list":
            jobs = store.list(include_completed=args.all)
            for job in jobs:
                item = format_job(job, tz=tz)
                suffix = "  不投递" if job.deliver == NO_DELIVERY else ""
                print(_line(item) + suffix, file=out)
            if not jobs:
                print("还没有定时任务", file=out)
        elif args.action == "add":
            if not args.prompt.strip() or (args.name is not None and not args.name.strip()):
                raise UserFacingError("--prompt 与 --name 需要非空文字")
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
                    print("本机定时任务未授权这些技能：" + "、".join(ungranted), file=out)
            if args.deliver is None and job.deliver == NO_DELIVERY:
                print(
                    f"没有主对话，结果只记入运行记录，可用 pion-agent cron show {job.id} 查看。",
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
                    print("已删除定时任务", file=out)
                if args.action == "run":
                    print(run_message(job), file=out)
                    if not _gateway_running(home.console_socket):
                        print("网关未运行，任务会在网关启动后执行", file=out)
    except UserFacingError as error:
        print(error, file=out)
        return 1
    return 0
