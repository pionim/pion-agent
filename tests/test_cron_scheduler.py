import asyncio
import io
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fakes.channel import FakeChannel
from fakes.model_server import FakeModelServer, http_error, reply, tool_calls
from test_gateway import approve
from test_run import configure_model

from pion_agent.cli import chat_cmd, run_cmd
from pion_agent.cli.main import Runtime, build_runtime
from pion_agent.config import update_config
from pion_agent.console.channel import ConsoleChannel
from pion_agent.cron.jobs import JobStore, Origin
from pion_agent.cron.schedule import parse_schedule
from pion_agent.tools.registry import Tool

NOW = datetime(2026, 12, 13, 8, 59, tzinfo=UTC)
ORIGIN = Origin("fake", "dm", "c1", "u1", "主人", "owner")
DELIVERY = ("fake", "dm", "c1")


async def until(condition):
    async with asyncio.timeout(2):
        while not condition():
            await asyncio.sleep(0)


@pytest.fixture
async def rig(home):
    from pion_agent.cron.scheduler import Scheduler

    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        update_config(home, "timezone", "UTC")
        update_config(home, "groups", {"fake:g1": {"toolsets": ["terminal"]}})
        runtime = build_runtime(home)
        runtime.config = replace(runtime.config, approvals_timeout=0.03)
        channel = FakeChannel()
        console = ConsoleChannel(runtime.console_secrets)
        gateway = runtime.build_gateway([channel, console])
        approve(runtime.identity, owner=True)
        await gateway.start()
        now = [NOW]

        async def sleep(seconds):
            assert seconds == runtime.config.cron_tick_seconds
            await asyncio.Future()

        jobs = JobStore(home.cron_dir)
        scheduler = Scheduler(runtime, gateway, jobs, clock=lambda: now[0], sleep=sleep)

        def create(schedule="0 9 * * *", *, store=jobs, origin=ORIGIN, deliver=DELIVERY,
                   name="晨报", skills=()):
            return store.create(
                name=name, prompt=f"请完成{name}",
                schedule=parse_schedule(schedule, now=now[0], tz=UTC),
                skills=skills, origin=origin, deliver=deliver, now=now[0],
            )

        async def tick(*, minutes=0, idle=True):
            now[0] += timedelta(minutes=minutes)
            async with asyncio.timeout(2):
                await scheduler.tick()
                if idle:
                    await scheduler.wait_idle()

        try:
            yield SimpleNamespace(
                runtime=runtime, gateway=gateway, channel=channel, jobs=jobs, scheduler=scheduler,
                create=create, tick=tick, now=now, model=model, console=console, cron_dir=home.cron_dir,
            )
        finally:
            await scheduler.stop()
            await gateway.stop()
            await runtime.aclose()
            runtime.store.close()


async def test_due_job_runs_and_delivers(rig):
    job = rig.create()
    rig.model.script(reply("今日晴"))
    await rig.tick(minutes=1)
    assert rig.channel.sent == [("c1", "【定时任务：晨报】\n今日晴")]
    run, = rig.jobs.runs(job.id)
    assert (run.status, run.delivery, run.catch_up) == ("ok", "sent", False)
    assert run.scheduled_at == run.started_at == run.finished_at == rig.now[0]
    assert rig.jobs.get(job.id).next_run_at == rig.now[0] + timedelta(days=1)


async def test_fresh_session_each_run(rig):
    job = rig.create()
    rig.model.script(reply("第一次"), reply("第二次"))
    await rig.tick(minutes=1)
    await rig.tick(minutes=1440)
    for request in rig.model.requests:
        system, user = request["messages"]
        assert system["role"] == "system" and "unattended scheduled run" in system["content"]
        assert user == {"role": "user", "content": job.prompt}
    second, first = rig.jobs.runs(job.id)
    assert first.session_id is not None and second.session_id != first.session_id
    for run in (first, second):
        session = rig.runtime.store.current_session(f"cron:{job.id}:{run.run_id}")
        assert session.id == run.session_id


