import asyncio
import json
import os
import shlex
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fakes.channel import FakeChannel
from fakes.model_server import FakeModelServer, reply, tool_calls
from test_quiet_start import connections  # noqa: F401 — pytest fixture
from test_run import configure_model, running, wait_until
from test_tool_terminal import assert_gone
from test_tools_e2e import after_results, results

from pion_agent.cli.main import build_runtime, main
from pion_agent.config import set_secret, update_config
from pion_agent.console.transport import SocketBackend
from pion_agent.cron.jobs import JobStore
from pion_agent.cron.scheduler import Scheduler


@pytest.fixture
async def rig(home, monkeypatch):
    state = SimpleNamespace(
        ready=asyncio.Event(),
        home=home, channel=FakeChannel("pion"),
        now=datetime(2030, 1, 1, 12, tzinfo=UTC),
        jobs=JobStore(home.cron_dir),
    )
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setattr("pion_agent.cli.run_cmd.build_channels", lambda *_: [state.channel])

    class JobDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return state.now.astimezone(tz)

    monkeypatch.setattr("pion_agent.tools.cron.datetime", JobDatetime)

    def make_scheduler(runtime, gateway, jobs):
        state.gateway = gateway
        state.ticks = asyncio.Queue()

        previous = None

        async def sleep(seconds):
            nonlocal previous
            assert seconds == 30
            state.ready.set()
            if previous is not None and not previous.done():
                previous.set_result(None)
            previous = await state.ticks.get()

        state.scheduler = Scheduler(runtime, gateway, jobs, clock=lambda: state.now, sleep=sleep)
        return state.scheduler

    monkeypatch.setattr("pion_agent.cli.main.Scheduler", make_scheduler)
    async with FakeModelServer() as model:
        state.model = model
        configure_model(home, model.base_url)
        yield state


@asynccontextmanager
async def start(rig):
    runtime = build_runtime(rig.home)
    for user, chat, owner in [("u1", "c1", True), ("guest", "guest-chat", False)]:
        if runtime.identity.role("pion", user).value == "unknown":
            code = runtime.identity.request_code("pion", user, user, chat)
            runtime.identity.approve("pion", code, owner=owner)
    rig.ready.clear()
    async with running(runtime) as task:
        await wait_until(lambda: rig.ready.is_set() or task.done())
        if task.done():
            task.result()
            pytest.fail("网关在启动调度器之前退出")
        yield runtime
    assert task.result() == 0


async def send(rig, text, *, guest=False):
    count = len(rig.channel.streams)
    if guest:
        await rig.channel.inject(text, user_id="guest", chat_id="guest-chat")
    else:
        await rig.channel.inject(text)
    await wait_until(lambda: len(rig.channel.streams) > count)
    return rig.channel.streams[-1]


async def check_reply(stream, text):
    async with asyncio.timeout(2):
        await stream.done.wait()
    assert stream.note is None
    assert stream.text == text


async def tick(rig, at):
    rig.now = at
    finished = asyncio.get_running_loop().create_future()
    rig.ticks.put_nowait(finished)
    async with asyncio.timeout(2):
        await finished
        await rig.scheduler.wait_idle()


def call(tool, /, **arguments):
    return tool, json.dumps(arguments)


def tool_names(payload):
    return {tool["function"]["name"] for tool in payload.get("tools", [])}


async def create_job(rig, schedule, *, guest=False, prompt="生成报告"):
    rig.model.script(tool_calls(call(
        "cronjob", action="create", name="例行报告", schedule=schedule, prompt=prompt,
    )), reply("已创建例行报告"))
    await check_reply(await send(rig, "请创建例行报告", guest=guest), "已创建例行报告")
    job, = rig.jobs.list()
    assert results(rig.model.requests[-1])[-1]["id"] == job.id
    assert job.deliver == ("pion", "dm", "guest-chat" if guest else "c1")
    return job


def report(text, chat="c1"):
    return chat, f"【定时任务：例行报告】\n{text}"


async def test_daily_job_created_in_chat_runs_and_reports_back(rig, capsys):
    async with start(rig):
        job = await create_job(rig, "0 9 * * *")
        first = datetime(2030, 1, 2, 9, tzinfo=UTC)
        rig.model.script(reply("第二天的报告"), reply("第三天的报告"))
        await tick(rig, first)
        assert rig.channel.sent == [report("第二天的报告")]

        assert await asyncio.to_thread(main, ["--profile", "default", "cron", "show", job.id]) == 0
        output = capsys.readouterr().out
        assert "第二天的报告" in output
        records = [line for line in output.splitlines() if line.startswith("计划 ")]
        assert len(records) == 1
        assert f"计划 {first.isoformat(sep=' ')}" in records[0]
        assert "状态 ok" in records[0]

        await tick(rig, first + timedelta(days=1))
        assert rig.channel.sent == [report("第二天的报告"), report("第三天的报告")]
        assert len({run.session_id for run in rig.jobs.runs(job.id)}) == 2


