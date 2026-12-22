import asyncio
import json
from dataclasses import replace

import pytest
import test_agent
from fakes.model_server import drop_after, reply, tool_calls
from test_agent import CTX, RecordingSink, history

from pion_agent.agent import Agent, TurnResult
from pion_agent.hooks import HookBus
from pion_agent.identity import Role
from pion_agent.tools.registry import Tool, ToolRegistry

session = test_agent.session
RESTRICTED = replace(CTX, role=Role.RESTRICTED)


class ToolSink(RecordingSink):
    def __init__(self):
        super().__init__()
        self.events = []

    async def on_tool_start(self, call_id, name, arguments):
        self.events.append(("start", call_id, name, arguments))

    async def on_tool_end(self, call_id, name, ok, seconds):
        assert seconds >= 0
        self.events.append(("end", call_id, name, ok))


async def echo(args, ctx):
    return args


@pytest.fixture
def setup(home, session):
    _, server, store, config, model = session
    registry = ToolRegistry()

    def register(name, handler=echo, *, toolset="web", read_only=True):
        registry.register(Tool(name, toolset, "Test tool", {
            "type": "object", "properties": {"text": {"type": "string"}},
        }, handler, read_only))

    def agent(**options):
        return Agent(home, replace(config, **options), store, model, registry=registry)

    return server, store, register, agent


async def run(agent, ctx=CTX, *, cancel=None, text="你好"):
    sink = ToolSink()
    async with asyncio.timeout(3):
        result = await agent.run_turn(ctx, text, sink, cancel or asyncio.Event())
    return result, sink


def assert_pair(messages, *ids):
    assistant, *results = messages
    assert assistant["role"] == "assistant"
    assert [call["id"] for call in assistant["tool_calls"]] == list(ids)
    assert [(item["role"], item["tool_call_id"]) for item in results] == [
        ("tool", call_id) for call_id in ids
    ]


async def test_tool_call_round_trip(setup):
    server, store, register, agent = setup
    register("echo")
    server.script(tool_calls(("echo", '{"text":"你好"}'), text="先查"), reply("完成"))
    result, sink = await run(agent())
    assert result.status == "ok"
    assert "".join(sink.deltas) == "先查\n\n完成"
    messages = history(store)
    assert [item["role"] for item in messages] == ["user", "assistant", "tool", "assistant"]
    assert_pair(messages[1:3], "call_0")
    assert json.loads(messages[2]["content"]) == {"text": "你好"}
    assert server.requests[1]["messages"][-2:] == messages[1:3]


async def test_restricted_skill_scan_logs_unreadable_root(setup, home, monkeypatch, caplog):
    from pathlib import Path

    server, _, register, agent = setup
    register("skills_list", toolset="skills")
    iterdir = Path.iterdir
    attempts = []

    def unreadable_skills(path):
        if path == home.skills_dir:
            attempts.append(path)
            raise PermissionError("unreadable skill directory")
        return iterdir(path)

    monkeypatch.setattr(Path, "iterdir", unreadable_skills)
    server.script(reply("完成"))
    key = f"{CTX.channel}:{CTX.chat_id}"
    assert (await run(agent(dm_skills={key: ("a",)})))[0].status == "ok"
    assert "无法扫描会话的技能目录" in caplog.text
    assert attempts == [home.skills_dir]
    prompt = server.requests[0]["messages"][0]["content"]
    assert "Could not list skill directory" not in prompt
    assert str(home.skills_dir) not in prompt


async def test_changed_grant_starts_a_new_session(setup, home):
    from test_skills import make_skill

    server, store, register, build_agent = setup
    register("skills_list", toolset="skills")
    make_skill(home.skills_dir, "a")
    make_skill(home.skills_dir, "b")
    agent = build_agent(owner_toolsets=("skills",))
    key = f"{CTX.channel}:{CTX.chat_id}"
    started = []

    async def record_start(event):
        started.append(event.session_id)

    hooks = HookBus()
    hooks.register("session_start", record_start, source="test")
    agent._services["hooks"] = hooks
    server.script(*(reply("完成") for _ in range(8)))

    async def send(text, names=None):
        if names is not None:
            agent._config = replace(agent._config, dm_skills={key: names})
        assert (await run(agent, text=text))[0].status == "ok"
        return store.current_session(CTX.conversation_key)

    first = await send("一")
    assert store.get_session_data(first.id, "skill_grant") is None
    assert (await send("二")).id == first.id
    second = await send("三", ("b", "a"))
    assert second.id != first.id
    assert store.get_session_data(second.id, "skill_grant") == ["a", "b"]
    third = await send("四", ("a",))
    assert third.id != second.id
    assert "- a:" in third.system_prompt
    assert "- b:" not in third.system_prompt
    assert [m["content"] for m in server.requests[-1]["messages"] if m["role"] == "user"] == ["四"]
    assert (await send("五", ("a",))).id == third.id
    empty = await send("六", ())
    assert empty.id != third.id
    assert store.get_session_data(empty.id, "skill_grant") == []
    assert (await send("七", ())).id == empty.id
    reopened = await send("八", ("*",))
    assert reopened.id != empty.id
    assert store.get_session_data(reopened.id, "skill_grant") is None
    assert "- b:" in reopened.system_prompt
    assert started == [first.id, second.id, third.id, empty.id, reopened.id]


