import asyncio
from dataclasses import replace

import pytest
from fakes.model_server import (
    FakeModelServer,
    _chunk_writer,
    _start_stream,
    drop_after,
    http_error,
    reply,
)

from pion_agent.agent import Agent, TurnContext, TurnResult
from pion_agent.config import Config, ModelInfo, ProviderConfig, ResolvedModel
from pion_agent.identity import Role
from pion_agent.llm import ChatModel
from pion_agent.prompt import DEFAULT_SOUL, build_system_prompt
from pion_agent.store import Store

CTX = TurnContext("pion:chat", "pion", "chat", Role.OWNER, "主人")


class RecordingSink:
    def __init__(self):
        self.deltas = []
        self.notes = []
        self.first_text = asyncio.Event()

    async def on_text(self, delta):
        self.deltas.append(delta)
        self.first_text.set()

    async def on_finish(self, *, note):
        self.notes.append(note)


@pytest.fixture
async def session(home):
    store = Store(home.state_db)
    config = Config({}, None, None)
    async with FakeModelServer() as server:
        info = ModelInfo()
        provider = ProviderConfig("假服务", server.base_url, "TEST_KEY", {"模型": info})
        model = ChatModel([ResolvedModel(provider, "模型", info, "test-key")])
        try:
            yield Agent(home, config, store, model), server, store, config, model
        finally:
            await model.aclose()
            store.close()


async def turn(agent, text="你好"):
    sink = RecordingSink()
    result = await agent.run_turn(CTX, text, sink, asyncio.Event())
    return result, sink


def history(store):
    return store.messages(store.current_session(CTX.conversation_key).id)


async def test_turn_streams_and_persists(session):
    agent, server, store, _, _ = session
    server.script(reply("你好世界", chunks=["你好", "世界"]))
    result, sink = await turn(agent)
    assert sink.deltas == ["你好", "世界"]
    assert result == TurnResult("ok", "你好世界")
    assert sink.notes == [None]
    assert history(store) == [
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "你好世界"},
    ]


async def test_second_turn_sends_history(session):
    agent, server, store, _, _ = session
    server.script(reply("第一轮"), reply("第二轮"))
    await turn(agent)
    await turn(agent, "继续")
    assert server.requests[1]["messages"] == [
        {"role": "system", "content": store.current_session(CTX.conversation_key).system_prompt},
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "第一轮"},
        {"role": "user", "content": "继续"},
    ]


async def test_system_prompt_is_frozen_per_session(home, session):
    agent, server, store, config, model = session
    home.soul_file.write_text("旧人设", encoding="utf-8")
    server.script(reply("一"), reply("二"), reply("三"))
    await turn(agent)
    previous = store.current_session(CTX.conversation_key)
    home.soul_file.write_text("新人设", encoding="utf-8")
    # 换一个 Agent 实例，验证冻结的提示来自会话存储。
    agent = Agent(home, config, store, model)
    await turn(agent)
    first = server.requests[0]["messages"][0]["content"]
    assert "旧人设" in first
    assert first == previous.system_prompt == server.requests[1]["messages"][0]["content"]
    agent.reset(CTX)
    current = store.current_session(CTX.conversation_key)
    assert current.id != previous.id
    await turn(agent)
    assert server.requests[2]["messages"] == [
        {"role": "system", "content": current.system_prompt},
        {"role": "user", "content": "你好"},
    ]
    assert "新人设" in current.system_prompt


def test_default_soul_when_file_missing(home):
    assert DEFAULT_SOUL == (
        "你是 pion-agent，一个运行在主人专用主机上的个人助理。"
        "回答简洁、直接，用对方使用的语言。"
    )
    expected = build_system_prompt(home, channel="pion", role=Role.OWNER)
    assert expected.startswith(DEFAULT_SOUL)
    home.soul_file.write_text(" \n", encoding="utf-8")
    assert build_system_prompt(home, channel="pion", role=Role.OWNER) == expected


def test_prompt_says_restricted_for_restricted_user(home):
    home.soul_file.write_text("人设", encoding="utf-8")
    restricted = build_system_prompt(home, channel="pion", role=Role.RESTRICTED)
    owner = build_system_prompt(home, channel="local", role=Role.OWNER)
    assert "受限用户" in restricted
    assert "主人" in owner
    assert "Pion IM" in restricted
    assert "local" in owner
    assert restricted.startswith("人设")
    assert owner.startswith("人设")


async def test_empty_reply_gives_placeholder(session):
    agent, server, store, _, _ = session
    server.script(reply(""))
    result, sink = await turn(agent)
    assert result.status == "ok"
    assert sink.deltas == ["（模型没有返回内容）"]
    assert sink.notes == [None]
    assert history(store)[-1] == {"role": "assistant", "content": ""}


async def test_error_before_output_reports_reason(session):
    agent, server, store, _, _ = session
    server.script(http_error(401))
    result, sink = await turn(agent)
    assert result == TurnResult("error", "")
    assert sink.deltas == []
    assert sink.notes == ["出错了：模型服务拒绝了密钥（假服务）"]
    assert "上一轮请求未完成" in history(store)[-1]["content"]


