from datetime import datetime, tzinfo
from zoneinfo import ZoneInfo

from pion_agent.config import Config, resolve_timezone
from pion_agent.cron.jobs import NO_DELIVERY, Job, JobStore, Origin
from pion_agent.cron.schedule import next_run, parse_schedule
from pion_agent.errors import UserFacingError
from pion_agent.grants import chat_grant
from pion_agent.identity import Role
from pion_agent.tools.registry import Tool, ToolContext

_ACTIONS = ("create", "list", "update", "pause", "resume", "remove", "run")
NO_JOB = "没有这个任务"


class _LocalTimezone(tzinfo):
    """保留系统时区规则，并允许 JobStore 在序列化时深拷贝日期。"""

    def __init__(self, zone: ZoneInfo):
        self._zone = zone

    def __deepcopy__(self, memo):
        return self

    def utcoffset(self, value):
        return self._zone.utcoffset(value)

    def dst(self, value):
        return self._zone.dst(value)

    def tzname(self, value):
        return self._zone.tzname(value)

    def fromutc(self, value):
        return self._zone.fromutc(value.replace(tzinfo=self._zone)).replace(tzinfo=self)


def job_timezone(config: Config) -> tzinfo:
    zone = resolve_timezone(config)
    return _LocalTimezone(zone) if isinstance(zone, ZoneInfo) and zone.key is None else zone


def format_job(job: Job, *, tz: tzinfo | None = None) -> dict:
    when = None
    if job.next_run_at is not None:
        when = (
            job.next_run_at.isoformat() if tz is None
            else job.next_run_at.astimezone(tz).isoformat(sep=" ", timespec="seconds")
        )
    return {
        "id": job.id, "name": job.name, "schedule": job.schedule.text, "state": job.state,
        "next_run_at": when,
        "deliver": "不投递" if job.deliver == NO_DELIVERY else ":".join(job.deliver),
    }


def run_message(job: Job) -> str:
    if job.state == "active":
        return "已标记立即运行，由网关在下一个节拍执行。"
    return "已标记立即运行，任务恢复为启用后由网关在下一个节拍执行。"


def manage_job(store: JobStore, job: Job, action: str, *, max_jobs: int, **changes) -> Job:
    try:
        if action == "remove":
            if not store.remove(job.id):
                raise UserFacingError(NO_JOB)
            return job
        if job.state == "completed" and action in ("pause", "resume") and (
            len(store.list()) >= max_jobs
        ):
            raise UserFacingError(f"定时任务数量已达到上限（{max_jobs}）")
        if action == "pause":
            changes = {"state": "paused"}
        elif action == "resume":
            changes = {"state": "active", "paused_reason": None}
        elif action == "run":
            changes = {"run_now": True}
        return store.update(job.id, **changes)
    except KeyError:
        # 另一个进程可能已删除该任务。
        raise UserFacingError(NO_JOB) from None


def _text(args: dict, field: str) -> str:
    value = args.get(field)
    if not isinstance(value, str) or not value.strip():
        raise UserFacingError(f"{field} 必须是非空字符串")
    return value


def _origin_target(origin: Origin) -> tuple[str, str, str]:
    return origin.channel, origin.chat_kind, origin.chat_id


def _delivery(args: dict, ctx: ToolContext, origin: Origin) -> tuple[str, str, str]:
    deliver = args.get("deliver", "origin")
    if deliver == "none":
        return NO_DELIVERY
    if deliver not in ("origin", "home"):
        raise UserFacingError('deliver 必须是 "origin"、"home" 或 "none"')
    if deliver == "home" and ctx.turn.role is not Role.OWNER:
        raise UserFacingError("只有主人可以把结果投递到主对话")
    if deliver == "origin" and origin.channel != "local":
        return _origin_target(origin)
    gateway = ctx.services.get("gateway")
    home_chat = gateway.home_chat() if gateway is not None else None
    if home_chat is None:
        if deliver == "origin":
            return NO_DELIVERY
        raise UserFacingError("没有主对话，请先在某个渠道里指定主人")
    return home_chat[0], "dm", home_chat[1]