@pytest.mark.parametrize("approval", ["unused", "home", "undeliverable"])
async def test_job_without_delivery_records_reply(rig, capsys, monkeypatch, approval):
    sample_secret = "sample-private-cron-value"
    set_secret(rig.home, "CRON_TEST_SECRET", sample_secret)
    async with start(rig):
        if approval == "home":
            monkeypatch.setattr(rig.gateway, "home_chat", lambda: ("pion", "approval-chat"))
        elif approval == "undeliverable":
            monkeypatch.setattr(rig.gateway, "home_chat", lambda: None)
        rig.model.script(tool_calls(call(
            "cronjob", action="create", schedule="1h", prompt="生成报告", deliver="none",
        )), reply("已创建"))
        await check_reply(await send(rig, "生成报告，结果只记录"), "已创建")
        assert results(rig.model.requests[-1])[-1]["deliver"] == "不投递"
        job, = JobStore(rig.home.cron_dir).list()
        fake_key = "bak_" + "x" * 43
        body = f"独立运行结果 {fake_key} {sample_secret} " + "甲" * 2100 + "末尾"
        if approval == "unused":
            rig.model.script(reply(body))
            await tick(rig, job.next_run_at)
        else:
            path, command, _ = guarded_script(rig)

            def check_approval(values):
                if approval == "home":
                    assert values[-1]["exit_code"] == 0
                else:
                    assert values[-1]["status"] == "denied"

            rig.model.script(
                tool_calls(call("terminal", command=command)),
                after_results(check_approval, body),
            )
            if approval == "home":
                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(tick(rig, job.next_run_at))
                    await wait_until(lambda: rig.channel.buttons)
                    await click_once(rig, "approval-chat")
                assert not path.exists()
            else:
                await tick(rig, job.next_run_at)
                assert path.is_dir()
        assert rig.channel.sent == []
        targets = [button[0] for button in rig.channel.buttons]
        assert targets == (["approval-chat"] if approval == "home" else [])
        run, = rig.jobs.runs(job.id)
        assert run.session_id is not None and run.delivery == "none"
        if approval == "undeliverable":
            assert run.status == "denied" and "无法送达批准请求" in run.detail
        else:
            assert run.status == "ok"
        assert await asyncio.to_thread(main, ["--profile", "default", "cron", "show", job.id]) == 0
        output = capsys.readouterr().out
        assert "投递 不投递" in output and "独立运行结果 *** ***" in output
        assert "已截断" in output and "末尾" not in output
        assert fake_key not in output and sample_secret not in output


async def test_parallel_delegation_returns_combined_answer(rig):
    goals = ["甲", "乙", "丙"]
    arrived = set()
    ready = asyncio.Event()

    async def child(request, payload):
        goal = payload["messages"][-1]["content"]
        assert goal in goals
        arrived.add(goal)
        if arrived == set(goals):
            ready.set()
        async with asyncio.timeout(1):
            await ready.wait()
        return await tool_calls(call("terminal", command=f"printf 子过程{goal}"))(request, payload)

    async def summarize(request, payload):
        value, = results(payload)
        goal = payload["messages"][1]["content"]
        assert value["output"] == f"子过程{goal}"
        return await reply(f"总结{goal}")(request, payload)

    combined = "总结甲、总结乙、总结丙"

    def check(values):
        value, = values
        batch = value["results"]
        assert [(item["goal"], item["status"], item["summary"]) for item in batch] == [
            (goal, "ok", f"总结{goal}") for goal in goals
        ]

    rig.model.script(
        tool_calls(call("delegate_task", tasks=[{"goal": goal} for goal in goals])),
        child, child, child, summarize, summarize, summarize, after_results(check, combined),
    )
    async with start(rig) as runtime:
        await check_reply(await send(rig, "并行调查"), combined)
        session = runtime.store.current_session("pion:dm:c1")
        history = runtime.store.messages(session.id)
        assert [message["role"] for message in history] == ["user", "assistant", "tool", "assistant"]
        assert history[1]["tool_calls"][0]["function"]["name"] == "delegate_task"
        assert "子过程" not in str(history)