async def test_request_carries_tool_schemas_for_role(setup):
    server, _, register, agent = setup
    register("echo")
    register("terminal", toolset="terminal")
    server.script(reply("甲"), reply("乙"))
    assert (await run(agent()))[0].status == "ok"
    assert (await run(agent(), RESTRICTED))[0].status == "ok"
    assert [
        [item["function"]["name"] for item in request["tools"]]
        for request in server.requests
    ] == [["echo", "terminal"], ["echo"]]


async def assert_error_result(setup, name, arguments, error, ctx=CTX):
    server, store, _, agent = setup
    server.script(tool_calls((name, arguments)), reply("继续"))
    result, sink = await run(agent(), ctx)
    assert result.status == "ok"
    assert sink.notes == [None]
    pair = history(store)[1:3]
    assert_pair(pair, "call_0")
    assert error in json.loads(pair[1]["content"])["error"]
    assert server.requests[1]["messages"][-2:] == pair


async def test_restricted_user_cannot_run_owner_tool_even_if_model_asks(setup):
    calls = []

    async def terminal(args, ctx):
        calls.append(args)
        return {}

    setup[2]("terminal", terminal, toolset="terminal")
    await assert_error_result(setup, "terminal", "{}", "not available", RESTRICTED)
    assert calls == []


async def test_malformed_arguments_do_not_break_the_turn(setup):
    setup[2]("echo")
    await assert_error_result(setup, "echo", "{", "Arguments must be a JSON object")


async def test_unknown_tool_does_not_break_the_turn(setup):
    await assert_error_result(setup, "missing", "{}", "Unknown tool")


async def test_read_only_tools_run_in_parallel(setup):
    server, store, register, agent = setup
    a_started, b_started = asyncio.Event(), asyncio.Event()

    async def a(args, ctx):
        a_started.set()
        await b_started.wait()
        return {"tool": "a"}

    async def b(args, ctx):
        b_started.set()
        await a_started.wait()
        return {"tool": "b"}

    register("a", a)
    register("b", b)
    server.script(tool_calls(("a", "{}"), ("b", "{}")), reply("完成"))
    assert (await run(agent()))[0].status == "ok"
    pair = history(store)[1:4]
    assert_pair(pair, "call_0", "call_1")
    assert [json.loads(item["content"]) for item in pair[1:]] == [
        {"tool": "a"}, {"tool": "b"},
    ]


async def test_mixed_batch_runs_sequentially_in_order(setup):
    server, store, register, agent = setup
    events = []

    async def handler(args, ctx):
        events.append(("start", args["text"]))
        await asyncio.sleep(0)
        events.append(("end", args["text"]))
        return args

    register("read", handler)
    register("write", handler, read_only=False)
    server.script(
        tool_calls(("read", '{"text":"a"}'), ("write", '{"text":"b"}')), reply("完成"),
    )
    assert (await run(agent()))[0].status == "ok"
    assert events == [("start", "a"), ("end", "a"), ("start", "b"), ("end", "b")]
    assert_pair(history(store)[1:4], "call_0", "call_1")


async def test_iteration_limit_stops_with_note(setup):
    server, store, register, agent = setup
    register("echo")
    server.script(*(tool_calls(("echo", "{}", str(i))) for i in range(3)))
    result, sink = await run(agent(max_iterations=3))
    assert result.status == "error"
    assert sink.notes == ["已达到单轮迭代上限（3 次），先停在这里。"]
    assert len(server.requests) == 3
    messages = history(store)
    assert len(messages) == 8
    assert "上一轮请求未完成" in messages[-1]["content"]
    for i in range(3):
        assert_pair(messages[1 + 2*i:3 + 2*i], str(i))