def _fields(args: dict, ctx: ToolContext, origin: Origin, now: datetime) -> dict:
    changes = {field: _text(args, field) for field in ("name", "prompt") if field in args}
    if "schedule" in args:
        text = args["schedule"]
        if not isinstance(text, str):
            raise UserFacingError("schedule 必须是字符串")
        changes["schedule"] = parse_schedule(text, now=now, tz=now.tzinfo)
    if "skills" in args:
        skills = args["skills"]
        if not isinstance(skills, list) or not all(isinstance(skill, str) for skill in skills):
            raise UserFacingError("skills 必须是字符串数组")
        allowed, _ = chat_grant(
            ctx.config, origin.chat_kind, origin.channel, origin.chat_id, Role(origin.role),
        )
        if allowed is not None and (denied := sorted(set(skills) - allowed)):
            raise UserFacingError("本会话未授权这些技能：" + "、".join(denied))
        changes["skills"] = tuple(skills)
    if "deliver" in args:
        changes["deliver"] = _delivery(args, ctx, origin)
    return changes


async def cronjob(args: dict, ctx: ToolContext) -> dict | list[dict]:
    try:
        action = args.get("action")
        if action not in _ACTIONS:
            raise UserFacingError("action 必须是 " + " / ".join(_ACTIONS))
        store: JobStore = ctx.services["cron_jobs"]
        tz = job_timezone(ctx.config)
        turn = ctx.turn
        current = Origin(
            turn.channel, turn.chat_kind, turn.chat_id, turn.sender_id, turn.sender_name,
            turn.role.value,
        )
        all_jobs = turn.role is Role.OWNER and turn.chat_kind == "dm"

        def visible(job: Job) -> bool:
            return all_jobs or _origin_target(job.origin) == _origin_target(current)

        def check_conversation_limit() -> None:
            if turn.role is not Role.OWNER and sum(map(visible, store.list())) >= 5:
                raise UserFacingError("每个对话最多有 5 个未完成的定时任务")

        if action == "list":
            return [
                format_job(job, tz=tz) for job in store.list(include_completed=True) if visible(job)
            ]

        now = datetime.now(tz)
        if action == "create":
            prompt = _text(args, "prompt")
            if "schedule" not in args:
                raise UserFacingError("缺少 schedule")
            fields = _fields({"deliver": "origin"} | args, ctx, current, now)
            check_conversation_limit()
            job = store.create(
                **({"name": prompt[:20], "skills": ()} | fields), origin=current, now=now,
            )
            result = format_job(job, tz=tz)
            if job.deliver == NO_DELIVERY:
                result["message"] = "结果不会主动送达，只记入运行记录。"
            return result

        job = store.get(_text(args, "job_id"))
        if job is None or not visible(job):
            raise UserFacingError(NO_JOB)
        changes = {}
        if action == "update":
            changes = _fields(args, ctx, job.origin, now)
            if schedule := changes.get("schedule"):
                changes["next_run_at"] = schedule.run_at if schedule.kind == "once" else next_run(
                    schedule, after=now, tz=tz,
                )
        if job.state == "completed" and action in ("pause", "resume"):
            check_conversation_limit()
        job = manage_job(store, job, action, max_jobs=ctx.config.cron_max_jobs, **changes)
        result = format_job(job, tz=tz)
        if action == "run":
            result["message"] = run_message(job)
        return result
    except UserFacingError as error:
        return {"error": str(error)}


TOOLS = (
    Tool(
        name="cronjob",
        toolset="cron",
        description=(
            "Manage scheduled jobs. Use a delay (30m), interval (every 2h), ISO timestamp, "
            "or five-field cron expression. Run queues the job for the gateway."
        ),
        parameters={
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {"type": "string", "enum": list(_ACTIONS)},
                "job_id": {"type": "string"},
                "name": {"type": "string"},
                "prompt": {"type": "string"},
                "schedule": {"type": "string"},
                "skills": {"type": "array", "items": {"type": "string"}},
                "deliver": {
                    "type": "string", "enum": ["origin", "home", "none"], "default": "origin",
                    "description": (
                        "origin sends to the current conversation, or to the home chat for "
                        "local conversations. If there is no home chat for a local conversation, "
                        "results are only recorded. home requires an owner and a home chat. "
                        "none records results without sending them."
                    ),
                },
            },
        },
        handler=cronjob,
        available=lambda ctx: ctx.turn.mode == "chat" and "cron_jobs" in ctx.services,
    ),
)
