import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
import test_agent
import test_approval
import test_gateway
from fakes.model_server import (
    FakeModelServer,
    _chunk_writer,
    _start_stream,
    http_error,
    reply,
    tool_calls,
)
from test_agent import CTX, RecordingSink, history
from test_run import configure_model

from pion_agent.agent import Agent
from pion_agent.approval import ApprovalManager
from pion_agent.cli.main import build_runtime
from pion_agent.cron.jobs import JobStore
from pion_agent.identity import Role
from pion_agent.prompts_io import Prompter
from pion_agent.store import SearchScope
from pion_agent.tools import build_registry
from pion_agent.tools.registry import Tool, ToolContext, toolsets_for_turn

session = test_agent.session
running = test_gateway.running
PARENT = "请委派"
GROUPS = ("cron", "delegation", "memory", "messaging", "clarify", "kanban")


async def echo(args, ctx):
    return {"session": ctx.session_id}


@pytest.fixture
def setup(home, session):
    _, server, store, config, model = session
    registry = build_registry()
    registry.register(Tool("echo", "web", "Echo.", {"type": "object"}, echo))
    # 调度由另一个任务实现。独立运行时也测到 cron 工具集的裁剪。
    if registry.get("cronjob") is None:
        registry.register(Tool("cronjob", "cron", "Cron.", {"type": "object"}, echo))
    services = {
        "store": store,
        "cron_jobs": JobStore(home.cron_dir, max_jobs=config.cron_max_jobs),
        "prompter": SimpleNamespace(can_prompt=lambda _: True),
    }

    def create(**options):
        config_for_turn = replace(config, **options)
        agent = Agent(home, config_for_turn, store, model, registry=registry, services=services)
        services["agent"] = agent
        return agent, ToolContext(CTX, 1, home, config_for_turn, {}, asyncio.Event(), services)

    return server, store, registry, services, create


def first_user(payload):
    return next(msg["content"] for msg in payload["messages"] if msg["role"] == "user")


def schemas(payload):
    return {item["function"]["name"] for item in payload.get("tools", ())}


def call(**args):
    return tool_calls(("delegate_task", json.dumps(args, ensure_ascii=False)))


def by_goal(routes):
    async def route(request, payload):
        return await routes[first_user(payload)](request, payload)

    return route


async def dispatch(registry, ctx, **args):
    allowed = toolsets_for_turn(ctx.turn, ctx.config, registry)
    raw = await registry.dispatch("delegate_task", json.dumps(args), ctx, allowed)
    return json.loads(raw)


async def run_parent(agent, ctx=CTX):
    async with asyncio.timeout(2):
        return await agent.run_turn(ctx, PARENT, RecordingSink(), asyncio.Event())


def parent_result(store):
    return json.loads(history(store)[2]["content"])


async def test_single_goal_returns_summary(setup):
    server, store, _, _, create = setup
    route = by_goal({"查 A": reply("A 的结果")})
    server.script(
        call(goal="查 A"), route, reply("父轮完成"),
    )
    assert (await run_parent(create()[0])).status == "ok"
    _, child, _ = server.requests
    assert first_user(child) == "查 A"
    assert "You are a sub-agent working on one delegated task" in child["messages"][0]["content"]
    [result] = parent_result(store)["results"]
    assert (result["goal"], result["status"], result["summary"]) == ("查 A", "ok", "A 的结果")
    assert result["seconds"] >= 0


async def test_child_process_not_in_parent_context(setup):
    server, store, _, _, create = setup
    server.script(
        call(goal="查 A"),
        tool_calls(("echo", "{}", "child-1"), text="中途文字"),
        tool_calls(("echo", "{}", "child-2")),
        reply("最终总结"),
        reply("父轮完成"),
    )
    assert (await run_parent(create()[0])).status == "ok"
    parent = history(store)
    assert [msg["role"] for msg in parent] == ["user", "assistant", "tool", "assistant"]
    assert [item["function"]["name"] for item in parent[1]["tool_calls"]] == ["delegate_task"]
    assert parent[2]["tool_call_id"] == parent[1]["tool_calls"][0]["id"]
    assert parent_result(store)["results"][0]["summary"] == "最终总结"
    parent_id = store.current_session(CTX.conversation_key).id
    [child] = store.list_sessions(SearchScope(exclude_session_id=parent_id))
    prefix = f"delegate:{parent_id}:"
    assert child.conversation_key.startswith(prefix) and child.conversation_key != prefix
    child_messages = store.messages(child.id)
    assert [msg["tool_call_id"] for msg in child_messages if msg["role"] == "tool"] == [
        "child-1", "child-2",
    ]
    assert child_messages[-1] == {"role": "assistant", "content": "最终总结"}
    assert server.requests[-1]["messages"][1:] == parent[:-1]