async def test_not_due_does_nothing(rig):
    job = rig.create()
    await rig.tick()
    assert rig.model.requests == rig.channel.sent == rig.jobs.runs(job.id) == []
    assert rig.jobs.get(job.id) == job


async def test_paused_job_does_not_run(rig):
    job = rig.create()
    paused = rig.jobs.update(job.id, state="paused", run_now=True)
    await rig.tick(minutes=1)
    assert rig.model.requests == rig.channel.sent == rig.jobs.runs(job.id) == []
    assert rig.jobs.get(job.id) == paused


async def test_once_job_completes(rig):
    job = rig.create("1m")
    rig.model.script(reply("完成"))
    await rig.tick(minutes=1)
    completed = rig.jobs.get(job.id)
    assert completed.state == "completed" and completed.next_run_at is None
    await rig.tick(minutes=1)
    assert len(rig.model.requests) == len(rig.jobs.runs(job.id)) == 1


@pytest.mark.parametrize("schedule", ["every 1m", "* * * * *"])
async def test_catch_up_only_latest(rig, schedule):
    job = rig.create(schedule)
    rig.model.script(reply("补跑"))
    await rig.tick(minutes=4320)
    run, = rig.jobs.runs(job.id)
    assert run.catch_up and run.status == "ok"
    assert run.scheduled_at == rig.now[0]
    assert rig.now[0] < rig.jobs.get(job.id).next_run_at <= rig.now[0] + timedelta(minutes=1)


async def test_expired_once_job_catches_up_once(rig):
    job = rig.create("1m")
    rig.now[0] += timedelta(days=2, minutes=1)
    rig.model.script(reply("补跑"))
    async with asyncio.timeout(2):
        await rig.scheduler.start()
        await rig.scheduler.wait_idle()
    await rig.tick()
    run, = rig.jobs.runs(job.id)
    assert run.catch_up and run.scheduled_at == job.next_run_at
    assert rig.jobs.get(job.id).state == "completed"
    assert len(rig.model.requests) == 1


async def test_overlap_is_skipped(rig):
    job = rig.create("every 1m")
    release = asyncio.Event()

    async def block(request, payload):
        await release.wait()
        return await reply("完成")(request, payload)

    rig.model.script(block)
    await rig.tick(minutes=1, idle=False)
    await until(lambda: len(rig.model.requests) == 1)
    await rig.tick(minutes=1, idle=False)
    skipped, running = rig.jobs.runs(job.id)
    assert (skipped.status, running.status) == ("skipped", "running")
    assert skipped.scheduled_at == rig.now[0]
    assert rig.jobs.get(job.id).next_run_at == rig.now[0] + timedelta(minutes=1)
    assert len(rig.model.requests) == 1
    release.set()
    await rig.tick()
    assert [run.status for run in rig.jobs.runs(job.id)] == ["skipped", "ok"]


async def test_max_parallel(rig):
    jobs = [rig.create(f"{minute}m", name=str(minute)) for minute in (5, 2, 4, 1, 3)]
    release = asyncio.Event()

    async def block(request, payload):
        await release.wait()
        return await reply("完成")(request, payload)

    rig.model.script(*([block] * 5))
    await rig.tick(minutes=5, idle=False)
    await until(lambda: len(rig.model.requests) == 3)
    assert {job.name for job in jobs if rig.jobs.runs(job.id)} == {"1", "2", "3"}
    assert {job.name for job in jobs if rig.jobs.get(job.id).state == "active"} == {"4", "5"}
    release.set()
    async with asyncio.timeout(2):
        await rig.scheduler.wait_idle()
    await rig.tick()
    assert len(rig.model.requests) == 5
    assert {r["messages"][-1]["content"] for r in rig.model.requests[3:]} == {"请完成4", "请完成5"}


