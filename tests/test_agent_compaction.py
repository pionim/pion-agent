from dataclasses import replace

import pytest
from fakes.model_server import (
    FakeModelServer,
    _chunk_writer,
    _start_stream,
    http_error,
    reply,
    tool_calls,
)
from test_agent import CTX, history, turn
from test_compaction import summary_service

from pion_agent.agent import Agent
from pion_agent.config import (
    Config,
    ModelInfo,
    ModelRef,
    ProviderConfig,
    ResolvedModel,
)
from pion_agent.llm import ChatModel
from pion_agent.store import SearchScope, Store
from pion_agent.tools.registry import Tool, ToolRegistry

PREFIX = "[此前对话的摘要，由系统生成]\n"
RESET_HINT = "出错了：对话内容超出了模型的上下文窗口，压缩后仍放不下。可以发送 /reset 开始新会话。"


def overflow():
    return http_error(400, {"error": {"code": "context_length_exceeded", "message": "too long"}})


def answer(text, usage=None):
    async def step(request, payload):
        response = await _start_stream(request)
        write = _chunk_writer(response, payload)
        await write({"role": "assistant", "content": text})
        await write({}, finish_reason="stop")
        if usage is not None:
            await write(usage={
                "prompt_tokens": usage, "completion_tokens": 5, "total_tokens": usage + 5,
            })
        await response.write(b"data: [DONE]\n\n")
        return response

    return step


@pytest.fixture
async def setup(home):
    async with FakeModelServer() as server, summary_service() as (summaries, summarizer):
        info = ModelInfo(context_window=2000)
        provider = ProviderConfig("对话", server.base_url, "KEY", {"模型": info})
        config = Config({"对话": provider}, ModelRef("对话", "模型"), None)
        model = ChatModel([ResolvedModel(provider, "模型", info, "test-key")])
        store = Store(home.state_db)

        def agent(*, database=store, registry=None, **options):
            return Agent(
                home, replace(config, **options), database, model,
                registry=registry, summarizer=summarizer,
            )

        try:
            yield server, summaries, store, agent
        finally:
            store.close()
            await model.aclose()


def checkpoint(store):
    session = store.current_session(CTX.conversation_key)
    return store.latest_checkpoint(session.id)


async def test_long_conversation_compacts_and_continues(setup):
    server, summaries, store, make_agent = setup
    server.script(*(answer("回复" + str(i)) for i in range(6)))
    summaries.script(reply("此前的工作"))
    agent = make_agent()
    questions = ["原文检索标记" + str(i) + "问" * 720 for i in range(6)]
    for text in questions:
        assert (await turn(agent, text))[0].status == "ok"
    saved = checkpoint(store)
    assert saved.version == 1
    before, after = [req["messages"] for req in server.requests[3:5]]
    assert after[1] == {"role": "user", "content": PREFIX + "此前的工作"}
    assert len(after) < len(before)
    assert [msg["content"] for msg in history(store)] == [
        value for i, question in enumerate(questions) for value in (question, "回复" + str(i))
    ]
    hits = store.search_messages("原文检索标记0", SearchScope(role="owner"))
    assert [hit.session_id for hit in hits] == [saved.session_id]
    assert store.search_messages("此前的工作", SearchScope(role="owner")) == []


async def test_compaction_mid_tool_loop_keeps_pairs(setup):
    server, summaries, store, make_agent = setup
    registry = ToolRegistry()

    async def large_result(args, ctx):
        return {"text": "甲" * 5200}

    registry.register(Tool("large", "web", "Read data", {"type": "object"}, large_result, True))
    server.script(
        tool_calls(("large", "{}", "a"), ("large", "{}", "b")),
        tool_calls(("large", "{}", "c")),
        reply("完成"),
    )
    summaries.script(reply("摘要一"), reply("摘要二"))
    result, _ = await turn(make_agent(registry=registry))
    assert result.status == "ok"
    assert checkpoint(store).version == 2
    for request, expected_ids in zip(server.requests, [[], ["a", "b"], ["c"]], strict=True):
        pending = set()
        actual_ids = []
        for msg in request["messages"]:
            if msg.get("tool_calls"):
                assert not pending
                pending = {call["id"] for call in msg["tool_calls"]}
            elif msg["role"] == "tool":
                pending.remove(msg["tool_call_id"])
                actual_ids.append(msg["tool_call_id"])
            else:
                assert not pending
        assert not pending
        assert actual_ids == expected_ids


async def test_second_compaction_bumps_version_and_feeds_previous_summary(setup):
    server, summaries, store, make_agent = setup
    agent = make_agent()
    summaries.script(reply("第一版独有事实"), reply("第二版摘要"))
    server.script(reply("答一"), reply("答二"))
    await turn(agent, "问题一")
    assert await agent.compact(CTX) == "已压缩：较早的 1 条消息归入摘要。"
    first = checkpoint(store)
    await turn(agent, "问题二" + "长" * 1000)
    assert await agent.compact(CTX) == "已压缩：较早的 2 条消息归入摘要。"
    second = checkpoint(store)
    assert (first.version, second.version) == (1, 2)
    assert second.upto_message_id > first.upto_message_id
    assert second.summary == "第二版摘要"
    request = summaries.requests[-1]["messages"][-1]["content"]
    assert "第一版独有事实" in request and "问题二" in request


