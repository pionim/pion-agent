from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Literal

from pion_agent.errors import UserFacingError
from pion_agent.paths import _mkdir_private

from .schedule import Schedule, _cron, next_run

_JOB_ID = re.compile(r"[0-9a-f]{8}")
_MAX_RUNS = 100
_JOB_READ_ERROR = "无法读取定时任务文件"
_RUN_READ_ERROR = "无法读取定时任务运行记录"
NO_DELIVERY = ("", "dm", "")


@dataclass(frozen=True)
class Origin:
    channel: str
    chat_kind: str
    chat_id: str
    sender_id: str
    sender_name: str
    role: str


@dataclass(frozen=True)
class Job:
    id: str
    name: str
    prompt: str
    schedule: Schedule
    skills: tuple[str, ...]
    origin: Origin
    deliver: tuple[str, str, str]
    state: Literal["active", "paused", "completed"]
    next_run_at: datetime | None
    run_now: bool
    created_at: datetime
    last_run_at: datetime | None
    last_status: str | None
    paused_reason: str | None


@dataclass(frozen=True)
class Run:
    run_id: str
    job_id: str
    scheduled_at: datetime
    started_at: datetime
    finished_at: datetime | None
    status: Literal["running", "ok", "error", "denied", "interrupted", "skipped"]
    catch_up: bool
    delivery: Literal["sent", "silent", "fallback", "failed", "none"]
    detail: str
    session_id: int | None


def _timestamp(value: str) -> datetime:
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError
    return result


def _optional_timestamp(value: str | None) -> datetime | None:
    return None if value is None else _timestamp(value)


def _iso(value: datetime) -> str:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError
    return value.isoformat()


def _json(record: Job | Run) -> str:
    return json.dumps(asdict(record), default=_iso, ensure_ascii=False, allow_nan=False)


def _read_schedule(data: dict) -> Schedule:
    schedule = Schedule(**data)
    if not isinstance(schedule.text, str) or not schedule.text:
        raise ValueError
    if schedule.kind == "once" and schedule.seconds is None and schedule.expr is None:
        return replace(schedule, run_at=_timestamp(schedule.run_at))
    if (
        schedule.kind == "interval" and schedule.run_at is None and schedule.expr is None
        and type(schedule.seconds) is int and schedule.seconds >= 60
    ):
        return schedule
    if (
        schedule.kind == "cron" and schedule.run_at is None and schedule.seconds is None
        and isinstance(schedule.expr, str)
    ):
        _cron(schedule.expr)
        return schedule
    raise ValueError


def _read_job(data: dict) -> Job:
    job = Job(**data)
    origin = Origin(**job.origin)
    if (
        not _JOB_ID.fullmatch(job.id)
        or not all(isinstance(value, str) for value in (job.name, job.prompt, *asdict(origin).values()))
        or origin.role not in ("owner", "restricted")
        or job.state not in ("active", "paused", "completed")
        or type(job.run_now) is not bool
        or not isinstance(job.skills, (list, tuple))
        or not all(isinstance(skill, str) for skill in job.skills)
        or not isinstance(job.deliver, (list, tuple))
        or len(job.deliver) != 3
        or not all(isinstance(value, str) for value in job.deliver)
        or job.deliver[1] not in ("dm", "group")
        or any(
            value is not None and not isinstance(value, str)
            for value in (job.last_status, job.paused_reason)
        )
    ):
        raise ValueError
    return replace(
        job, origin=origin, schedule=_read_schedule(job.schedule), skills=tuple(job.skills),
        deliver=tuple(job.deliver), created_at=_timestamp(job.created_at),
        next_run_at=_optional_timestamp(job.next_run_at),
        last_run_at=_optional_timestamp(job.last_run_at),
    )


