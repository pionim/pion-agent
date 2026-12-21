import asyncio
from contextlib import asynccontextmanager

import pytest
from fakes.model_server import (
    FakeModelServer,
    _chunk_writer,
    _start_stream,
    drop_after,
    hang,
    http_error,
    reply,
    tool_calls,
)

from pion_agent.config import ModelInfo, ProviderConfig, ResolvedModel
from pion_agent.llm import (
    ChatModel,
    Completed,
    LLMError,
    ReasoningDelta,
    TextDelta,
    ToolCallStarted,
)

_MESSAGES = [{"role": "user", "content": "你好"}]
_KEY = "sk-secret-xyz"


@pytest.fixture
def delays():
    return []


@asynccontextmanager
async def _chat(*servers, delays):
    models = []
    for index, server in enumerate(servers):
        info = ModelInfo()
        name = f"模型{index}"
        provider = ProviderConfig(
            f"服务商{index}", server.base_url, "TEST_API_KEY", {name: info}
        )
        models.append(ResolvedModel(provider, name, info, _KEY))

    async def sleep(seconds):
        delays.append(seconds)

    chat = ChatModel(models, sleep=sleep)
    try:
        yield chat
    finally:
        await chat.aclose()


async def _collect(chat, messages=_MESSAGES):
    return [event async for event in chat.stream(messages)]


async def test_streams_text_then_completed(delays):
    async with FakeModelServer() as srv, _chat(srv, delays=delays) as chat:
        srv.script(reply("你好世界", chunks=["你好", "世界"]))
        first, second, completed = await _collect(chat)

        assert first == TextDelta("你好")
        assert second == TextDelta("世界")
        assert isinstance(completed, Completed)
        assert completed.message == {"role": "assistant", "content": "你好世界"}
        assert completed.usage == {
            "prompt_tokens": 3,
            "completion_tokens": 2,
            "total_tokens": 5,
        }
        assert srv.requests[0]["stream"] is True
        assert srv.requests[0]["stream_options"] == {"include_usage": True}


@pytest.mark.parametrize("status", [400, 422])
async def test_retries_without_rejected_stream_options(delays, status):
    async with FakeModelServer() as srv, _chat(srv, delays=delays) as chat:
        srv.script(
            http_error(status, {"error": {"message": "Unknown parameter: stream_options"}}),
            reply("可用"),
            reply("下一轮"),
        )
        text, completed = await _collect(chat)
        assert text == TextDelta("可用")
        assert completed.usage is None
        assert (await _collect(chat))[0] == TextDelta("下一轮")
        assert srv.requests[0]["stream_options"] == {"include_usage": True}
        assert all("stream_options" not in request for request in srv.requests[1:])
        assert delays == []


async def test_reasoning_is_captured_and_echoed_back(delays):
    async with FakeModelServer() as srv, _chat(srv, delays=delays) as chat:
        srv.script(reply("结论", reasoning="推理"), reply("下一轮"))
        reasoning, text, completed = await _collect(chat)
        assert reasoning == ReasoningDelta("推理")
        assert text == TextDelta("结论")
        expected = {"role": "assistant", "content": "结论", "reasoning_content": "推理"}
        assert completed.message == expected

        followup = {"role": "user", "content": "继续"}
        await _collect(chat, [*_MESSAGES, completed.message, followup])
        assert srv.requests[1]["messages"] == [*_MESSAGES, expected, followup]


@pytest.mark.parametrize("status", [500, 429])
async def test_retries_on_500_then_succeeds(delays, status):
    async with FakeModelServer() as srv, _chat(srv, delays=delays) as chat:
        srv.script(http_error(status), reply("好"))
        assert (await _collect(chat))[0] == TextDelta("好")
        assert len(srv.requests) == 2
        assert delays == [1]


async def test_gives_up_after_three_retries(delays):
    async with FakeModelServer() as srv, _chat(srv, delays=delays) as chat:
        srv.script(*(http_error(500) for _ in range(4)))
        with pytest.raises(LLMError) as error:
            await _collect(chat)
        assert error.value.retryable is True
        assert "HTTP 500" in error.value.user_message
        assert len(srv.requests) == 4
        assert delays == [1, 2, 4]