async def test_summary_failure_uses_placeholder_and_turn_completes(setup):
    from pion_agent.compaction import SUMMARY_FAILED

    server, summaries, store, make_agent = setup
    server.script(reply("旧回复"), overflow(), reply("继续完成"))
    summaries.script(http_error(400))
    agent = make_agent()
    await turn(agent, "旧问题")
    result, sink = await turn(agent, "新问题")
    assert result.status == "ok" and sink.notes == [None]
    assert checkpoint(store).summary == SUMMARY_FAILED
    assert server.requests[-1]["messages"][1]["content"] == PREFIX + SUMMARY_FAILED


@pytest.mark.parametrize("retry_overflows", [False, True])
async def test_overflow_triggers_compaction_and_retry(setup, retry_overflows):
    server, summaries, store, make_agent = setup
    server.script(reply("旧回复"), overflow(), overflow() if retry_overflows else reply("重试成功"))
    summaries.script(reply("摘要"))
    agent = make_agent()
    await turn(agent, "旧问题")
    result, sink = await turn(agent, "新问题")
    assert result.status == ("error" if retry_overflows else "ok")
    assert sink.notes == [RESET_HINT if retry_overflows else None]
    assert len(server.requests) == 3 and len(summaries.requests) == 1
    assert checkpoint(store).version == 1
    initial, retried = [item["messages"] for item in server.requests[1:]]
    assert initial[1]["content"] == "旧问题"
    assert retried[1]["content"] == PREFIX + "摘要"
    assert retried[-1] == initial[-1]


async def test_overflow_with_nothing_to_compact_reports_reset_hint(setup):
    server, summaries, store, make_agent = setup
    server.script(overflow())
    result, sink = await turn(make_agent(), "长" * 5200)
    assert result.status == "error" and sink.notes == [RESET_HINT]
    assert checkpoint(store) is None
    assert len(server.requests) == 1 and summaries.requests == []


async def test_compression_disabled_never_compacts(setup):
    server, summaries, store, make_agent = setup
    server.script(answer("答"), answer("继续"), overflow())
    agent = make_agent(compression_enabled=False)
    await turn(agent, "旧" * 4000)
    assert (await turn(agent, "新" * 4000))[0].status == "ok"
    result, sink = await turn(agent, "继续")
    assert result.status == "error" and sink.notes == [RESET_HINT]
    assert checkpoint(store) is None
    assert len(server.requests) == 3 and summaries.requests == []
    assert server.requests[-1]["messages"][1]["content"] == "旧" * 4000


async def test_resume_after_restart_uses_checkpoint(setup, home):
    server, summaries, store, make_agent = setup
    server.script(reply("第一轮"), reply("第二轮"))
    summaries.script(reply("可持久化摘要"))
    agent = make_agent()
    await turn(agent, "原始问题")
    await agent.compact(CTX)
    restarted_store = Store(home.state_db)
    try:
        result, _ = await turn(make_agent(database=restarted_store), "重启后继续")
        assert result.status == "ok"
        assert server.requests[-1]["messages"][1]["content"] == PREFIX + "可持久化摘要"
        assert server.requests[-1]["messages"][-1]["content"] == "重启后继续"
        assert history(restarted_store) == history(store)
        assert history(restarted_store)[0]["content"] == "原始问题"
    finally:
        restarted_store.close()


async def test_provider_usage_can_trigger_compaction_with_short_messages(setup):
    server, summaries, store, make_agent = setup
    server.script(answer("答", usage=1495), reply("继续"))
    summaries.script(reply("按使用量压缩"))
    agent = make_agent()
    await turn(agent, "短问题")
    assert (await turn(agent, "短追问"))[0].status == "ok"
    assert checkpoint(store).summary == "按使用量压缩"
    assert server.requests[-1]["messages"][1]["content"] == PREFIX + "按使用量压缩"


async def test_runtime_uses_auxiliary_model_and_closes_both_clients(home, monkeypatch):
    from pion_agent.cli.main import build_runtime

    closed = []
    original_close = ChatModel.aclose

    async def close(model):
        await original_close(model)
        closed.append(model)

    monkeypatch.setattr(ChatModel, "aclose", close)
    monkeypatch.setenv("CHAT_KEY", "test-chat")
    monkeypatch.setenv("SUMMARY_KEY", "test-summary")
    async with FakeModelServer() as chat, FakeModelServer() as auxiliary:
        home.config_file.write_text(
            f"""providers:
  chat:
    base_url: {chat.base_url}
    api_key_env: CHAT_KEY
  summary:
    base_url: {auxiliary.base_url}
    api_key_env: SUMMARY_KEY
models:
  chat: {{provider: chat, model: chat-model}}
  auxiliary: {{provider: summary, model: summary-model}}
""",
            encoding="utf-8",
        )
        chat.script(reply("答"))
        auxiliary.script(reply("辅助摘要"))
        runtime = build_runtime(home)
        try:
            await turn(runtime.agent)
            assert await runtime.agent.compact(CTX) == "已压缩：较早的 1 条消息归入摘要。"
            assert checkpoint(runtime.store).summary == "辅助摘要"
            assert [req["model"] for req in chat.requests] == ["chat-model"]
            assert [req["model"] for req in auxiliary.requests] == ["summary-model"]
        finally:
            await runtime.aclose()
            runtime.store.close()
        assert len(closed) == 2 and runtime.model in closed
