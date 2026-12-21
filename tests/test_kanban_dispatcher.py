import asyncio
import os
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from test_run import configure_model

from pion_agent.cli.main import build_runtime
from pion_agent.cli.run_cmd import run_gateway
from pion_agent.config import load_config
from pion_agent.kanban.boards import board_dir, create_board, open_board
from pion_agent.kanban.db import Board
from pion_agent.kanban.dispatcher import Dispatcher


@pytest.fixture
async def rig(home):
    now = datetime.now(UTC)
    config = load_config(home)
    processes = []
    calls = []
    dispatchers = []
    failure = False
    script = None

    def spawn(command, cwd, env, log):
        calls.append((command, cwd, env, log))
        if failure:
            raise OSError("spawn failed")
        args = ["/bin/sleep", "30"] if script is None else [sys.executable, "-c", script, *command[1:]]
        proc = subprocess.Popen(args, start_new_session=True, stdout=subprocess.PIPE if script else None)
        processes.append(proc)
        if script and "ready" in script:
            assert proc.stdout.readline() == b"ready\n"
        return proc.pid

    def make():
        dispatcher = Dispatcher(
            home, lambda: config, spawner=spawn, profile_exists=lambda name: name in {"default", "reviewer"},
            gateway_socket=home.console_socket,
        )
        dispatcher._terminate_grace = 0.3
        dispatchers.append(dispatcher)
        return dispatcher

    def create(board, **kwargs):
        return board.create_task("任务", created_by="owner", **({"assignee": "default"} | kwargs))[0]

    def configure(**kwargs):
        nonlocal config
        config = replace(config, **{f"kanban_{key}": value for key, value in kwargs.items()})

    def spawn_options(*, fail=False, code=None):
        nonlocal failure, script
        failure, script = fail, code

    with (
        closing(open_board(home)) as board,
        closing(Board(board_dir(home, "default") / "board.db", "default",
                      clock=lambda: now - timedelta(seconds=600))) as old,
    ):
        yield make, board, old, create, configure, spawn_options, calls, processes
    for dispatcher in dispatchers:
        await dispatcher.stop()
    for proc in processes:
        if proc.returncode is None:
            proc.kill()
            proc.wait(timeout=2)
        if proc.stdout:
            proc.stdout.close()


async def test_lock_single_dispatcher(rig):
    make, *_ = rig
    first, second = make(), make()
    assert await first.start()
    assert not await second.start()
    await first.stop()
    assert await second.start()


async def test_tick_promotes_and_spawns(rig, home, monkeypatch):
    make, board, _, create, _, _, calls, _ = rig
    parent = create(board)
    task = create(board, parents=[parent.id])
    assert task.status == "todo"
    board.complete(parent.id, "完成", actor="owner")
    home.env_file.write_text("GATEWAY_SECRET=secret\n")
    monkeypatch.setenv("GATEWAY_SECRET", "secret")
    result = await make().tick()
    assert result["promoted"] == result["spawned"] == [task.id]
    command, cwd, env, log = calls[0]
    run, = board.runs(task.id)
    assert command == [sys.executable, "-m", "pion_agent", "--profile", "default",
                       "kanban-worker", "--board", "default", "--task", str(task.id), "--run", str(run.id)]
    assert cwd == board_dir(home, "default") / "workspaces" / str(task.id) and cwd.is_dir()
    assert env["PION_AGENT_HOME"] == str(home.base_root)
    assert env["PION_AGENT_KANBAN_GATEWAY_SOCKET"] == str(home.console_socket)
    assert "GATEWAY_SECRET" not in env
    assert log == board_dir(home, "default") / "logs" / f"{task.id}.log"


async def test_max_workers_across_boards(rig, home):
    make, board, _, create, configure, _, calls, _ = rig
    create_board(home, "second")
    configure(max_workers=1)
    with closing(open_board(home, "second")) as second:
        task = create(second)
        create(board)
        dispatcher = make()
        await dispatcher.tick()
        await dispatcher.tick()
        assert len(calls) == 1 and second.get(task.id).status == "ready"


