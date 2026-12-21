import asyncio
from contextlib import AsyncExitStack
from dataclasses import replace

import pytest
from fakes.mcp_server import http_server
from fakes.model_server import FakeModelServer, reply, tool_calls
from test_agent import CTX, RecordingSink
from test_run import configure_model

from pion_agent.cli.main import build_runtime
from pion_agent.config import update_config
from pion_agent.mcp import manager as implementation

ECHO = "mcp__fake__echo"


@pytest.fixture
async def startup(home):
    async with AsyncExitStack() as stack:
        model = await stack.enter_async_context(FakeModelServer())
        configure_model(home, model.base_url)
        runtime = None

        async def start(*, mcp=True, handshake_delay=0.5):
            nonlocal runtime
            if mcp:
                url, _ = await stack.enter_async_context(http_server(handshake_delay=handshake_delay))
                update_config(home, "mcp_servers", {"fake": {"url": url}})
            runtime = build_runtime(home)
            await runtime.start_services()
            if mcp:
                assert runtime.mcp.status()[0].state == "connecting"
            return runtime.agent, model

        try:
            yield start
        finally:
            if runtime is not None:
                await runtime.aclose()
                runtime.store.close()


def offered_tools(request):
    return {tool["function"]["name"] for tool in request.get("tools", [])}


async def test_first_turn_can_call_tool_after_slow_handshake(startup):
    agent, model = await startup()
    model.script(tool_calls((ECHO, '{"text":"握手完成"}')), reply("完成"))
    result = await agent.run_turn(CTX, "请回显", RecordingSink(), asyncio.Event())
    assert result.text == "完成"
    assert ECHO in offered_tools(model.requests[0])
    assert [m["content"] for m in model.requests[1]["messages"]
            if m["role"] == "tool"] == ["握手完成"]


async def test_concurrent_first_turns_share_timeout(startup, monkeypatch, caplog):
    monkeypatch.setattr(implementation, "_FIRST_CONNECT_WAIT", 0.1)
    agent, model = await startup(handshake_delay=0.25)
    model.script(reply("完成"), reply("完成"))
    second_ctx = replace(CTX, conversation_key="second")
    async with asyncio.timeout(1):
        first = asyncio.create_task(agent.run_turn(CTX, "一", RecordingSink(), asyncio.Event()))
        await asyncio.sleep(0.03)
        assert not model.requests
        second = agent.run_turn(second_ctx, "二", RecordingSink(), asyncio.Event())
        results = await asyncio.gather(first, second)
    assert [(result.status, result.text) for result in results] == [("ok", "完成")] * 2
    assert len(model.requests) == 2
    assert all(ECHO not in offered_tools(request) for request in model.requests)
    assert sum("等待 MCP 首次连接超时" in record.message for record in caplog.records) == 1


@pytest.mark.parametrize("cancel_task", [False, True])
async def test_interrupt_during_first_handshake(startup, cancel_task):
    agent, model = await startup(handshake_delay=0.2)
    model.script(reply("完成"))
    cancel = asyncio.Event()
    sink = RecordingSink()
    task = asyncio.create_task(agent.run_turn(CTX, "请等待", sink, cancel))
    async with asyncio.timeout(1):
        await asyncio.sleep(0.05)
        if cancel_task:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            cancel.set()
            assert (await task).status == "cancelled"
    assert sink.notes == ["（已中断）"]
    assert model.requests == []


async def test_first_turn_without_mcp(startup, caplog):
    agent, model = await startup(mcp=False)
    model.script(reply("完成"))
    async with asyncio.timeout(1):
        result = await agent.run_turn(CTX, "你好", RecordingSink(), asyncio.Event())
    assert result.text == "完成"
    assert "等待 MCP 首次连接超时" not in caplog.text