async def test_execute_code_in_chat(rig):
    source = """from pion_tools import terminal
first = terminal(command="printf 春季")
second = terminal(command="printf 秋季")
print(first["output"] + "与" + second["output"])
"""

    def check(values):
        value, = values
        assert (value["status"], value["output"], value["tool_calls"]) == ("ok", "春季与秋季\n", 2)

    rig.model.script(tool_calls(call("execute_code", code=source)), after_results(check, "汇总：春季与秋季"))
    async with start(rig):
        await check_reply(await send(rig, "用脚本汇总两条命令"), "汇总：春季与秋季")
        first, final = rig.model.requests
        assert not results(first)
        calls = [c for m in final["messages"] for c in m.get("tool_calls", [])]
        assert [item["function"]["name"] for item in calls] == ["execute_code"]


async def test_gateway_restart_catches_up_once(rig):
    async with start(rig):
        job = await create_job(rig, "every 1h")
    assert rig.jobs.runs(job.id) == []
    rig.now += timedelta(hours=10)
    rig.model.script(reply("补发报告"))
    async with start(rig):
        async with asyncio.timeout(2):
            await rig.scheduler.wait_idle()
        await tick(rig, rig.now + timedelta(seconds=30))
        assert rig.channel.sent == [report("补发报告")]
        run, = rig.jobs.runs(job.id)
        assert run.status == "ok" and run.catch_up
        assert run.scheduled_at == rig.now - timedelta(seconds=30)


async def test_job_created_by_cron_run_is_refused(rig):
    update_config(rig.home, "approvals.timeout_seconds", 1)

    async def try_creating(request, payload):
        assert "cronjob" not in tool_names(payload)
        return await tool_calls(call(
            "cronjob", action="create", schedule="every 1h", prompt="另一个任务",
        ))(request, payload)

    def check_unavailable(values):
        assert "not available" in values[-1]["error"]

    async def try_cli(request, payload):
        check_unavailable(results(payload))
        return await tool_calls(call(
            "terminal", command="pion-agent cron add --schedule 1h --prompt another",
        ))(request, payload)

    def check_denied(values):
        assert values[-1]["status"] == "denied"

    async with start(rig):
        job = await create_job(rig, "1h")
        rig.model.script(try_creating, try_cli, after_results(check_denied, "[SILENT]"))
        run_task = asyncio.create_task(tick(rig, job.next_run_at))
        try:
            await wait_until(lambda: rig.channel.buttons or run_task.done())
            assert rig.channel.buttons
            chat, text, rows, message_id = rig.channel.buttons[0]
            assert chat == "c1" and "pion-agent cron add" in text
            assert [button.label for row in rows for button in row] == ["允许一次", "拒绝"]
        finally:
            await run_task
        check_denied(results(rig.model.requests[-1]))
        assert (message_id, "已超时") in rig.channel.closed
        assert [item.id for item in rig.jobs.list(include_completed=True)] == [job.id]
        run, = rig.jobs.runs(job.id)
        assert run.status == "denied" and "超时" in run.detail
        assert len(rig.channel.sent) == 1 and "超时" in rig.channel.sent[0][1]


def guarded_script(rig):
    path = rig.home.root / "approval-marker"
    path.mkdir()
    (path / "marker").write_text("等待批准")
    command = f"rm -rf {shlex.quote(str(path))}"
    return path, command, (
        "from pion_tools import terminal\n"
        f"result = terminal(command={command!r})\n"
        "print('删除完成' if result.get('exit_code') == 0 else '删除失败')\n"
    )


async def click_once(rig, chat, *, user="u1"):
    (_, _, rows, message_id), = [item for item in rig.channel.buttons if item[0] == chat]
    once, = [button for row in rows for button in row if button.label == "允许一次"]
    await rig.channel.click(message_id, once.data, user_id=user)


async def test_delegated_child_runs_script_under_guardrail(rig):
    path, command, source = guarded_script(rig)

    def check_script(values):
        value, = values
        assert (value["status"], value["output"], value["tool_calls"]) == ("ok", "删除完成\n", 1)

    def check_child(values):
        value, = values
        child, = value["results"]
        assert (child["status"], child["summary"]) == ("ok", "子代理确认删除")

    rig.model.script(
        tool_calls(call("delegate_task", goal="删除测试目录")),
        tool_calls(call("execute_code", code=source)),
        after_results(check_script, "子代理确认删除"),
        after_results(check_child, "收到子代理总结：已删除"),
    )
    async with start(rig):
        stream = await send(rig, "委派删除")
        await wait_until(lambda: rig.channel.buttons)
        (chat, prompt, _, _), = rig.channel.buttons
        assert chat == "c1" and command in prompt
        assert path.is_dir() and len(rig.model.requests) == 2
        await click_once(rig, "c1")
        await check_reply(stream, "收到子代理总结：已删除")
        assert not path.exists()