def _read_run(data: dict, job_id: str) -> Run:
    run = Run(**data)
    if (
        run.job_id != job_id
        or not isinstance(run.run_id, str)
        or not isinstance(run.detail, str)
        or type(run.catch_up) is not bool
        or run.status not in ("running", "ok", "error", "denied", "interrupted", "skipped")
        or run.delivery not in ("sent", "silent", "fallback", "failed", "none")
        or (run.session_id is not None and type(run.session_id) is not int)
        or (run.finished_at is None) != (run.status == "running")
    ):
        raise ValueError
    return replace(
        run, scheduled_at=_timestamp(run.scheduled_at), started_at=_timestamp(run.started_at),
        finished_at=_optional_timestamp(run.finished_at),
    )


def _stamp(stat: os.stat_result) -> tuple[int, ...]:
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


def _atomic_write(path: Path, content: str) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False,
        ) as file:
            temporary = Path(file.name)
            os.fchmod(file.fileno(), 0o600)
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class JobStore:
    def __init__(self, directory: Path, *, max_jobs: int = 200):
        self._directory = directory
        self._path = directory / "jobs.json"
        self._max_jobs = max_jobs
        self._cache: tuple[tuple[int, ...] | None, dict[str, Job]] = (None, {})

    def _load(self) -> dict[str, Job]:
        try:
            stamp, jobs = self._cache
            if _stamp(self._path.stat()) == stamp:
                return jobs
            with self._path.open(encoding="utf-8") as file:
                stamp = _stamp(os.fstat(file.fileno()))
                raw = json.load(file)
            if not isinstance(raw, list):
                raise TypeError
            jobs = {}
            for data in raw:
                job = _read_job(data)
                if job.id in jobs:
                    raise ValueError
                jobs[job.id] = job
        except FileNotFoundError:
            stamp, jobs = None, {}
        except (OSError, TypeError, ValueError, OverflowError, RecursionError):
            raise UserFacingError(_JOB_READ_ERROR) from None
        self._cache = stamp, jobs
        return jobs

    @contextmanager
    def _locked(self) -> Iterator[None]:
        try:
            _mkdir_private(self._directory)
            fd = os.open(self._directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                # 锁住目录，替换 jobs.json 或记录文件时锁仍然有效。
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(fd)
        except OSError:
            raise UserFacingError("无法保存定时任务文件或运行记录") from None

    def _save(self, jobs: dict[str, Job]) -> None:
        _atomic_write(self._path, "[" + ",\n".join(map(_json, jobs.values())) + "]\n")

    def create(self, *, name, prompt, schedule: Schedule, skills, origin, deliver, now) -> Job:
        with self._locked():
            jobs = self._load().copy()
            if sum(job.state != "completed" for job in jobs.values()) >= self._max_jobs:
                raise UserFacingError(f"定时任务数量已达到上限（{self._max_jobs}）")
            job_id = secrets.token_hex(4)
            while job_id in jobs or self._run_path(job_id).exists():
                job_id = secrets.token_hex(4)
            first = schedule.run_at if schedule.kind == "once" else next_run(
                schedule, after=now, tz=now.tzinfo,
            )
            job = Job(
                job_id, name, prompt, schedule, tuple(skills), origin, tuple(deliver),
                "active", first, False, now, None, None, None,
            )
            jobs[job_id] = job
            self._save(jobs)
            return job

    def get(self, job_id) -> Job | None:
        return self._load().get(job_id)

    def list(self, *, include_completed=False) -> list[Job]:
        return [job for job in self._load().values() if include_completed or job.state != "completed"]

    def update(self, job_id, **changes) -> Job:
        with self._locked():
            jobs = self._load().copy()
            job = replace(jobs[job_id], **changes)
            if not _JOB_ID.fullmatch(job.id) or (job.id != job_id and job.id in jobs):
                raise ValueError("定时任务编号无效或已存在")
            if job.id == job_id:
                jobs[job_id] = job
                self._save(jobs)
            else:
                self._rename_job(jobs, job_id, job)
            return job

    def remove(self, job_id) -> bool:
        with self._locked():
            jobs = self._load().copy()
            if job_id not in jobs:
                return False
            del jobs[job_id]
            self._save(jobs)
            self._run_path(job_id).unlink(missing_ok=True)
            return True

    def _run_path(self, job_id: str) -> Path:
        return self._directory / "runs" / f"{job_id}.jsonl"

    def _load_runs(self, job_id: str) -> list[Run]:
        if not _JOB_ID.fullmatch(job_id):
            return []
        try:
            with self._run_path(job_id).open(encoding="utf-8") as file:
                return [_read_run(json.loads(line), job_id) for line in file]
        except FileNotFoundError:
            return []
        except (OSError, TypeError, ValueError, OverflowError, RecursionError):
            raise UserFacingError(_RUN_READ_ERROR) from None

    def _save_runs(self, job_id: str, records: list[Run]) -> None:
        path = self._run_path(job_id)
        _mkdir_private(path.parent)
        _atomic_write(path, "".join(_json(run) + "\n" for run in records[-_MAX_RUNS:]))

    def _rename_job(self, jobs: dict[str, Job], old_id: str, job: Job) -> None:
        records = self._load_runs(old_id)
        del jobs[old_id]
        jobs[job.id] = job
        if records:
            self._save_runs(job.id, [replace(run, job_id=job.id) for run in records])
        try:
            self._save(jobs)
        except (OSError, TypeError, ValueError):
            if records:
                self._run_path(job.id).unlink(missing_ok=True)
            raise
        self._run_path(old_id).unlink(missing_ok=True)

    def _append_run(self, run: Run) -> Run:
        with self._locked():
            jobs = self._load().copy()
            job = jobs[run.job_id]
            self._save_runs(run.job_id, [*self._load_runs(run.job_id), run])
            jobs[run.job_id] = replace(job, last_run_at=run.started_at, last_status=run.status)
            self._save(jobs)
        return run

    def start_run(self, job: Job, *, scheduled_at, started_at, catch_up) -> Run:
        return self._append_run(Run(
            secrets.token_hex(8), job.id, scheduled_at, started_at, None,
            "running", catch_up, "none", "", None,
        ))

    def finish_run(self, run: Run, *, finished_at, status, delivery, detail, session_id) -> Run:
        with self._locked():
            jobs = self._load().copy()
            records = self._load_runs(run.job_id)
            for index, current in enumerate(records):
                if current.run_id != run.run_id:
                    continue
                finished = current
                if current.status == "running":
                    finished = replace(
                        current, finished_at=finished_at, status=status, delivery=delivery,
                        detail=detail, session_id=session_id,
                    )
                    records[index] = finished
                    self._save_runs(run.job_id, records)
                job = jobs.get(run.job_id)
                if job is not None and index == len(records) - 1:
                    updated = replace(
                        job, last_run_at=finished.started_at, last_status=finished.status,
                    )
                    if updated != job:
                        jobs[job.id] = updated
                        self._save(jobs)
                return finished
            # 任务可能在运行中被删除，或记录已超过保留上限。
            return replace(
                run, finished_at=finished_at, status=status, delivery=delivery,
                detail=detail, session_id=session_id,
            )

    def record_skip(self, job, *, scheduled_at, at, detail) -> Run:
        return self._append_run(Run(
            secrets.token_hex(8), job.id, scheduled_at, at, at,
            "skipped", False, "none", detail, None,
        ))

    def runs(self, job_id, *, limit: int | None = 20) -> list[Run]:
        if (limit is not None and limit <= 0) or self.get(job_id) is None:
            return []
        return self._load_runs(job_id)[::-1][:limit]

    def interrupt_stale_runs(self, *, now) -> int:
        count = 0
        with self._locked():
            jobs = self._load().copy()
            changed_jobs = False
            for job_id, job in jobs.items():
                records = self._load_runs(job_id)
                changed = 0
                for index, run in enumerate(records):
                    if run.status == "running":
                        records[index] = replace(
                            run, finished_at=now, status="interrupted", detail="网关停止，运行中断",
                        )
                        changed += 1
                if changed:
                    self._save_runs(job_id, records)
                    count += changed
                if records:
                    # 记录文件先写入，重启时可补上未写入的任务摘要。
                    latest = records[-1]
                    updated = replace(
                        job, last_run_at=latest.started_at, last_status=latest.status,
                    )
                    if updated != job:
                        jobs[job_id] = updated
                        changed_jobs = True
            if changed_jobs:
                self._save(jobs)
        return count
