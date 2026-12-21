import json
import re
import stat
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from pion_agent.cron.jobs import JobStore, Origin, Run
from pion_agent.cron.schedule import parse_schedule
from pion_agent.errors import UserFacingError
from pion_agent.paths import Home

TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2027, 1, 1, 8, tzinfo=TZ)
DUE = NOW + timedelta(minutes=30)
ORIGIN = Origin("telegram", "dm", "123", "456", "主人", "owner")
DELIVER = ("telegram", "group", "789")


def _create(store, name="晨报"):
    return store.create(
        name=name, prompt="汇总消息", schedule=parse_schedule("30m", now=NOW, tz=TZ),
        skills=["news"], origin=ORIGIN, deliver=DELIVER, now=NOW,
    )


def test_create_get_list_roundtrip(tmp_path):
    home = Home(tmp_path / "home", "default")
    home.ensure()
    assert home.cron_dir == home.root / "cron"
    assert stat.S_IMODE(home.cron_dir.stat().st_mode) == 0o700
    job = _create(JobStore(home.cron_dir))
    assert re.fullmatch(r"[0-9a-f]{8}", job.id)
    assert asdict(job) == {
        "id": job.id, "name": "晨报", "prompt": "汇总消息",
        "schedule": {"kind": "once", "text": "30m", "run_at": DUE, "seconds": None, "expr": None},
        "skills": ("news",), "origin": asdict(ORIGIN), "deliver": DELIVER,
        "state": "active", "next_run_at": DUE, "run_now": False, "created_at": NOW,
        "last_run_at": None, "last_status": None, "paused_reason": None,
    }
    reopened = JobStore(home.cron_dir)
    assert reopened.get(job.id) == job
    assert reopened.list() == [job]
    assert reopened.get(job.id).created_at.utcoffset() == timedelta(hours=8)
    assert stat.S_IMODE((home.cron_dir / "jobs.json").stat().st_mode) == 0o600


def test_update_and_remove(tmp_path):
    store = JobStore(tmp_path)
    job = _create(store)
    store.record_skip(job, scheduled_at=DUE, at=DUE, detail="已有运行")
    assert store.update(job.id, state="paused").state == "paused"
    assert JobStore(tmp_path).get(job.id).state == "paused"
    with pytest.raises(TypeError):
        store.update(job.id, unknown=True)
    assert store.remove(job.id)
    assert store.get(job.id) is None
    assert store.runs(job.id) == []
    assert not (tmp_path / "runs" / f"{job.id}.jsonl").exists()
    assert store.remove(job.id) is False
    with pytest.raises(KeyError):
        store.update(job.id, state="paused")


def test_max_jobs(tmp_path):
    store = JobStore(tmp_path, max_jobs=2)
    first = _create(store)
    _create(store)
    store.update(first.id, state="paused")
    with pytest.raises(UserFacingError, match="2"):
        _create(store)
    store.update(first.id, state="completed")
    _create(store)
    assert len(store.list(include_completed=True)) == 3


def test_two_stores_see_each_other(tmp_path):
    first, second = JobStore(tmp_path), JobStore(tmp_path)
    assert second.list() == []
    jobs = [_create(first)]
    assert second.list() == jobs
    for index in range(39):
        jobs.append(_create(second if index % 2 == 0 else first))
    assert len(first.list()) == len(second.list()) == len({job.id for job in jobs}) == 40
    with ThreadPoolExecutor(max_workers=2) as pool:
        concurrent = list(pool.map(_create, (first, second)))
    assert {job.id for job in first.list()} == {job.id for job in jobs + concurrent}
    assert len(second.list()) == 42


def test_run_records(tmp_path):
    store = JobStore(tmp_path)
    job = _create(store)
    started = DUE + timedelta(minutes=2)
    finished = started + timedelta(seconds=10)
    run = store.start_run(job, scheduled_at=DUE, started_at=started, catch_up=True)
    assert run == Run(run.run_id, job.id, DUE, started, None, "running", True, "none", "", None)
    assert store.runs(job.id) == [run]
    ok = store.finish_run(
        run, finished_at=finished, status="ok", delivery="sent", detail="已发送", session_id=42,
    )
    assert ok == Run(run.run_id, job.id, DUE, started, finished, "ok", True, "sent", "已发送", 42)
    reopened = JobStore(tmp_path)
    assert reopened.runs(job.id) == [ok]
    assert (reopened.get(job.id).last_run_at, reopened.get(job.id).last_status) == (started, "ok")
    at = finished + timedelta(minutes=1)
    skipped = store.record_skip(job, scheduled_at=at, at=at, detail="已有运行")
    assert skipped == Run(skipped.run_id, job.id, at, at, at, "skipped", False, "none", "已有运行", None)
    assert reopened.runs(job.id) == [skipped, ok]
    assert (reopened.get(job.id).last_run_at, reopened.get(job.id).last_status) == (at, "skipped")
    path = tmp_path / "runs" / f"{job.id}.jsonl"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert len([json.loads(line) for line in path.read_text().splitlines()]) == 2