async def test_stop_during_delegation_and_script(rig):
    marker = rig.home.root / "script.pid"
    source = (
        "import os\nfrom pathlib import Path\nfrom threading import Event\n"
        f"Path({str(marker)!r}).write_text(str(os.getpid()) + '\\n' + str(Path(__file__).parent))\n"
        "Event().wait()\n"
    )
    rig.model.script(
        tool_calls(call("delegate_task", goal="运行脚本")),
        tool_calls(call("execute_code", code=source)),
    )
    async with start(rig):
        stream = await send(rig, "开始执行")
        await wait_until(lambda: marker.exists() and marker.stat().st_size > 0)
        pid_text, directory = marker.read_text().splitlines()
        pid = int(pid_text)
        script_dir = Path(directory)
        os.kill(pid, 0)
        assert (script_dir / "tools.sock").is_socket()
        async with asyncio.timeout(3):
            await rig.channel.inject("/stop")
            await rig.gateway.wait_idle()
        assert stream.done.is_set() and stream.note == "（已中断）"
        assert not rig.gateway.is_busy("pion:dm:c1")
        assert_gone(pid)
        assert not script_dir.exists()


async def test_restricted_user_has_none_of_the_three(rig):
    rig.model.script(reply("收到"))
    async with start(rig):
        await check_reply(await send(rig, "你好", guest=True), "收到")
        payload, = rig.model.requests
        assert tool_names(payload) == {"web_extract"}


async def test_cron_admin_via_console(rig):
    async def ignore(_event):
        pass

    async with start(rig):
        job = await create_job(rig, "every 1h")
        console = SocketBackend(rig.home.console_socket)
        await console.connect(ignore)
        try:
            listing = await console.request("admin", argv=["cron", "list"])
            assert listing["code"] == 0 and job.id in listing["output"]
            before, = (await console.request("status"))["cron"]
            assert (before["id"], before["state"]) == (job.id, "active")
            paused = await console.request("admin", argv=["cron", "pause", job.id])
            assert paused["code"] == 0 and job.id in paused["output"]
            after, = (await console.request("status"))["cron"]
            assert (after["id"], after["state"]) == (job.id, "paused")
            await tick(rig, job.next_run_at)
            assert rig.jobs.runs(job.id) == [] and rig.channel.sent == []
            assert len(rig.model.requests) == 2
        finally:
            await console.close()


async def test_quiet_start_still_holds(rig, connections):  # noqa: F811 — pytest fixture
    async with start(rig):
        await tick(rig, rig.now + timedelta(seconds=30))
        assert rig.model.requests == []
        assert connections == []
        assert rig.jobs.list(include_completed=True) == []


async def test_restricted_dm_cron_approval_reaches_home_chat(rig):
    update_config(rig.home, "tools.restricted", ["cron", "terminal"])
    path, command, _ = guarded_script(rig)

    def check_command(values):
        value, = values
        assert value["exit_code"] == 0

    async with start(rig):
        job = await create_job(rig, "1h", guest=True, prompt="清理测试目录")
        rig.model.script(
            tool_calls(call("terminal", command=command)),
            after_results(check_command, "测试目录已清理"),
        )
        run_task = asyncio.create_task(tick(rig, job.next_run_at))
        try:
            await wait_until(lambda: len(rig.channel.buttons) == 2 or run_task.done())
            assert {item[0] for item in rig.channel.buttons} == {"guest-chat", "c1"}
            assert all(command in item[1] for item in rig.channel.buttons)
            await click_once(rig, "guest-chat", user="guest")
            assert rig.channel.answers[-1][1] == "只有主人可以操作"
            assert path.is_dir()
            await click_once(rig, "c1")
            await run_task
        finally:
            if not run_task.done():
                run_task.cancel()
                await asyncio.gather(run_task, return_exceptions=True)
        assert not path.exists()
        assert rig.channel.sent == [report("测试目录已清理", chat="guest-chat")]
        run, = rig.jobs.runs(job.id)
        assert run.status == "ok" and run.delivery == "sent"
