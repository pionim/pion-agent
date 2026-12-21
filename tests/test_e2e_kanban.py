import asyncio
import os
import re
import signal
import sys
import tempfile
from contextlib import AsyncExitStack, closing, suppress
from dataclasses import dataclass, field

import pytest
from fakes.model_server import FakeModelServer, hang, reply, tool_calls
from fakes.subprocesses import (
    LOOPBACK_FENCE,
    RUN_PION,
    SUBPROCESS_TIMEOUT,
    subprocess_env,
)
from test_run import configure_model

from pion_agent.config import update_config
from pion_agent.console.transport import SocketBackend
from pion_agent.kanban.boards import open_board
from pion_agent.kanban.db import Board
from pion_agent.paths import Home
from pion_agent.profiles import create_profile

# 工作进程会自行建立进程组，正常网关关停也会让它们继续工作。
# 测试入口保留真实 Popen 句柄，在网关退出时终止并回收所有工作进程。
_GATEWAY = LOOPBACK_FENCE + """
import os
import signal
import subprocess
import sys
from contextlib import suppress

from pion_agent.cli.main import main

workers = []
worker_entry = sys.argv.pop(1)
wait_timeout = int(sys.argv.pop(1))

class TrackedPopen(subprocess.Popen):
    def __init__(self, command, *args, **kwargs):
        is_worker = command[1:3] == ["-m", "pion_agent"] and "kanban-worker" in command
        if is_worker:
            command = [command[0], "-c", worker_entry, *command[3:]]
        super().__init__(command, *args, **kwargs)
        if is_worker:
            workers.append(self)

subprocess.Popen = TrackedPopen
try:
    sys.exit(main())
finally:
    for worker in workers:
        if worker.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(worker.pid, signal.SIGKILL)
    for worker in workers:
        worker.wait(timeout=wait_timeout)
"""


async def until(condition):
    async with asyncio.timeout(SUBPROCESS_TIMEOUT):
        while not (result := condition()):
            await asyncio.sleep(0.02)
        return result


@dataclass
class Client:
    backend: SocketBackend
    startup: str
    events: list[dict] = field(default_factory=list)

    async def receive(self, event):
        self.events.append(event)

    async def create(self, title, assignee):
        result = await self.backend.request(
            "kanban", view="command", line=f"create {title} --assignee {assignee}",
        )
        assert result["code"] == 0, result
        return int(re.search(r"已创建 #(\d+)", result["output"])[1])

    def notices(self):
        return [event["text"] for event in self.events
                if event["event"] == "message" and event["text"].startswith("【看板 #")]