async def test_cancel_during_tool_fills_missing_results(setup):
    server, store, register, agent = setup
    cancel = asyncio.Event()
    started = asyncio.Event()

    async def wait(args, ctx):
        assert ctx.cancel is cancel
        started.set()
        await ctx.cancel.wait()
        return {"stopped": True}

    register("wait", wait)
    server.script(tool_calls(("wait", "{}")), reply("恢复"))
    instance = agent()
    async with asyncio.timeout(3):
        async with asyncio.TaskGroup() as tasks:
            task = tasks.create_task(run(instance, cancel=cancel))
            await started.wait()
            assert history(store) == [{"role": "user", "content": "你好"}]
            cancel.set()
    result, sink = task.result()
    assert result.status == "cancelled"
    assert sink.notes == ["（已中断）"]
    assert len(server.requests) == 1
    messages = history(store)
    pair = messages[1:3]
    assert_pair(pair, "call_0")
    assert json.loads(pair[1]["content"]) == {"error": "interrupted"}
    assert (await run(instance))[0].status == "ok"
    assert "上一轮请求已中断" in messages[-1]["content"]
    assert server.requests[1]["messages"][-4:-1] == messages[1:]


async def test_model_error_after_tool_calls_keeps_history_valid(setup):
    server, store, register, agent = setup
    register("echo")
    server.script(tool_calls(("echo", "{}")), drop_after("半句"), reply("恢复"))
    instance = agent()
    result, _ = await run(instance)
    assert result.status == "error"
    messages = history(store)
    assert_pair(messages[1:3], "call_0")
    assert json.loads(messages[2]["content"]) == {}
    assert messages[3]["content"].startswith("半句\n\n【上一轮请求未完成")
    assert (await run(instance))[0].status == "ok"
    assert server.requests[2]["messages"][2:-1] == messages[1:]


async def test_role_change_starts_new_session(setup):
    server, store, _, agent = setup
    server.script(reply("受限回复"), reply("主人回复"))
    instance = agent()
    assert (await run(instance, RESTRICTED, text="受限历史"))[0].status == "ok"
    previous = store.current_session(CTX.conversation_key)
    assert previous.role == "restricted"
    assert (await run(instance, text="主人消息"))[0].status == "ok"
    current = store.current_session(CTX.conversation_key)
    assert current.id != previous.id
    assert current.role == "owner"
    messages = server.requests[1]["messages"]
    assert "主人" in messages[0]["content"]
    assert messages[1:] == [{"role": "user", "content": "主人消息"}]


async def test_sink_receives_tool_events(setup):
    server, _, register, agent = setup
    register("echo", read_only=False)
    server.script(tool_calls(("echo", "{}"), ("missing", "{}")), reply("完成"))
    result, sink = await run(agent())
    assert result.status == "ok"
    assert sink.events == [
        ("start", "call_0", "echo", "{}"),
        ("end", "call_0", "echo", True),
        ("start", "call_1", "missing", "{}"),
        ("end", "call_1", "missing", False),
    ]


async def test_without_registry_behaves_like_plain_chat(session):
    agent, server, store, _, _ = session
    server.script(reply("完成"))
    result, sink = await run(agent)
    assert result == TurnResult("ok", "完成")
    assert sink.deltas == ["完成"]
    assert sink.notes == [None]
    assert sink.events == []
    assert "tools" not in server.requests[0]
    assert [item["role"] for item in history(store)] == ["user", "assistant"]


async def test_on_tool_result_is_optional(setup):
    server, store, register, agent = setup
    register("echo")
    call = tool_calls(("echo", '{"text":"输出"}'))
    server.script(call, reply("完成"), call, reply("仍可用"))
    instance = agent()
    assert (await run(instance))[0].status == "ok"
    sink = ToolSink()
    results = []

    async def on_result(call_id, output):
        results.append((call_id, output))

    sink.on_tool_result = on_result
    async with asyncio.timeout(3):
        assert (await instance.run_turn(CTX, "再试", sink, asyncio.Event())).status == "ok"
    tool = [item for item in history(store) if item["role"] == "tool"][-1]
    assert results == [(tool["tool_call_id"], tool["content"])]
    assert json.loads(results[0][1]) == {"text": "输出"}