async def test_run_now_flag(rig):
    job = rig.create("0 9 * * *")
    rig.now[0] -= timedelta(days=1)
    rig.jobs.update(job.id, run_now=True)
    rig.model.script(reply("立即"))
    await rig.tick()
    updated = rig.jobs.get(job.id)
    assert updated.next_run_at == job.next_run_at and not updated.run_now
    run, = rig.jobs.runs(job.id)
    assert run.status == "ok" and not run.catch_up and run.scheduled_at == rig.now[0]


@pytest.mark.parametrize("text", ["  [SILENT]\n", ""])
async def test_silent_reply_not_delivered(rig, text):
    job = rig.create()
    rig.model.script(reply(text))
    await rig.tick(minutes=1)
    assert rig.channel.sent == []
    run, = rig.jobs.runs(job.id)
    assert (run.status, run.delivery) == ("ok", "silent")


@pytest.mark.parametrize("failure", ["missing", "send", "no_home", "revoked_group"])
async def test_delivery_fallback_to_home(rig, monkeypatch, caplog, failure):
    if failure == "no_home":
        monkeypatch.setattr(rig.gateway, "home_chat", lambda: None)
    original = rig.channel.send_text

    async def send(chat, text):
        if chat == "broken":
            raise OSError("对话不存在")
        await original(chat, text)

    monkeypatch.setattr(rig.channel, "send_text", send)
    targets = {
        "send": ("fake", "dm", "broken"),
        "revoked_group": ("fake", "group", "revoked"),
    }
    job = rig.create(deliver=targets.get(failure, ("missing", "dm", "other")))
    rig.model.script(reply("结果"))
    await rig.tick(minutes=1)
    run, = rig.jobs.runs(job.id)
    assert run.status == "ok"
    if failure == "no_home":
        assert run.delivery == "failed" and rig.channel.sent == []
        assert any(record.levelname == "WARNING" and "投递" in record.message
                   for record in caplog.records)
    else:
        assert run.delivery == "fallback"
        (chat, text), = rig.channel.sent
        assert chat == "c1" and "原投递目标不可用" in text and text.endswith("结果")


async def test_turn_error_is_recorded_and_delivered(rig):
    job = rig.create()
    rig.model.script(http_error(401))
    await rig.tick(minutes=1)
    run, = rig.jobs.runs(job.id)
    assert (run.status, run.delivery) == ("error", "sent")
    assert "拒绝了密钥" in run.detail
    (chat, text), = rig.channel.sent
    assert chat == "c1" and "失败" in text and "拒绝了密钥" in text


async def test_creator_revoked_pauses_job(rig):
    approve(rig.runtime.identity, user="other", chat="c2", owner=True)
    job = rig.create()
    assert rig.runtime.identity.revoke("fake", "u1")
    await rig.tick(minutes=1)
    await rig.tick(minutes=1)
    paused = rig.jobs.get(job.id)
    assert paused.state == "paused" and paused.paused_reason
    assert rig.model.requests == []
    (chat, text), = rig.channel.sent
    assert chat == "c2" and paused.paused_reason in text and "晨报" in text


def tool_names(request):
    return {tool["function"]["name"] for tool in request["tools"]}


async def test_creator_demoted_runs_restricted(rig):
    job = rig.create()
    assert rig.runtime.identity.owner_remove("fake", "u1")
    rig.model.script(reply("完成"))
    await rig.tick(minutes=1)
    request, = rig.model.requests
    assert "terminal" not in tool_names(request)
    assert rig.jobs.runs(job.id)[0].status == "ok"


def approve_group(rig):
    identity = rig.runtime.identity
    code = identity.request_group_code("fake", "g1", "群")
    identity.approve("fake", code)