async def test_unknown_assignee_blocks_once(rig):
    make, board, _, create, _, _, calls, _ = rig
    task = create(board, assignee="unknown")
    dispatcher = make()
    assert (await dispatcher.tick())["blocked"] == [task.id]
    assert not (await dispatcher.tick())["blocked"]
    assert board.get(task.id).block_reason == "受让的 profile 不存在：unknown"
    assert len(board.runs(task.id)) == 1 and not calls


async def test_spawn_failure_counts_then_gives_up(rig):
    make, board, _, create, configure, options, calls, _ = rig
    configure(failure_limit=2)
    options(fail=True)
    task = create(board)
    dispatcher = make()
    await dispatcher.tick()
    assert board.get(task.id).failures == 1
    assert board.runs(task.id)[0].status == "spawn_failed"
    assert (await dispatcher.tick())["blocked"] == [task.id]
    assert board.get(task.id).failures == len(calls) == 2


async def _exit_case(rig, code, status, event, *, limit=3):
    make, board, _, create, configure, options, _, processes = rig
    configure(failure_limit=limit)
    options(code=f"raise SystemExit({code})")
    task = create(board)
    dispatcher = make()
    await dispatcher.tick()
    assert processes[0].stdout is not None
    await asyncio.wait_for(asyncio.to_thread(processes[0].stdout.read), timeout=2)
    options(fail=status == "ready")
    async with asyncio.timeout(2):
        while task.id not in (await dispatcher.tick())["reclaimed"]:
            await asyncio.sleep(0.01)
    current = board.get(task.id)
    assert current.status == status
    assert any(e.kind == event and e.detail for e in board.events(task_id=task.id))
    return current, processes[0]


async def test_dead_worker_requeued(rig):
    _, proc = await _exit_case(rig, 1, "ready", "crashed")
    with pytest.raises(ChildProcessError):
        os.waitpid(proc.pid, os.WNOHANG)  # noqa: ASYNC222 - explicitly nonblocking


async def test_exit_zero_without_report_is_violation(rig):
    await _exit_case(rig, 0, "ready", "violation")


async def test_exit_78_blocks_immediately(rig):
    task, _ = await _exit_case(rig, 78, "blocked", "blocked")
    assert task.failures == 0 and task.block_reason


async def test_failure_limit_blocks_with_reason(rig):
    task, _ = await _exit_case(rig, 1, "blocked", "gave_up", limit=1)
    assert task.failures == 1 and task.block_reason


async def _timed(rig, *, runtime):
    make, board, old, create, configure, options, _, processes = rig
    task = create(old, max_runtime=1 if runtime else None)
    configure(heartbeat_timeout=1200 if runtime else 1)
    if runtime:
        options(code="import signal, time; "
                     "signal.signal(signal.SIGTERM, lambda *_: print('TERM', flush=True)); "
                     "print('ready', flush=True); time.sleep(30)")
    dispatcher = make()
    await dispatcher.tick()
    # Update the timestamps via a Board fixture clock, without waiting for the lease.
    run, = board.runs(task.id)
    old.heartbeat(run.id)
    if runtime:
        dispatcher._now = lambda: run.started_at + timedelta(seconds=2)
    else:
        dispatcher._now = lambda: run.heartbeat_at + timedelta(seconds=2)
    options(fail=True)
    started = asyncio.get_running_loop().time()
    async with asyncio.timeout(2):
        report = await dispatcher.tick()
    assert task.id in report["reclaimed"]
    assert board.get(task.id).status == "ready"
    assert board.get_run(run.id).status == ("timed_out" if runtime else "crashed")
    with pytest.raises(ProcessLookupError):
        os.kill(processes[0].pid, 0)
    if runtime:
        assert asyncio.get_running_loop().time() - started >= 0.3
        assert processes[0].stdout.read() == b"TERM\n"


async def test_stale_heartbeat_kills_and_requeues(rig):
    await _timed(rig, runtime=False)


async def test_max_runtime_terms_then_kills(rig):
    await _timed(rig, runtime=True)


async def test_archived_task_worker_terminated(rig):
    await _released(rig, archive=True)


async def test_reassigned_task_worker_terminated(rig):
    await _released(rig, archive=False)