async def test_401_is_not_retried(delays):
    async with FakeModelServer() as srv, _chat(srv, delays=delays) as chat:
        srv.script(http_error(401))
        with pytest.raises(LLMError) as error:
            await _collect(chat)
        assert "拒绝了密钥" in error.value.user_message
        assert error.value.retryable is False
        assert len(srv.requests) == 1
        assert delays == []


@pytest.mark.parametrize(
    ("status", "attempts", "waits"), [(500, 4, [1, 2, 4]), (404, 1, [])]
)
async def test_falls_back_to_second_model(delays, status, attempts, waits):
    async with (
        FakeModelServer() as primary,
        FakeModelServer() as fallback,
        _chat(primary, fallback, delays=delays) as chat,
    ):
        primary.script(*(http_error(status) for _ in range(attempts)))
        fallback.script(reply("候补回复"))
        assert (await _collect(chat))[0] == TextDelta("候补回复")
        assert [body["model"] for body in primary.requests] == ["模型0"] * attempts
        assert [body["model"] for body in fallback.requests] == ["模型1"]
        assert delays == waits


async def test_no_retry_after_partial_output(delays):
    async with (
        FakeModelServer() as primary,
        FakeModelServer() as fallback,
        _chat(primary, fallback, delays=delays) as chat,
    ):
        primary.script(drop_after("你好"), reply("下一轮"))
        fallback.script(reply("候补回复"))
        stream = chat.stream(_MESSAGES)
        assert await anext(stream) == TextDelta("你好")
        with pytest.raises(LLMError) as error:
            await anext(stream)
        assert error.value.retryable is False
        assert "中途中断" in error.value.user_message
        assert len(primary.requests) == 1
        assert fallback.requests == []
        assert delays == []
        assert (await _collect(chat))[0] == TextDelta("下一轮")


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (400, "模型请求失败（服务商0，HTTP 400）"),
        (401, "模型服务拒绝了密钥（服务商0）"),
        (403, "模型服务拒绝了密钥（服务商0）"),
        (404, "模型不存在：模型0（服务商0）"),
        (429, "模型服务限流（服务商0）"),
        (500, "模型服务出错（服务商0，HTTP 500）"),
    ],
)
async def test_api_key_never_appears_in_error(delays, status, message):
    async with FakeModelServer() as srv, _chat(srv, delays=delays) as chat:
        srv.script(
            *(
                http_error(status, {"error": {"message": f"错误：{_KEY}"}})
                for _ in range(4)
            )
        )
        with pytest.raises(LLMError) as error:
            await _collect(chat)
        assert error.value.user_message == message
        assert _KEY not in str(error.value)
        assert _KEY not in repr(error.value)
        assert error.value.__context__ is None


async def test_hanging_request_can_be_cancelled(delays):
    async with FakeModelServer() as srv, _chat(srv, delays=delays) as chat:
        srv.script(hang(), reply("仍能回复"))
        task = asyncio.create_task(_collect(chat))
        try:
            async with asyncio.timeout(2):
                while not srv.requests:
                    await asyncio.sleep(0.001)
            assert not task.done()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert delays == []
        assert (await _collect(chat))[0] == TextDelta("仍能回复")


async def test_tools_are_sent_when_given_and_absent_otherwise(delays):
    tools = [
        {
            "type": "function",
            "function": {
                "name": "terminal",
                "description": "Run a command.",
                "parameters": {"type": "object"},
            },
        }
    ]
    async with FakeModelServer() as srv, _chat(srv, delays=delays) as chat:
        srv.script(*(reply("好") for _ in range(4)))
        for definitions in (tools, [], None):
            events = [
                event async for event in chat.stream(_MESSAGES, tools=definitions)
            ]
            assert events[-1].finish_reason == "stop"
        await _collect(chat)
        assert srv.requests[0]["tools"] == tools
        assert all("tools" not in request for request in srv.requests[1:])
        assert len(srv.requests) == 4


async def test_tool_call_fragments_are_assembled(delays):
    async with FakeModelServer() as srv, _chat(srv, delays=delays) as chat:
        srv.script(tool_calls(("terminal", '{"command":"ls -la"}')))
        started, completed = await _collect(chat)
        assert started == ToolCallStarted(0, "terminal")
        assert isinstance(completed, Completed)
        assert completed.finish_reason == "tool_calls"
        assert completed.message["content"] == ""
        assert completed.message["tool_calls"][0]["function"] == {
            "name": "terminal",
            "arguments": '{"command":"ls -la"}',
        }