@pytest.mark.parametrize("deliver", [("fake", "group", "g1"), DELIVERY])
async def test_group_job_preloads_only_granted_skills(rig, deliver, home):
    approve_group(rig)
    for name, body in (("a", "甲步骤"), ("b", "乙步骤")):
        rig.runtime._services["skills"].create(
            name, f"---\nname: {name}\ndescription: d\n---\n{body}\n",
        )
    update_config(home, "groups", {"fake:g1": {"toolsets": ["skills"], "skills": ["a"]}})
    update_config(home, "tools.restricted", ["skills"])
    await rig.runtime.reload()
    rig.create(
        skills=("a", "b"), deliver=deliver,
        origin=replace(ORIGIN, chat_kind="group", chat_id="g1", role="restricted"),
    )
    rig.model.script(reply("完成"), reply("完成"))
    await rig.tick(minutes=1)
    text = rig.model.requests[0]["messages"][-1]["content"]
    assert "甲步骤" in text and "乙步骤" not in text and "技能 b 不可用" in text
    prompt = rig.model.requests[0]["messages"][0]["content"]
    assert "- a:" in prompt and "- b:" not in prompt
    update_config(home, "groups", {"fake:g1": {"toolsets": ["skills"], "skills": []}})
    await rig.runtime.reload()
    await rig.tick(minutes=1440)
    assert "甲步骤" not in rig.model.requests[1]["messages"][-1]["content"]


async def test_group_job_delegate_inherits_origin_grant(rig, home):
    from test_skills import make_skill

    approve_group(rig)
    for name in ("a", "b"):
        make_skill(home.skills_dir, name)
    update_config(home, "group_defaults", {"toolsets": ["skills", "delegation"], "skills": ["b"]})
    update_config(home, "tools.restricted", ["skills", "delegation"])
    update_config(home, "groups", {"fake:g1": {"skills": ["a"]}})
    await rig.runtime.reload()
    rig.create(
        deliver=DELIVERY, origin=replace(ORIGIN, chat_kind="group", chat_id="g1", role="restricted"),
    )
    rig.model.script(
        tool_calls(("delegate_task", json.dumps({"goal": "检查技能"}))),
        reply("子任务完成"), reply("完成"),
    )
    await rig.tick(minutes=1)
    _, child, _ = rig.model.requests
    prompt = child["messages"][0]["content"]
    assert "- a:" in prompt and "- b:" not in prompt


async def test_group_job_inherits_default_toolsets(rig):
    approve_group(rig)
    rig.runtime.config = replace(
        rig.runtime.config, group_toolsets={}, has_group_defaults=True,
        group_default_toolsets=("terminal",),
    )
    rig.create(
        origin=replace(ORIGIN, chat_kind="group", chat_id="g1", role="restricted"),
        deliver=("fake", "group", "g1"),
    )
    rig.model.script(reply("群结果"))
    await rig.tick(minutes=1)
    request, = rig.model.requests
    assert tool_names(request) == {"terminal", "process_manage"}


async def test_group_job_runs_under_group_rules(rig):
    approve_group(rig)
    job = rig.create(
        origin=replace(ORIGIN, chat_kind="group", chat_id="g1", role="restricted"),
        deliver=("fake", "group", "g1"),
    )
    rig.model.script(reply("群结果"))
    await rig.tick(minutes=1)
    request, = rig.model.requests
    assert tool_names(request) == {"terminal", "process_manage"}
    run, = rig.jobs.runs(job.id)
    session = rig.runtime.store.current_session(f"cron:{job.id}:{run.run_id}")
    assert session.role == "restricted"
    assert rig.channel.sent == [("g1", "【定时任务：晨报】\n群结果")]
    assert rig.runtime.identity.revoke_group("fake", "g1")
    await rig.tick(minutes=1440)
    assert rig.jobs.get(job.id).state == "paused"
    assert len(rig.model.requests) == 1