async def _released(rig, *, archive):
    make, board, _, create, _, _, calls, processes = rig
    dispatcher = make()
    task = create(board)
    await dispatcher.tick()
    if archive:
        board.archive(task.id, actor="owner")
    else:
        board.assign(task.id, "reviewer", actor="owner")
    finished, = board.finished_runs_with_pid()
    assert finished.status == "released" and finished.pid == processes[0].pid
    await dispatcher.tick()
    with pytest.raises(ProcessLookupError):
        os.kill(processes[0].pid, 0)
    if archive:
        assert board.get(task.id).status == "archived" and len(calls) == 1
    else:
        assert calls[1][0][4] == "reviewer" and board.get(task.id).status == "running"


async def test_restart_does_not_respawn_live_worker(rig):
    make, board, _, create, _, _, calls, _ = rig
    task = create(board)
    first, second = make(), make()
    assert await first.start()
    await first.tick()
    await first.stop()
    assert await second.start()
    await second.tick()
    assert len(calls) == 1
    run, = board.runs(task.id)
    board.complete(task.id, "完成", actor="default", run_id=run.id)
    assert board.get(task.id).result == "完成"


async def test_stop_leaves_workers_running(rig):
    make, board, _, create, _, _, _, processes = rig
    task = create(board)
    dispatcher = make()
    assert await dispatcher.start()
    await dispatcher.tick()
    await dispatcher.stop()
    assert processes[0].poll() is None
    assert board.get(task.id).status == "running"


async def test_restart_detects_vanished_foreign_worker(rig):
    make, board, _, create, _, options, _, processes = rig
    task = create(board)
    first = make()
    await first.tick()
    processes[0].kill()
    processes[0].wait(timeout=2)
    await first.stop()
    options(fail=True)
    assert (await make().tick())["reclaimed"] == [task.id]
    assert board.runs(task.id)[0].status == "crashed"



async def test_restart_terminates_released_foreign_worker(rig):
    make, board, _, create, _, options, _, processes = rig
    options(code="import time; print('ready', flush=True); time.sleep(30)")
    task = create(board)
    first = make()
    await first.tick()
    await first.stop()
    board.archive(task.id, actor="owner")
    second = make()
    # In production the old gateway or the OS reaps this process.
    reaper = asyncio.create_task(asyncio.to_thread(processes[0].wait, timeout=2))
    try:
        await second.tick()
        assert await reaper == -15
    finally:
        if not reaper.done():
            processes[0].kill()
            await reaper
    assert board.get(task.id).status == "archived"


async def test_auto_review_spawns_reviewer(rig):
    make, board, _, create, configure, _, calls, _ = rig
    task = create(board)
    _, run = board.claim_ready(1)[0]
    board.request_review(task.id, "请评审", run_id=run.id, reviewer="reviewer")
    dispatcher = make()
    await dispatcher.tick()
    assert not calls
    configure(auto_review=True)
    await dispatcher.tick()
    assert calls[0][0][4] == "reviewer"
    assert board.runs(task.id)[-1].kind == "review"


async def test_scratch_cleaned_after_done(rig):
    make, board, _, create, _, _, calls, _ = rig
    task = create(board)
    dispatcher = make()
    await dispatcher.tick()
    cwd = calls[0][1]
    assert cwd.is_dir()
    run, = board.runs(task.id)
    board.complete(task.id, "完成", actor="default", run_id=run.id)
    await dispatcher.tick()
    assert not cwd.exists()


async def test_gateway_prints_notice_when_lock_taken(home, capsys):
    configure_model(home, "http://127.0.0.1:1/v1")
    from pion_agent.config import update_config

    update_config(home, "channels.api.enabled", True)
    update_config(home, "channels.api.host", "127.0.0.1")
    runtime = build_runtime(home)
    owner = Dispatcher(home, lambda: runtime.config)
    assert await owner.start()
    stop = asyncio.Event()
    stop.set()
    try:
        assert await run_gateway(runtime, stop=stop) == 0
        assert "另一个网关正在调度看板，本网关不调度" in capsys.readouterr().out
    finally:
        await owner.stop()
        runtime.store.close()