async def test_context_is_appended(setup):
    server, _, registry, _, create = setup
    server.script(by_goal({"查 A\n\n背景：只看本周": reply("已查")}))
    result = await dispatch(registry, create()[1], goal="查 A", context="只看本周")
    assert result["results"][0]["summary"] == "已查"
    assert first_user(server.requests[0]) == "查 A\n\n背景：只看本周"


async def test_parallel_tasks_respect_limit(setup):
    server, _, registry, _, create = setup
    release, three_started, four_started = (asyncio.Event() for _ in range(3))
    in_flight = peak = 0

    async def blocked(request, payload):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        if in_flight == 3:
            three_started.set()
        elif in_flight == 4:
            four_started.set()
        try:
            await release.wait()
            return await reply(first_user(payload))(request, payload)
        finally:
            in_flight -= 1

    goals = [f"查 {i}" for i in range(5)]
    server.script(*([by_goal(dict.fromkeys(goals, blocked))] * len(goals)))
    _, ctx = create(delegation_max_concurrent=3)
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        worker = group.create_task(dispatch(registry, ctx, tasks=[{"goal": g} for g in goals]))

        async def unblock():
            await three_started.wait()
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.05):
                    await four_started.wait()
            release.set()

        unblocker = group.create_task(unblock())
        result = await worker
        if "results" not in result:
            unblocker.cancel()
    assert "results" in result, result
    assert peak == 3
    assert [(r["goal"], r["status"], r["summary"]) for r in result["results"]] == [
        (goal, "ok", goal) for goal in goals
    ]


async def test_partial_failure(setup):
    server, _, registry, _, create = setup

    async def slow(request, payload):
        response = await _start_stream(request)
        await _chunk_writer(response, payload)({"role": "assistant", "content": "已有内容"})
        await asyncio.Future()

    routes = {"成功": reply("完成"), "失败": http_error(401), "很慢": slow}
    server.script(*([by_goal(routes)] * 3))
    result = await dispatch(
        registry, create(delegation_timeout=0.3)[1],
        tasks=[{"goal": goal} for goal in routes],
    )
    good, error, timeout = result["results"]
    assert [(r["goal"], r["status"]) for r in (good, error, timeout)] == [
        ("成功", "ok"), ("失败", "error"), ("很慢", "timeout"),
    ]
    assert good["summary"] == "完成"
    assert "认证" in error["summary"] or "密钥" in error["summary"]
    assert "已有内容" in timeout["summary"] and "超时" in timeout["summary"]


async def test_parent_stop_cancels_children(setup):
    server, store, registry, _, create = setup
    started, disconnected = asyncio.Event(), asyncio.Event()
    active = 0

    async def blocked(request, payload):
        nonlocal active
        active += 1
        if active == 2:
            started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            active -= 1
            if active == 0:
                disconnected.set()
            raise

    server.script(*([blocked] * 3))
    _, ctx = create(delegation_max_concurrent=2)
    before = asyncio.all_tasks()
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        worker = group.create_task(dispatch(
            registry, ctx, tasks=[{"goal": g} for g in ("甲", "乙", "排队")],
        ))

        async def stop():
            await started.wait()
            ctx.cancel.set()
            await disconnected.wait()

        stopper = group.create_task(stop())
        result = await worker
        if "results" not in result:
            stopper.cancel()
    assert "results" in result, result
    assert [r["status"] for r in result["results"]] == ["cancelled"] * 3
    assert {first_user(request) for request in server.requests} == {"甲", "乙"}
    assert len(store.list_sessions(SearchScope())) == 2
    assert asyncio.all_tasks() - before == set()


async def test_child_toolsets_default_and_excluded(setup):
    server, store, registry, _, create = setup
    routes = {g: reply(g) for g in ("缺省", "网页", "混合")}
    server.script(
        call(tasks=[
            {"goal": "缺省"},
            {"goal": "网页", "toolsets": ["web"]},
            {"goal": "混合", "toolsets": ["delegation", "cron", "web"]},
        ]),
        *([by_goal(routes)] * 3), reply("父轮完成"),
    )
    assert (await run_parent(create()[0])).status == "ok"
    assert [r["status"] for r in parent_result(store)["results"]] == ["ok"] * 3
    parent, *children, _ = server.requests
    parent_names = schemas(parent)
    assert {"delegate_task", "cronjob", "memory", "send_message", "clarify"} <= parent_names
    excluded = {name for name in parent_names if registry.get(name).toolset in GROUPS}
    web = {name for name in parent_names if registry.get(name).toolset == "web"}
    assert {first_user(child): schemas(child) for child in children} == {
        "缺省": parent_names - excluded, "网页": web, "混合": web,
    }