async def test_skills_are_prepended(rig):
    rig.runtime._services["skills"].create(
        "weather", "---\nname: weather\ndescription: Weather\n---\n先查询城市。\n",
    )
    job = rig.create(skills=("weather", "x"))
    rig.model.script(reply("完成"))
    await rig.tick(minutes=1)
    text = rig.model.requests[0]["messages"][-1]["content"]
    assert text.index("先查询城市。") < text.index("技能 x 不可用") < text.index(job.prompt)
    assert rig.jobs.runs(job.id)[0].status == "ok"


async def test_cron_mode_cannot_manage_cron(rig, monkeypatch):
    async def create(args, ctx):
        rig.create()
        return {"created": True}

    tool = Tool("cronjob", "cron", "Create a job", {"type": "object", "properties": {}}, create)
    monkeypatch.setitem(rig.runtime.registry._tools, tool.name, tool)
    rig.create()
    rig.model.script(tool_calls(("cronjob", '{"action":"create","prompt":"复制"}')), reply("完成"))
    await rig.tick(minutes=1)
    first, second = rig.model.requests
    assert "cronjob" not in tool_names(first)
    result = second["messages"][-1]
    assert result["role"] == "tool"
    assert json.loads(result["content"]) == {"error": "Tool not available in this conversation: cronjob"}
    assert len(rig.jobs.list()) == 1


def script_command(rig):
    marker = rig.runtime.home.root / "marker"
    marker.touch(mode=0o600)
    command = "chmod -R u+x marker"
    rig.model.script(
        tool_calls(("terminal", json.dumps({
            "command": command, "workdir": str(marker.parent),
        }))),
        reply("检查完成"),
    )
    return marker, command


@pytest.mark.parametrize("target,answer_chat", [
    ("dm", "other"), ("group", "g1"), ("group", "c1"), ("group", "local"),
])
async def test_approval_goes_to_delivery_target(rig, target, answer_chat):
    if target == "group":
        approve_group(rig)
    delivery_chat = "g1" if target == "group" else "other"
    job = rig.create(deliver=("fake", target, delivery_chat))
    marker, _ = script_command(rig)
    rig.runtime._services["approvals"].reconfigure(replace(rig.runtime.config, approvals_timeout=2))
    console_events = []

    async def record(event):
        console_events.append(event)

    rig.console.subscribe(record)
    await rig.tick(minutes=1, idle=False)
    chats = {delivery_chat, "c1"} if target == "group" else {delivery_chat}
    await until(lambda: len(rig.channel.buttons) >= len(chats) and bool(console_events))
    assert {item[0] for item in rig.channel.buttons} == chats
    assert marker.stat().st_mode & 0o777 == 0o600
    prompt, = console_events
    assert prompt["event"] == "prompt"
    assert [option["label"] for option in prompt["options"]] == ["允许一次", "拒绝"]
    if answer_chat == "local":
        await rig.console.answer(prompt["message_id"], prompt["options"][0]["value"])
    for chat, _, (buttons,), message_id in rig.channel.buttons:
        assert [button.label for button in buttons] == ["允许一次", "拒绝"]
        if chat == answer_chat:
            await rig.channel.click(message_id, buttons[0].data)
    await rig.tick()
    assert marker.stat().st_mode & 0o777 == 0o700
    assert rig.jobs.runs(job.id)[0].status == "ok"
    assert console_events[-1]["event"] == "prompt_closed"


async def test_approval_timeout_marks_denied(rig):
    job = rig.create()
    marker, command = script_command(rig)
    await rig.tick(minutes=1)
    run, = rig.jobs.runs(job.id)
    assert marker.stat().st_mode & 0o777 == 0o600
    assert rig.channel.closed[-1][1] == "已超时"
    assert (run.status, run.delivery) == ("denied", "sent") and command in run.detail
    (chat, text), = rig.channel.sent
    assert chat == "c1" and "检查完成" in text and "没有获批" in text and text.endswith(command)