async def test_error_after_partial_output_keeps_partial(session):
    agent, server, store, _, _ = session
    async def answer(request, payload):
        boundary, latest = payload["messages"][-2:]
        assert boundary["content"].startswith("前半句\n\n【上一轮请求未完成")
        assert "仅在用户明确要求继续时恢复" in boundary["content"]
        assert latest == {"role": "user", "content": "新问题"}
        return await reply("新问题的答案")(request, payload)

    server.script(drop_after("前半句"), answer)
    result, sink = await turn(agent)
    assert result == TurnResult("error", "前半句")
    assert sink.deltas == ["前半句"]
    assert sink.notes == ["出错了：模型回复中途中断：对端断开（假服务）"]
    partial = history(store)[-1]
    assert partial["content"].startswith("前半句\n\n【上一轮请求未完成")
    result, _ = await turn(agent, "新问题")
    assert result == TurnResult("ok", "新问题的答案")
    assert server.requests[1]["messages"][-2:] == [
        partial, {"role": "user", "content": "新问题"},
    ]


@pytest.mark.parametrize("legacy", [False, True])
async def test_followup_after_unanswered_request(session, legacy):
    agent, server, store, _, _ = session
    if legacy:
        agent.reset(CTX)
        current = store.current_session(CTX.conversation_key)
        store.append(current.id, {"role": "user", "content": "写一篇长文"})
    else:
        server.script(http_error(401))
        failed, _ = await turn(agent, "写一篇长文")
        assert failed.status == "error"

    async def answer(request, payload):
        previous, boundary, latest = payload["messages"][-3:]
        assert previous == {"role": "user", "content": "写一篇长文"}
        assert boundary["role"] == "assistant"
        assert "仅在用户明确要求继续时恢复" in boundary["content"]
        assert latest == {"role": "user", "content": "你好"}
        return await reply("你好！")(request, payload)

    server.script(answer)
    result, _ = await turn(agent, "你好")
    assert result == TurnResult("ok", "你好！")


async def test_cancel_stops_and_marks(session):
    agent, server, store, _, _ = session
    release = asyncio.Event()
    closed = asyncio.Event()

    async def slow_reply(request, payload):
        response = await _start_stream(request)
        write = _chunk_writer(response, payload)
        try:
            for chunk in ["第一片", "第二片", "第三片"]:
                await write({"content": chunk})
                await release.wait()
            await write({}, finish_reason="stop")
            return response
        finally:
            closed.set()

    server.script(slow_reply)
    sink = RecordingSink()
    cancel = asyncio.Event()
    async with asyncio.timeout(3):
        task = asyncio.create_task(agent.run_turn(CTX, "你好", sink, cancel))
        try:
            await sink.first_text.wait()
            cancel.set()
            assert await task == TurnResult("cancelled", "第一片")
            await closed.wait()
        finally:
            release.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert sink.deltas == ["第一片"]
    assert sink.notes == ["（已中断）"]
    assert history(store)[-1]["content"].startswith("第一片\n\n【上一轮请求已中断")


async def test_reasoning_hidden_by_default_shown_when_enabled(home, session):
    agent, server, store, config, model = session
    server.script(reply("结论", reasoning="推理"), reply("继续", reasoning="新推理"))
    result, sink = await turn(agent)
    assert result == TurnResult("ok", "结论")
    assert sink.deltas == ["结论"]
    expected = {"role": "assistant", "content": "结论", "reasoning_content": "推理"}
    assert history(store)[-1] == expected

    agent = Agent(home, replace(config, show_reasoning=True), store, model)
    result, sink = await turn(agent)
    assert result == TurnResult("ok", "继续")
    assert sink.deltas == ["新推理", "继续"]
    assert server.requests[1]["messages"][-2] == expected
    assert history(store)[-1]["reasoning_content"] == "新推理"


async def test_memory_change_mid_session_does_not_change_prompt(home, session):
    from pion_agent.memory import MemoryStore
    from pion_agent.tools.memory import TOOLS
    from pion_agent.tools.registry import ToolRegistry

    _, server, store, config, model = session
    memory = MemoryStore(home, memory_char_limit=25, user_char_limit=25)
    memory.add("memory", "旧条目")
    registry = ToolRegistry()
    for tool in TOOLS:
        registry.register(tool)
    agent = Agent(home, config, store, model, registry=registry, services={"memory": memory})
    server.script(reply("一"), reply("二"), reply("三"))

    result, _ = await turn(agent)
    assert result.status == "ok"
    first = server.requests[0]["messages"][0]["content"]
    assert "3/25 chars\n- 旧条目" in first

    memory.add("memory", "新条目")
    result, _ = await turn(agent)
    assert result.status == "ok"
    assert server.requests[1]["messages"][0]["content"] == first

    agent.reset(CTX)
    result, _ = await turn(agent)
    assert result.status == "ok"
    assert "- 旧条目\n- 新条目" in server.requests[2]["messages"][0]["content"]