async def test_group_child_inherits_default_toolsets(setup):
    server, _, _, _, create = setup
    agent, _ = create(has_group_defaults=True, group_default_toolsets=("delegation", "terminal"))
    group = replace(CTX, chat_kind="group", role=Role.RESTRICTED)
    server.script(call(goal="群任务"), reply("子轮完成"), reply("父轮完成"))
    assert (await run_parent(agent, group)).status == "ok"
    _, child, _ = server.requests
    assert schemas(child) == {"terminal", "process_manage"}


async def test_child_index_is_limited_by_subagent_list(setup, home):
    from test_skills import make_skill

    server, _, _, _, create = setup
    make_skill(home.skills_dir, "a")
    make_skill(home.skills_dir, "b")
    agent, _ = create(owner_toolsets=("skills", "delegation"), skills_subagent=("a",))
    server.script(call(goal="子任务"), reply("完成"), reply("父轮"))
    assert (await run_parent(agent)).status == "ok"
    parent, child, _ = server.requests
    assert "- a:" in parent["messages"][0]["content"]
    assert "- b:" in parent["messages"][0]["content"]
    assert "- a:" in child["messages"][0]["content"]
    assert "- b:" not in child["messages"][0]["content"]


async def test_group_child_keeps_group_grant(setup, home):
    from test_skills import make_skill

    server, _, _, _, create = setup
    for name in ("a", "b", "z"):
        make_skill(home.skills_dir, name)
    group = replace(CTX, chat_kind="group", role=Role.RESTRICTED)
    agent, _ = create(
        group_default_toolsets=("skills", "delegation"),
        group_skills={f"{group.channel}:{group.chat_id}": ("a", "b")},
        skills_subagent=("b", "z"),
    )
    server.script(call(goal="群子任务"), reply("完成"), reply("父轮"))
    assert (await run_parent(agent, group)).status == "ok"
    _, child, _ = server.requests
    prompt = child["messages"][0]["content"]
    assert "- b:" in prompt
    assert "- a:" not in prompt
    assert "- z:" not in prompt


async def test_child_cannot_exceed_parent(setup):
    server, store, _, _, create = setup
    restricted = replace(CTX, role=Role.RESTRICTED)
    agent, _ = create(restricted_toolsets=("delegation", "web"))
    server.script(call(goal="尝试终端", toolsets=["terminal"]), reply("完成"), reply("父轮"))
    assert (await run_parent(agent, restricted)).status == "ok"
    parent, child, _ = server.requests
    assert "delegate_task" in schemas(parent)
    assert schemas(child) == set()
    assert parent_result(store)["results"][0]["status"] == "ok"

    # 父轮的显式裁剪与角色限制同样有效，即使子轮重新计算权限。
    server.script(call(goal="再次尝试", toolsets=["terminal"]), reply("完成"), reply("父轮"))
    narrowed = replace(CTX, toolsets=frozenset({"delegation", "web"}))
    assert (await run_parent(agent, narrowed)).status == "ok"
    assert schemas(server.requests[-2]) == set()


async def test_child_cannot_delegate(setup):
    server, _, registry, _, create = setup
    server.script(call(goal="孙任务"), reply("已遇到限制"))
    result = await dispatch(registry, create()[1], goal="子任务")
    assert result["results"][0]["summary"] == "已遇到限制"
    assert len(server.requests) == 2
    assert "delegate_task" not in schemas(server.requests[0])
    [tool_result] = [m for m in server.requests[1]["messages"] if m["role"] == "tool"]
    assert json.loads(tool_result["content"]) == {
        "error": "Tool not available in this conversation: delegate_task",
    }


async def test_child_iteration_limit(setup):
    server, _, registry, _, create = setup
    server.script(*(tool_calls(("echo", "{}", f"echo-{i}")) for i in range(3)))
    result = await dispatch(registry, create(delegation_max_iterations=2)[1], goal="循环")
    [child] = result["results"]
    assert child["status"] == "ok"
    assert "迭代上限（2 次）" in child["summary"]
    assert len(server.requests) == 2


async def test_child_approval_reaches_owner(setup, running, home):
    gateway, channel, identity, *_ = running
    test_gateway.approve(identity, owner=True)
    server, _, registry, services, create = setup
    _, ctx = create()
    ctx.turn = replace(CTX, channel="fake", chat_id="子任务来源", sender_id="u1")
    prompter = Prompter(gateway)
    services.update(prompter=prompter, approvals=ApprovalManager(home, ctx.config, prompter, gateway))
    command = 'rm -rf -- 不存在的测试目录'
    server.script(tool_calls(("terminal", json.dumps({"command": command}))), reply("已停止"))
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        worker = group.create_task(dispatch(registry, ctx, goal="请运行"))
        while not channel.buttons and not worker.done():
            await asyncio.sleep(0)
        assert channel.buttons, worker.result()
        assert channel.buttons[-1][0] == ctx.turn.chat_id
        assert command in channel.buttons[-1][1]
        await test_approval.click(channel, "拒绝")
    assert worker.result()["results"][0]["summary"] == "已停止"
    tool_result = server.requests[1]["messages"][-1]
    assert tool_result["role"] == "tool"
    assert json.loads(tool_result["content"])["status"] == "denied"


