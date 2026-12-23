from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from hashlib import blake2b
from typing import TYPE_CHECKING

from pion_agent.agent import TurnContext, TurnSink
from pion_agent.apikeys import redact_secrets
from pion_agent.approval import _cron_delivery
from pion_agent.config import group_toolsets_for, resolve_timezone
from pion_agent.errors import UserFacingError
from pion_agent.grants import skill_grant
from pion_agent.i18n import resolve_language, t
from pion_agent.identity import Role
from pion_agent.skills import SkillError

from .jobs import NO_DELIVERY, Job, JobStore, Run
from .schedule import next_run

if TYPE_CHECKING:
    from pion_agent.cli.main import Runtime
    from pion_agent.gateway import Gateway

_logger = logging.getLogger(__name__)


@dataclass
class _RunSink(TurnSink):
    note: str | None = None

    async def on_text(self, delta: str) -> None:
        # 使用 TurnResult.text 投递正文，避免把推理或空回复占位文字发出去。
        pass

    async def on_finish(self, *, note: str | None) -> None:
        self.note = note


@dataclass
class _ActiveRun:
    run: Run
    cancel: asyncio.Event
    task: asyncio.Task[None]


def _disk_time(value: datetime) -> datetime:
    # JobStore 深拷贝记录，系统时区可能来自不可复制的 ZoneInfo.from_file。
    return value.astimezone(timezone(value.utcoffset()))