async def test_stop_interrupts_running_job(rig):
    job = rig.create()

    async def block(request, payload):
        await asyncio.Future()

    rig.model.script(block)
    await rig.tick(minutes=1, idle=False)
    await until(lambda: bool(rig.model.requests))
    async with asyncio.timeout(2):
        await rig.scheduler.stop()
        await rig.scheduler.wait_idle()
    run, = rig.jobs.runs(job.id)
    assert (run.status, run.delivery) == ("interrupted", "none")
    assert run.finished_at == rig.now[0] and rig.channel.sent == []


async def test_start_marks_stale_runs_and_does_not_rerun(rig):
    job = rig.create()
    run = rig.jobs.start_run(job, scheduled_at=NOW - timedelta(days=1), started_at=NOW, catch_up=False)
    async with asyncio.timeout(2):
        await rig.scheduler.start()
        await rig.scheduler.wait_idle()
    result, = rig.jobs.runs(job.id)
    assert result.run_id == run.run_id and result.status == "interrupted"
    assert rig.model.requests == []
    assert rig.jobs.get(job.id).next_run_at == job.next_run_at


async def test_start_prunes_completed_once_jobs_older_than_30_days(rig):
    rig.now[0] -= timedelta(days=31)
    old = rig.create("1m")
    long_running = rig.create("1m")
    rig.model.script(reply("旧结果"), reply("近期结果"))
    # 分别保留一次开始早、结束晚的记录，模拟任务的运行跨过清理阈值。
    long_run = rig.jobs.start_run(
        long_running, scheduled_at=long_running.next_run_at,
        started_at=long_running.next_run_at, catch_up=False,
    )
    rig.jobs.update(long_running.id, state="completed", next_run_at=None)
    rig.jobs.finish_run(
        long_run, finished_at=long_running.next_run_at + timedelta(days=2),
        status="ok", delivery="sent", detail="", session_id=None,
    )
    await rig.tick(minutes=1)
    rig.now[0] += timedelta(days=2)
    recent = rig.create("1m")
    await rig.tick(minutes=1)
    rig.now[0] += timedelta(days=29)
    async with asyncio.timeout(2):
        await rig.scheduler.start()
        await rig.scheduler.wait_idle()
    assert rig.jobs.get(old.id) is None
    assert rig.jobs.get(long_running.id).state == "completed"
    assert rig.jobs.get(recent.id).state == "completed"
    assert len(rig.model.requests) == 2


async def test_stop_after_claim_before_agent_starts(rig):
    job = rig.create()
    await rig.tick(minutes=1, idle=False)
    assert rig.jobs.runs(job.id)[0].status == "running"
    await rig.scheduler.stop()
    run, = rig.jobs.runs(job.id)
    assert run.status == "interrupted" and run.session_id is None
    assert rig.model.requests == rig.channel.sent == []


async def test_clock_set_back(rig):
    job = rig.create("every 1h")
    rig.model.script(reply("第一次"), reply("第二次"))
    await rig.tick(minutes=60)
    target = rig.jobs.get(job.id).next_run_at
    rig.now[0] -= timedelta(hours=1)
    for _ in range(3):
        await rig.tick(minutes=10)
    assert len(rig.model.requests) == len(rig.jobs.runs(job.id)) == 1
    rig.now[0] = target
    await rig.tick()
    assert len(rig.model.requests) == len(rig.jobs.runs(job.id)) == 2


async def test_jobs_edited_on_disk_take_effect(rig):
    await rig.tick()
    external = JobStore(rig.runtime.home.cron_dir)
    job = rig.create("every 1m", store=external)
    removed = rig.create("every 1m", store=external)
    assert external.remove(removed.id)
    rig.model.script(reply("完成"))
    await rig.tick(minutes=1)
    external.update(job.id, state="paused")
    await rig.tick(minutes=1)
    assert len(rig.model.requests) == len(rig.jobs.runs(job.id)) == 1
    assert rig.jobs.get(removed.id) is None