async def test_two_tool_calls_keep_order_and_ids(delays):
    async def interleaved(request, payload):
        response = await _start_stream(request)
        write = _chunk_writer(response, payload)
        await write(
            {
                "tool_calls": [
                    {
                        "index": 1,
                        "id": "call_",
                        "type": "function",
                        "function": {"name": "re"},
                    },
                    {
                        "index": 0,
                        "id": "call_one",
                        "type": "function",
                        "function": {"name": "echo", "arguments": '{"a":'},
                    },
                ]
            }
        )
        await write(
            {
                "tool_calls": [
                    {
                        "index": 1,
                        "id": "two",
                        "function": {"name": "ad", "arguments": "{}"},
                    },
                    {"index": 0, "function": {"arguments": "1}"}},
                ]
            }
        )
        await write({}, finish_reason="tool_calls")
        await response.write(b"data: [DONE]\n\n")
        return response

    async with FakeModelServer() as srv, _chat(srv, delays=delays) as chat:
        srv.script(interleaved)
        *started, completed = await _collect(chat)
        assert started == [ToolCallStarted(1, "re"), ToolCallStarted(0, "echo")]
        assert completed.message["tool_calls"] == [
            {
                "id": "call_one",
                "type": "function",
                "function": {"name": "echo", "arguments": '{"a":1}'},
            },
            {
                "id": "call_two",
                "type": "function",
                "function": {"name": "read", "arguments": "{}"},
            },
        ]


async def test_text_and_tool_calls_together(delays):
    async with FakeModelServer() as srv, _chat(srv, delays=delays) as chat:
        srv.script(tool_calls(("echo", "{}", "call_echo"), text="先查一下"))
        text, started, completed = await _collect(chat)
        assert text == TextDelta("先查一下")
        assert started == ToolCallStarted(0, "echo")
        assert completed.message == {
            "role": "assistant",
            "content": "先查一下",
            "tool_calls": [
                {
                    "id": "call_echo",
                    "type": "function",
                    "function": {"name": "echo", "arguments": "{}"},
                }
            ],
        }


async def test_malformed_arguments_are_passed_through_verbatim(delays):
    async with FakeModelServer() as srv, _chat(srv, delays=delays) as chat:
        srv.script(tool_calls(("terminal", '{"command":')))
        events = await _collect(chat)
        assert (
            events[-1].message["tool_calls"][0]["function"]["arguments"]
            == '{"command":'
        )


async def test_no_retry_after_tool_call_started(delays):
    async def incomplete(request, payload):
        response = await _start_stream(request)
        write = _chunk_writer(response, payload)
        await write(
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_echo",
                        "type": "function",
                        "function": {"name": "echo"},
                    }
                ]
            }
        )
        return response

    async with (
        FakeModelServer() as primary,
        FakeModelServer() as fallback,
        _chat(primary, fallback, delays=delays) as chat,
    ):
        primary.script(incomplete, reply("不应重试"))
        fallback.script(reply("不应切换"))
        stream = chat.stream(_MESSAGES)
        assert await anext(stream) == ToolCallStarted(0, "echo")
        with pytest.raises(LLMError, match="中途中断") as error:
            await anext(stream)
        assert error.value.retryable is False
        assert len(primary.requests) == 1
        assert fallback.requests == []
        assert delays == []


@pytest.mark.parametrize(("status", "error"), [
    (400, {"code": "context_length_exceeded", "message": "invalid request"}),
    (400, {"message": "This model's maximum context length is 2000"}),
    (413, {"message": "TOO MANY TOKENS"}),
])
async def test_overflow_error_flagged(delays, status, error):
    async with (
        FakeModelServer() as primary,
        FakeModelServer() as fallback,
        _chat(primary, fallback, delays=delays) as chat,
    ):
        primary.script(http_error(status, {"error": error}))
        fallback.script(reply("不得切换"))
        with pytest.raises(LLMError) as caught:
            await _collect(chat)
        assert caught.value.context_overflow is True
        assert caught.value.retryable is False
        assert len(primary.requests) == 1
        assert fallback.requests == delays == []