@dataclass
class Scenario:
    home: Home
    stack: AsyncExitStack
    board: Board
    gateways: list[asyncio.subprocess.Process] = field(default_factory=list)

    async def profile(self, name, *steps):
        home = self.home if name == "default" else create_profile(name)
        model = await self.stack.enter_async_context(FakeModelServer())
        configure_model(home, model.base_url)
        model.script(*steps)
        return home, model

    async def gateway(self, home, **kanban):
        update_config(home, "channels.api", {"enabled": True, "port": 0})
        update_config(home, "home_chat", {"channel": "local", "chat_id": "local"})
        update_config(home, "kanban", {
            "dispatch_in_gateway": True, "dispatch_interval": 1, "notify_interval": 1,
            **kanban,
        })
        gateway = await asyncio.create_subprocess_exec(
            sys.executable, "-c", _GATEWAY, RUN_PION, str(SUBPROCESS_TIMEOUT),
            "--profile", home.profile, "run", env=subprocess_env(),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        self.gateways.append(gateway)
        lines = []
        async with asyncio.timeout(SUBPROCESS_TIMEOUT):
            while True:
                line = await gateway.stdout.readline()
                assert line, "".join(lines)
                lines.append(line.decode())
                if "网关已启动" in lines[-1]:
                    break
        backend = SocketBackend(home.console_socket)
        self.stack.push_async_callback(backend.close)
        client = Client(backend, "".join(lines))
        await backend.connect(client.receive)
        return client

    async def stop_gateways(self):
        for gateway in self.gateways:
            if gateway.returncode is None:
                with suppress(ProcessLookupError):
                    gateway.terminate()

        async def reap(gateway):
            try:
                _, output = await asyncio.wait_for(gateway.communicate(), SUBPROCESS_TIMEOUT)
            except TimeoutError:
                gateway.kill()
                await gateway.wait()
                # 网关超时退出时，仍须清理已登记的独立进程组。
                for task in self.board.list(include_archived=True):
                    for run in self.board.runs(task.id):
                        if run.pid is not None:
                            with suppress(ProcessLookupError):
                                os.killpg(run.pid, signal.SIGKILL)
                raise
            assert gateway.returncode in (0, -signal.SIGTERM), output

        results = await asyncio.gather(*(reap(g) for g in self.gateways), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result


@pytest.fixture
async def scenario(home, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PION_AGENT_HOME", str(home.base_root))
    monkeypatch.setenv("PION_AGENT_PROFILE", "default")
    with tempfile.TemporaryDirectory(prefix="ba-p10-", dir="/tmp") as socket_dir:
        monkeypatch.setenv("TMPDIR", socket_dir)
        monkeypatch.setattr(tempfile, "tempdir", socket_dir)
        with closing(open_board(home)) as board:
            async with AsyncExitStack() as stack:
                case = Scenario(home, stack, board)
                try:
                    yield case
                finally:
                    await case.stop_gateways()


def complete(summary="交付"):
    return tool_calls(("kanban_complete", f'{{"summary":"{summary}"}}'))


async def test_task_done_by_a_then_reviewed_by_b(scenario):
    first, model_a = await scenario.profile(
        "alpha", tool_calls(("kanban_request_review", '{"summary":"请评审"}')),
    )
    _, model_b = await scenario.profile("beta", complete("评审通过"))
    owner = await scenario.gateway(first, auto_review=True, reviewer="beta")
    task = await owner.create("实现并评审", "alpha")

    await until(lambda: len(owner.notices()) >= 2)
    assert scenario.board.get(task).status == "done"
    assert scenario.board.get(task).result == "评审通过"
    assert [(run.kind, run.profile, run.status) for run in scenario.board.runs(task)] == [
        ("work", "alpha", "completed"), ("review", "beta", "completed"),
    ]
    assert len(model_a.requests) == len(model_b.requests) == 1
    assert len(owner.notices()) == 2
    assert "等待评审" in owner.notices()[0] and "已完成" in owner.notices()[1]


async def test_killed_worker_is_requeued_and_rerun(scenario):
    home, model = await scenario.profile("default", hang(), complete())
    owner = await scenario.gateway(home)
    task = await owner.create("重跑任务", "default")
    await until(lambda: model.requests)
    first, = scenario.board.runs(task)
    assert first.pid is not None and scenario.board.get(task).status == "running"
    os.kill(first.pid, signal.SIGKILL)

    await until(lambda: scenario.board.get(task).status == "done")
    runs = scenario.board.runs(task)
    assert len(runs) == 2 and runs[0].pid == first.pid and runs[1].pid != first.pid
    assert [run.status for run in runs] == ["crashed", "completed"]
    events = scenario.board.events(task_id=task)
    assert [(event.kind, event.run_id) for event in events if event.kind in ("claimed", "crashed", "completed")] == [
        ("claimed", runs[0].id), ("crashed", runs[0].id),
        ("claimed", runs[1].id), ("completed", runs[1].id),
    ]
    assert len(model.requests) == 2


async def test_repeated_failure_blocks_and_notifies_owner(scenario):
    home, model = await scenario.profile("default", reply("结束"), reply("还是直接结束"))
    owner = await scenario.gateway(home, failure_limit=2)
    with closing(open_board(home)) as board:
        task, _ = board.create_task("没有汇报", created_by="主人", assignee="default")

    await until(owner.notices)
    result = scenario.board.get(task.id)
    assert result.status == "blocked" and result.failures == 2
    assert len(scenario.board.runs(task.id)) == len(model.requests) == 2
    snapshot = await owner.backend.request("kanban", view="board")
    row, = snapshot["columns"]["blocked"]
    assert row["id"] == task.id and row["failures"] == 2
    notice, = owner.notices()
    assert f"#{task.id} " in notice and "已放弃" in notice


async def test_two_gateways_spawn_once_notify_once(scenario):
    first, model_a = await scenario.profile("default", *(complete() for _ in range(5)))
    second, model_b = await scenario.profile("beta")
    owner = await scenario.gateway(first, max_workers=5)
    visitor = await scenario.gateway(second)
    assert "不调度" in visitor.startup and "不调度" not in owner.startup
    clients = [owner, visitor, owner, visitor, owner]
    tasks = [await client.create(f"任务{i}", "default") for i, client in enumerate(clients)]

    await until(lambda: len(owner.notices()) + len(visitor.notices()) >= 5)
    # 等待订阅收尾及随后的一轮扫描，检查无订阅的兜底投递也没有重复发送。
    await until(lambda: not scenario.board.subscriptions())
    await asyncio.sleep(1.05)
    assert len(model_a.requests) == 5 and not model_b.requests
    for number in tasks:
        run, = scenario.board.runs(number)
        assert (run.kind, run.status, scenario.board.get(number).status) == ("work", "completed", "done")
    for client in (owner, visitor):
        expected = [task for task, origin in zip(tasks, clients, strict=True) if origin is client]
        assert sorted(int(re.search(r"#(\d+)", msg)[1]) for msg in client.notices()) == expected
        assert all("已完成" in msg for msg in client.notices())


async def test_approval_from_worker_reaches_owner(scenario):
    home, _ = await scenario.profile(
        "default", tool_calls(("terminal", '{"command":"rm -rf approval-test"}')),
    )
    owner = await scenario.gateway(home)
    task = await owner.create("需要批准", "default")
    prompt = await until(lambda: next((e for e in owner.events if e["event"] == "prompt"), None))
    assert f"看板任务 #{task}" in prompt["text"] and "rm -rf approval-test" in prompt["text"]
    deny, = [entry["value"] for entry in prompt["options"] if entry["label"] == "拒绝"]
    await owner.backend.request("answer", message_id=prompt["message_id"], value=deny)
    await until(lambda: scenario.board.get(task).status == "blocked")
    assert "没有获批" in scenario.board.get(task).block_reason