async def test_run_gateway_starts_and_stops_scheduler(home, monkeypatch):
    monkeypatch.chdir(home.root.parent)
    monkeypatch.setattr("tempfile.tempdir", ".")
    home = replace(home, root=home.root.relative_to(home.root.parent))
    channel = FakeChannel()
    monkeypatch.setattr(run_cmd, "build_channels", lambda *args: [channel])
    built = []
    original = Runtime.build_scheduler

    def capture(runtime, gateway):
        scheduler = original(runtime, gateway)
        built.append(scheduler)
        return scheduler

    monkeypatch.setattr(Runtime, "build_scheduler", capture)
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        runtime = build_runtime(home)
        approve(runtime.identity, owner=True)
        jobs = runtime._services["cron_jobs"]
        instant = datetime.now(UTC) - timedelta(minutes=10)
        job = jobs.create(
            name="网关", prompt="请运行", schedule=parse_schedule("1m", now=instant, tz=UTC),
            skills=(), origin=ORIGIN, deliver=DELIVERY, now=instant,
        )

        async def block(request, payload):
            await asyncio.Future()

        model.script(block)
        stop = asyncio.Event()
        task = asyncio.create_task(run_cmd.run_gateway(runtime, stop=stop))
        try:
            await until(lambda: bool(model.requests) or task.done())
            if task.done():
                task.result()
                pytest.fail("网关在收到停止信号前退出")
            assert len(built) == 1 and built[0] is not None
            assert jobs.runs(job.id)[0].status == "running"
        finally:
            stop.set()
            await asyncio.wait_for(task, 2)
            runtime.store.close()
        assert task.result() == 0 and channel.handler is None
        assert jobs.runs(job.id)[0].status == "interrupted"
        assert not any(t.get_name().startswith(("cron:", "cron-scheduler"))
                       for t in asyncio.all_tasks())

        update_config(home, "cron.enabled", False)
        runtime = build_runtime(home)
        try:
            assert await run_cmd.run_gateway(runtime, stop=stop) == 0
        finally:
            runtime.store.close()
        assert built[-1] is None and len(built) == 2

        update_config(home, "cron.enabled", True)
        runtime = build_runtime(home)
        monkeypatch.setattr("sys.stdin", io.StringIO(""))
        try:
            assert await chat_cmd.run(SimpleNamespace(plain=True), runtime) == 0
        finally:
            runtime.store.close()
        assert len(built) == 2


@pytest.mark.parametrize("in_env", [False, True])
async def test_run_record_redacts_failure_note(rig, monkeypatch, in_env):
    from pion_agent.agent import TurnResult

    name = "TASK12_TEST_API_KEY"
    monkeypatch.delenv(name, raising=False)
    if in_env:
        rig.runtime.home.env_file.unlink()
        monkeypatch.setenv(name, "test-model-secret")
    monkeypatch.setenv("SHLVL", "0")
    await rig.runtime.reload()

    async def fail(turn, prompt, sink, cancel):
        await sink.on_finish(note="2026 年 test-model-secret")
        return TurnResult("error", "")

    monkeypatch.setattr(rig.runtime.agent, "run_turn", fail)
    job = rig.create()
    await rig.tick(minutes=1)
    run, = rig.jobs.runs(job.id)
    assert run.status == "error"
    assert run.detail == "2026 年 ***"