async def test_long_summary_truncated(setup):
    server, _, registry, _, create = setup
    server.script(reply("长" * 20001))
    result = await dispatch(registry, create()[1], goal="长回复")
    [child] = result["results"]
    assert child["status"] == "ok"
    assert len(child["summary"]) <= 20000
    assert child["summary"].startswith("长" * 19900)
    assert "20001" in child["summary"] and "截断" in child["summary"]


async def test_long_partial_summary_retains_timeout_notice(setup):
    server, _, registry, _, create = setup

    async def slow(request, payload):
        response = await _start_stream(request)
        await _chunk_writer(response, payload)({"role": "assistant", "content": "长" * 20001})
        await asyncio.Future()

    server.script(slow)
    result = await dispatch(registry, create(delegation_timeout=0.3)[1], goal="长回复")
    [child] = result["results"]
    assert child["status"] == "timeout"
    assert len(child["summary"]) <= 20000
    assert child["summary"].startswith("长" * 19900)
    assert "截断" in child["summary"] and "超时" in child["summary"]


@pytest.mark.parametrize(("args", "reason"), [
    ({"goal": "甲", "tasks": [{"goal": "乙"}]}, "二选一"),
    ({}, "二选一"),
    ({"tasks": []}, "1 到 10"),
    ({"tasks": [{"goal": "甲"}] * 11}, "1 到 10"),
    ({"tasks": [{"context": "缺少目标"}]}, "goal"),
    ({"goal": "甲", "toolsets": "web"}, "toolsets"),
    ({"tasks": [{"goal": "甲", "toolsets": ["web", 1]}]}, "toolsets"),
    ({"goal": " "}, "goal"),
    ({"goal": "甲", "context": 1}, "context"),
])
async def test_bad_arguments(setup, args, reason):
    server, _, registry, _, create = setup
    result = await dispatch(registry, create()[1], **args)
    assert reason in result["error"], result
    assert server.requests == []


async def test_batch_result_stays_json_under_tool_limit(setup):
    server, _, registry, _, create = setup
    server.script(*(reply("长" * 20001) for _ in range(6)))
    result = await dispatch(
        registry, create()[1], tasks=[{"goal": str(i)} for i in range(6)],
    )
    assert [item["goal"] for item in result["results"]] == [str(i) for i in range(6)]
    assert all(
        item["status"] == "ok"
        and item["summary"].startswith("长" * 15000)
        and "20001" in item["summary"]
        for item in result["results"]
    )


async def test_concurrent_parent_calls_share_capacity(setup):
    server, _, registry, _, create = setup
    release, first_started, second_started = (asyncio.Event() for _ in range(3))

    async def first(request, payload):
        first_started.set()
        await release.wait()
        return await reply("第一项")(request, payload)

    async def second(request, payload):
        second_started.set()
        return await reply("第二项")(request, payload)

    server.script(first, second)
    _, ctx = create(delegation_max_concurrent=1)
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        first_call = group.create_task(dispatch(registry, ctx, goal="第一项"))
        await first_started.wait()
        second_call = group.create_task(dispatch(registry, ctx, goal="第二项"))
        # 第一项占着唯一名额时，另一父轮即使发出调用也不能启动子代理。
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await second_started.wait()
        release.set()
    assert first_call.result()["results"][0]["summary"] == "第一项"
    assert second_call.result()["results"][0]["summary"] == "第二项"


@pytest.mark.parametrize("reload", [False, True])
async def test_delegate_uses_runtime_agent(home, reload):
    async with FakeModelServer() as server:
        if not reload:
            configure_model(home, server.base_url)
        runtime = build_runtime(home)
        try:
            if reload:
                assert runtime.agent is None
                configure_model(home, server.base_url)
                await runtime.reload()
            server.script(call(goal="运行时委派"), reply("运行成功"), reply("父轮完成"))
            assert (await run_parent(runtime.agent)).status == "ok"
            assert parent_result(runtime.store)["results"][0]["summary"] == "运行成功"
            assert first_user(server.requests[1]) == "运行时委派"
        finally:
            await runtime.aclose()
            runtime.store.close()