@pytest.mark.parametrize(("timeout", "kind", "message"), [
    (True, "ReadTimeout", "超时"),
    (False, "RemoteProtocolError", "对端断开"),
])
async def test_reasoning_disconnect(delays, caplog, timeout, kind, message):
    async def interrupted(request, payload):
        response = await _start_stream(request)
        await _chunk_writer(response, payload)({"reasoning_content": "推理"})
        if timeout:
            await asyncio.sleep(1)
        else:
            request.transport.abort()
        return response

    async with FakeModelServer() as srv, _chat(srv, delays=delays) as chat:
        srv.script(interrupted)
        model, client = chat._clients[0]
        if timeout:
            chat._clients[0] = model, client.with_options(timeout=0.5)
        with pytest.raises(LLMError, match=message):
            await _collect(chat)
        assert kind in caplog.text
        assert "reasoning_seconds=" in caplog.text
        assert "reasoning_chars=2 text_chars=0" in caplog.text
        assert _KEY not in caplog.text
        assert srv.base_url not in caplog.text

@pytest.mark.parametrize("channel", ["feishu", "telegram", "plain", "tui"])
async def test_reasoning_status_during_idle_stream(delays, monkeypatch, channel, home):
    from io import StringIO
    from types import SimpleNamespace

    from pion_agent import agent
    from pion_agent.channels.feishu.channel import FeishuChannel
    from pion_agent.channels.local import _LocalStream
    from pion_agent.channels.telegram.channel import TelegramChannel
    from pion_agent.config import FeishuChannelConfig, TelegramChannelConfig
    from pion_agent.console.channel import _ConsoleStream
    from pion_agent.gateway import _StreamSink

    displayed = []
    updated = asyncio.Event()
    stdout = StringIO()

    async def display(text):
        displayed.append(text)
        if len(displayed) == 2:
            updated.set()
        return "1"

    async def card_send(chat_id, kind, card):
        return await card_edit("1", card)

    async def card_edit(message_id, card):
        return await display(card["elements"][0]["content"])

    async def telegram_send(chat_id, text):
        return {"message_id": await display(text)}

    async def telegram_edit(chat_id, message_id, text, *, html=False):
        if not html:
            await display(text)

    async def emit(event, **data):
        if event == "reasoning":
            await display(data["text"])
        elif event == "text":
            await display(data["delta"])

    if channel == "plain":
        stream = _LocalStream(stdout, None)
    elif channel == "tui":
        stream = _ConsoleStream(SimpleNamespace(emit=emit, redact=str))
    elif channel == "feishu":
        client = SimpleNamespace(send_message=card_send, update_card=card_edit)
        stream = await FeishuChannel(home, FeishuChannelConfig(), client, None).start_stream("1")
    else:
        client = SimpleNamespace(send_message=telegram_send, edit_message_text=telegram_edit)
        stream = await TelegramChannel(home, TelegramChannelConfig(), client).start_stream("1")
    sink = _StreamSink(stream, SimpleNamespace(name=channel), "1")
    monkeypatch.setattr(agent, "_REASONING_INTERVAL", 1.0, raising=False)

    async def respond(request, payload):
        response = await _start_stream(request)
        write = _chunk_writer(response, payload)
        await write({"reasoning_content": "内部推理"})
        if channel == "plain":
            async with asyncio.timeout(3):
                while stdout.getvalue().count("思考中") < 2:
                    await asyncio.sleep(0.01)
        else:
            await asyncio.wait_for(updated.wait(), 3)
        await write({"content": "正文"})
        await write({}, finish_reason="stop")
        await response.write(b"data: [DONE]\n\n")
        return response

    async with FakeModelServer() as srv, _chat(srv, delays=delays) as chat:
        srv.script(respond)
        completed = await agent.Agent._read_stream(
            None, chat, False, _MESSAGES, sink, asyncio.Event(), [], None, False,
        )
        await sink.on_finish(note=None)
    assert completed.message["content"] == "正文"
    lines = stdout.getvalue().splitlines() if channel == "plain" else displayed
    assert "思考中" in lines[0] and "秒" in lines[0]
    assert "思考中" in lines[1] and "秒" in lines[1]
    assert lines[0] != lines[1]
    assert lines[-1] == "正文"
    assert "内部推理" not in "".join(lines)