@pytest.mark.parametrize("schedule", ["* * * * *", "every 1m"])
async def test_stagger_survives_scheduler_restart(rig, schedule):
    from pion_agent.cron.scheduler import Scheduler

    rig.runtime.config = replace(rig.runtime.config, cron_stagger_seconds=300)
    job = rig.create(schedule)
    rig.now[0] = job.next_run_at
    await rig.tick()
    assert rig.jobs.runs(job.id) == []
    assert rig.jobs.get(job.id).next_run_at == job.next_run_at

    # Scan one second at a time to observe the claim threshold.
    rig.model.script(reply("完成"))
    for seconds in range(1, 61):
        rig.now[0] = job.next_run_at + timedelta(seconds=seconds)
        await rig.tick()
        if rig.jobs.runs(job.id):
            break
    run, = rig.jobs.runs(job.id)
    assert run.scheduled_at == job.next_run_at
    assert timedelta(0) < run.started_at - run.scheduled_at < timedelta(seconds=60)
    assert not run.catch_up

    rig.jobs.update(job.id, next_run_at=job.next_run_at)
    restarted = Scheduler(
        rig.runtime, rig.gateway, JobStore(rig.cron_dir), clock=lambda: rig.now[0],
    )
    rig.model.script(reply("完成"))
    rig.now[0] = run.started_at - timedelta(seconds=1)
    await restarted.tick()
    assert len(rig.jobs.runs(job.id)) == 1
    rig.now[0] = run.started_at
    await restarted.tick()
    await restarted.wait_idle()
    assert len(rig.jobs.runs(job.id)) == 2


@pytest.mark.parametrize("slow", [False, True])
async def test_stagger_catch_up_waits_for_newest_slot(rig, slow):
    rig.runtime.config = replace(rig.runtime.config, cron_stagger_seconds=59)
    job = rig.create()
    release = asyncio.Event()

    async def respond(request, payload):
        if slow:
            await release.wait()
        return await reply("Done")(request, payload)

    rig.model.script(respond)
    pending = job.next_run_at + timedelta(days=1)
    rig.now[0] = pending
    await rig.tick(idle=False)
    before_deadline = rig.jobs.runs(job.id)
    next_before_deadline = rig.jobs.get(job.id).next_run_at

    rig.now[0] += timedelta(seconds=59)
    await rig.tick(idle=not slow)
    if slow:
        await until(lambda: len(rig.model.requests) == 1)
        await rig.tick(idle=False)
        release.set()
        await rig.scheduler.wait_idle()
    assert before_deadline == []
    assert next_before_deadline == job.next_run_at
    run, = rig.jobs.runs(job.id)
    assert run.catch_up and run.scheduled_at == pending and run.status == "ok"
    assert rig.jobs.get(job.id).next_run_at == pending + timedelta(days=1)


@pytest.mark.parametrize(("schedule", "delay"), [("* * * * *", 59), ("0 9 * * *", 180)])
async def test_stagger_limit_uses_slot_spacing(rig, monkeypatch, schedule, delay):
    from pion_agent.cron import scheduler

    monkeypatch.setattr(scheduler, "_stagger", lambda job, slot, limit: timedelta(seconds=limit))
    rig.runtime.config = replace(
        rig.runtime.config, cron_tick_seconds=90, cron_stagger_seconds=300,
    )
    job = rig.create(schedule)
    rig.model.script(reply("Done"))
    rig.now[0] = job.next_run_at + timedelta(seconds=delay - 1)
    await rig.tick()
    assert rig.jobs.runs(job.id) == []
    rig.now[0] += timedelta(seconds=1)
    await rig.tick()
    run, = rig.jobs.runs(job.id)
    assert run.scheduled_at == job.next_run_at


async def test_stagger_allows_once_and_manual_at_nominal_time(rig):
    rig.runtime.config = replace(rig.runtime.config, cron_stagger_seconds=30)
    once = rig.create("1m")
    repeating = rig.create("* * * * *")
    rig.jobs.update(repeating.id, run_now=True)
    rig.model.script(reply("完成"), reply("立即"), reply("错峰"))
    await rig.tick(minutes=1)
    assert rig.jobs.get(once.id).state == "completed"
    assert rig.jobs.get(repeating.id).next_run_at == repeating.next_run_at
    assert not rig.jobs.get(repeating.id).run_now
    manual, = rig.jobs.runs(repeating.id)
    assert manual.started_at == rig.now[0] and not manual.catch_up

    rig.now[0] += timedelta(seconds=30)
    await rig.tick()
    assert len(rig.jobs.runs(repeating.id)) == 2