def _latest_due(job: Job, now: datetime, tz: tzinfo) -> datetime:
    first = job.next_run_at.astimezone(UTC)
    if job.schedule.kind == "once":
        return first
    if job.schedule.kind == "interval":
        interval = timedelta(seconds=job.schedule.seconds)
        return first + ((now - first) // interval) * interval

    # 在 UTC 时间线上找最后一个仍有到期项的分钟，避免逐次遍历长时间停机。
    minute = timedelta(minutes=1)
    low, high = 0, (now - first) // minute
    latest = first
    while low < high:
        middle = (low + high) // 2
        candidate = next_run(job.schedule, after=first + middle * minute, tz=tz)
        if candidate is not None and candidate <= now:
            latest = candidate
            low = middle + 1
        else:
            high = middle
    return latest


def _stagger(job: Job, slot: datetime, limit: int) -> timedelta:
    key = f"{job.id}:{slot.astimezone(UTC).isoformat()}".encode()
    value = int.from_bytes(blake2b(key, digest_size=8).digest(), "big")
    return timedelta(seconds=1 + value % limit)


def _eligible_at(job: Job, slot: datetime, limit: int, tz: tzinfo) -> datetime:
    slot = slot.astimezone(UTC)
    upcoming = next_run(job.schedule, after=slot, tz=tz)
    if upcoming is not None:
        gap = upcoming.astimezone(UTC) - slot
        limit = min(limit, max(0, (gap - timedelta(microseconds=1)) // timedelta(seconds=1)))
    return slot + _stagger(job, slot, limit) if limit else slot


class Scheduler:
    def __init__(
        self, runtime: Runtime, gateway: Gateway, jobs: JobStore, *,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ):
        self._runtime = runtime
        self._gateway = gateway
        self._jobs = jobs
        self._clock = clock if clock is not None else self._local_now
        self._sleep = sleep if sleep is not None else asyncio.sleep
        self._loop: asyncio.Task[None] | None = None
        self._active: dict[str, _ActiveRun] = {}
        self._stopping = False

    def _local_now(self) -> datetime:
        return datetime.now(resolve_timezone(self._runtime.config))

    async def start(self) -> None:
        if self._loop is not None:
            return
        self._stopping = False
        now = _disk_time(self._clock())
        self._jobs.interrupt_stale_runs(now=now)
        cutoff = now.astimezone(UTC) - timedelta(days=30)
        for job in self._jobs.list(include_completed=True):
            if (
                job.state == "completed" and job.schedule.kind == "once"
                and job.last_run_at is not None and job.last_run_at < cutoff
            ):
                runs = self._jobs.runs(job.id, limit=1)
                finished_at = runs[0].finished_at if runs else job.last_run_at
                if finished_at is not None and finished_at < cutoff:
                    self._jobs.remove(job.id)
        await self.tick()
        self._loop = asyncio.create_task(self._run_loop(), name="cron-scheduler")

    async def _run_loop(self) -> None:
        while True:
            await self._sleep(self._runtime.config.cron_tick_seconds)
            try:
                await self.tick()
            except (OSError, UserFacingError):
                _logger.warning("无法处理定时任务文件，将在下一节拍重试")

    async def stop(self) -> None:
        self._stopping = True
        loop, self._loop = self._loop, None
        if loop is not None:
            loop.cancel()
        active = tuple(self._active.values())
        for entry in active:
            entry.cancel.set()
            entry.task.cancel()
        tasks = [entry.task for entry in active]
        if loop is not None:
            tasks.append(loop)
        await asyncio.gather(*tasks, return_exceptions=True)
        # 任务若在协程首次执行前就被取消，也要结清已经认领的记录。
        for entry in active:
            if entry.task.cancelled():
                self._finish(entry.run, status="interrupted", detail=t(resolve_language(self._runtime.config.language), "cron_notice.interrupted"))

    async def wait_idle(self) -> None:
        while self._active:
            await asyncio.gather(*(asyncio.shield(entry.task) for entry in self._active.values()))

    async def tick(self) -> None:
        config = self._runtime.config
        lang = resolve_language(config.language)
        if self._stopping or not config.cron_enabled:
            return
        tz = resolve_timezone(config)
        now = self._clock().astimezone(UTC)
        catch_up_window = timedelta(seconds=2 * config.cron_tick_seconds)
        notices = []
        jobs = sorted(self._jobs.list(), key=lambda job: job.next_run_at or now)
        for job in jobs:
            if job.state != "active":
                continue
            first = job.next_run_at
            due = first is not None and first <= now
            limit = 0
            eligible_at = first
            if due and config.cron_stagger_seconds and job.schedule.kind != "once":
                limit = min(config.cron_stagger_seconds, 2 * config.cron_tick_seconds)
                eligible_at = _eligible_at(job, first, limit, tz)
                due = eligible_at <= now
            catch_up = due and now - eligible_at > catch_up_window
            scheduled = _latest_due(job, now, tz) if catch_up else (first if due else now)
            if catch_up and limit and _eligible_at(job, scheduled, limit, tz) > now:
                # Keep the missed slots pending until the newest slot can be claimed.
                due, catch_up, scheduled = False, False, now
            if not (due or job.run_now):
                continue
            overlapping = job.id in self._active
            if not overlapping and len(self._active) >= config.cron_max_parallel:
                continue
            try:
                role = self._creator_role(job)
                if role is Role.UNKNOWN:
                    reason = t(lang, 'cron_notice.group_unapproved') if job.origin.chat_kind == "group" else t(lang, 'cron_notice.creator_unapproved')
                    self._jobs.update(job.id, state="paused", paused_reason=reason, run_now=False)
                    notices.append(t(lang, 'cron_notice.paused_notice', name=job.name, reason=reason))
                    continue

                scheduled = _disk_time(scheduled.astimezone(tz))
                changes = {"run_now": False}
                if due:
                    upcoming = next_run(
                        job.schedule, after=now if catch_up and not limit else scheduled, tz=tz,
                    )
                    changes["next_run_at"] = None if upcoming is None else _disk_time(upcoming)
                    if job.schedule.kind == "once":
                        changes["state"] = "completed"
                self._jobs.update(job.id, **changes)
                started = _disk_time(self._clock().astimezone(tz))
                if overlapping and not catch_up:
                    self._jobs.record_skip(job, scheduled_at=scheduled, at=started, detail=t(lang, "cron_notice.overlap"))
                    continue
                run = self._jobs.start_run(
                    job, scheduled_at=scheduled, started_at=started, catch_up=catch_up,
                )
                if overlapping:
                    self._finish(run, status="skipped", detail=t(lang, "cron_notice.overlap"))
                    continue
            except KeyError:
                # 另一个进程可能刚删除这个任务。
                if self._jobs.get(job.id) is None:
                    continue
                raise
            cancel = asyncio.Event()
            task = asyncio.create_task(self._run(job, run, role, cancel), name=f"cron:{job.id}")
            self._active[job.id] = _ActiveRun(run, cancel, task)
            task.add_done_callback(lambda done, job_id=job.id: self._done(job_id, done))

        for notice in notices:
            if self._stopping:
                break
            if await self._send(self._gateway.home_chat(), notice) is None:
                _logger.warning("无法投递定时任务暂停通知")

    def _done(self, job_id: str, task: asyncio.Task[None]) -> None:
        del self._active[job_id]
        if not task.cancelled() and task.exception() is not None:
            _logger.warning("无法写入定时任务运行结果")

    def _creator_role(self, job: Job) -> Role:
        origin = job.origin
        if origin.chat_kind == "group":
            approved = self._runtime.identity.group_approved(origin.channel, origin.chat_id)
            return Role.RESTRICTED if approved else Role.UNKNOWN
        return self._gateway.role_of(origin.channel, origin.sender_id)

    def _turn(self, job: Job, run: Run, role: Role) -> TurnContext:
        channel, _, chat_id = job.deliver
        origin = job.origin
        toolsets = None
        if origin.chat_kind == "group":
            config = self._runtime.config
            toolsets = frozenset(group_toolsets_for(config, origin.channel, origin.chat_id))
        return TurnContext(
            f"cron:{job.id}:{run.run_id}", channel, chat_id, role, f"定时任务 {job.name}",
            sender_id=origin.sender_id, chat_kind=origin.chat_kind, mode="cron", toolsets=toolsets,
            grant_chat=(origin.channel, origin.chat_id),
        )

    def _prompt(self, job: Job, ctx: TurnContext) -> str:
        library = self._runtime._services["skills"].with_allowed(
            skill_grant(ctx, self._runtime.config),
        )
        parts = []
        for name in job.skills:
            try:
                parts.append(library.read(name))
            except (OSError, SkillError):
                parts.append(f"技能 {name} 不可用")
        return "\n\n".join([*parts, job.prompt])

    async def _run(self, job: Job, run: Run, role: Role, cancel: asyncio.Event) -> None:
        lang = resolve_language(self._runtime.config.language)
        status, detail, delivery, session_id = "interrupted", t(lang, "cron_notice.interrupted"), "none", None
        ctx = self._turn(job, run, role)
        sink = _RunSink()
        approvals = self._runtime._services.get("approvals")
        kind = None if job.deliver == NO_DELIVERY else job.deliver[1]
        scope = _cron_delivery.set((kind, lambda: self._valid_target(job.deliver)))
        try:
            try:
                result = await self._runtime.agent.run_turn(ctx, self._prompt(job, ctx), sink, cancel)
                status, text = result.status, result.text
                detail = redact_secrets(
                    sink.note or t(lang, 'cron_notice.turn_failed'), self._runtime.console_secrets,
                ) if status == "error" else ""
            except Exception:  # noqa: BLE001 — 单次运行失败不能停止调度器。
                status, text, detail = "error", "", t(lang, 'cron_notice.turn_failed')
            finally:
                session = self._runtime.store.current_session(ctx.conversation_key)
                if session is not None:
                    session_id = session.id
                denials = approvals.take_denials(session_id) if approvals and session else []

            if status == "cancelled" or cancel.is_set():
                status, detail = "interrupted", t(lang, "cron_notice.interrupted")
                return
            if status == "error":
                text = t(lang, 'cron_notice.failed', detail=detail)
            if denials:
                status = "denied"
                detail = "\n".join(filter(None, [detail, *denials]))
                reply = text.strip()
                if reply == "[SILENT]":
                    reply = ""
                text = "\n\n".join(filter(None, [
                    reply, t(lang, 'cron_notice.denied') + "\n".join(denials),
                ]))
            delivery = await self._deliver(job, text)
        except asyncio.CancelledError:
            status, detail, delivery = "interrupted", t(lang, "cron_notice.interrupted"), "none"
            raise
        finally:
            _cron_delivery.reset(scope)
            self._finish(
                run, status=status, delivery=delivery, detail=detail, session_id=session_id,
            )

    def _finish(self, run: Run, *, status, detail, delivery="none", session_id=None) -> None:
        self._jobs.finish_run(
            run, finished_at=_disk_time(self._clock()), status=status, delivery=delivery,
            detail=detail, session_id=session_id,
        )

    def _valid_target(self, target: tuple[str, str, str]) -> bool:
        channel, kind, chat_id = target
        return bool(chat_id and self._gateway.channel(channel) is not None and (
            kind != "group" or self._runtime.identity.group_approved(channel, chat_id)
        ))

    async def _deliver(self, job: Job, text: str) -> str:
        lang = resolve_language(self._runtime.config.language)
        text = text.strip()
        if not text or text == "[SILENT]":
            return "silent"
        if job.deliver == NO_DELIVERY:
            return "none"
        text = t(lang, 'cron_notice.delivery', name=job.name, text=text)
        channel, _, chat_id = job.deliver
        if self._valid_target(job.deliver):
            sent = await self._send((channel, chat_id), text)
            if sent is not None:
                return "sent" if sent else "silent"
        sent = await self._send(self._gateway.home_chat(), t(lang, 'cron_notice.fallback', text=text))
        if sent is not None:
            return "fallback" if sent else "silent"
        _logger.warning("无法投递定时任务结果")
        return "failed"

    async def _send(self, target: tuple[str, str] | None, text: str) -> bool | None:
        # False 表示钩子已丢弃，只有不可用的渠道才应尝试备用目标。
        if target is None or self._gateway.channel(target[0]) is None:
            return None
        try:
            return await self._gateway.send_text(*target, text)
        except Exception:  # noqa: BLE001 — 渠道发送失败时尝试备用目标。
            return None