def test_runs_are_trimmed(tmp_path):
    store = JobStore(tmp_path)
    job = _create(store)
    records = [
        store.record_skip(job, scheduled_at=DUE, at=DUE + timedelta(seconds=i), detail=str(i))
        for i in range(150)
    ]
    assert store.runs(job.id, limit=150) == records[-100:][::-1]
    assert store.runs(job.id) == records[-20:][::-1]
    assert len((tmp_path / "runs" / f"{job.id}.jsonl").read_text().splitlines()) == 100


def test_interrupt_stale_runs(tmp_path):
    store = JobStore(tmp_path)
    job = _create(store)
    done = store.record_skip(job, scheduled_at=DUE, at=DUE, detail="已有运行")
    started = DUE + timedelta(minutes=1)
    running = store.start_run(job, scheduled_at=started, started_at=started, catch_up=False)
    now = started + timedelta(minutes=1)
    reopened = JobStore(tmp_path)
    assert reopened.interrupt_stale_runs(now=now) == 1
    interrupted, unchanged = store.runs(job.id)
    assert (interrupted.run_id, interrupted.status, interrupted.finished_at) == (
        running.run_id, "interrupted", now,
    )
    assert unchanged == done
    assert store.get(job.id).last_status == "interrupted"
    assert reopened.interrupt_stale_runs(now=now) == 0


def test_corrupt_file_is_reported_not_overwritten(tmp_path):
    store = JobStore(tmp_path)
    job = _create(store)
    assert store.get(job.id) == job
    path = tmp_path / "jobs.json"
    for corrupt in (b"bad json", b'{"jobs":[]}', b'[{"id":"12345678"}]'):
        path.write_bytes(corrupt)
        for operation in (store.list, lambda: _create(store), lambda: store.remove(job.id)):
            with pytest.raises(UserFacingError, match="定时任务"):
                operation()
            assert path.read_bytes() == corrupt


def test_list_hides_completed_by_default(tmp_path):
    store = JobStore(tmp_path)
    active, completed, paused = (_create(store) for _ in range(3))
    completed = store.update(completed.id, state="completed")
    paused = store.update(paused.id, state="paused")
    assert store.list() == [active, paused]
    assert store.list(include_completed=True) == [active, completed, paused]
    assert store.get(completed.id) == completed


def test_restart_repairs_summary_after_partial_write(tmp_path, monkeypatch):
    store = JobStore(tmp_path)
    job = _create(store)
    run = store.start_run(job, scheduled_at=DUE, started_at=DUE, catch_up=False)
    finished = DUE + timedelta(seconds=10)
    original_replace = type(tmp_path).replace

    def fail_jobs_replace(path, target):
        if target.name == "jobs.json":
            raise OSError("模拟任务摘要写入失败")
        return original_replace(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(type(tmp_path), "replace", fail_jobs_replace)
        with pytest.raises(UserFacingError):
            store.finish_run(
                run, finished_at=finished, status="ok", delivery="sent", detail="已发送",
                session_id=42,
            )

    reopened = JobStore(tmp_path)
    assert reopened.runs(job.id)[0].status == "ok"
    assert reopened.get(job.id).last_status == "running"
    assert reopened.interrupt_stale_runs(now=finished) == 0
    assert reopened.get(job.id).last_status == "ok"


def test_id_update_preserves_history_if_job_write_fails(tmp_path, monkeypatch):
    store = JobStore(tmp_path)
    job = _create(store)
    skipped = store.record_skip(job, scheduled_at=DUE, at=DUE, detail="已有运行")
    new_id = "00000000" if job.id != "00000000" else "00000001"
    original_replace = type(tmp_path).replace

    def fail_jobs_replace(path, target):
        if target.name == "jobs.json":
            raise OSError("模拟任务文件写入失败")
        return original_replace(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(type(tmp_path), "replace", fail_jobs_replace)
        with pytest.raises(UserFacingError):
            store.update(job.id, id=new_id)

    reopened = JobStore(tmp_path)
    assert reopened.get(job.id) is not None
    assert reopened.runs(job.id) == [skipped]
    assert reopened.get(new_id) is None
    assert reopened.runs(new_id) == []
    assert reopened.update(job.id, id=new_id).id == new_id
    assert reopened.runs(job.id) == []
    assert reopened.runs(new_id)[0].run_id == skipped.run_id
