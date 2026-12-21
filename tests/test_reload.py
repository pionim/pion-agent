import asyncio

import pytest
from fakes.channel import FakeStream
from fakes.model_server import FakeModelServer, reply, tool_calls

from pion_agent.agent import TurnContext
from pion_agent.cli.main import build_runtime
from pion_agent.config import update_config
from pion_agent.errors import UserFacingError
from pion_agent.identity import Role


@pytest.fixture
async def reload_runtime(home, monkeypatch):
    monkeypatch.setenv("PION_TEST_RELOAD_KEY", "test-key")
    async with FakeModelServer() as server:
        update_config(home, "providers.test", {
            "base_url": server.base_url, "api_key_env": "PION_TEST_RELOAD_KEY",
            "models": {"old": None, "new": None},
        })
        update_config(home, "models.chat", {"provider": "test", "model": "old"})
        runtime = build_runtime(home)
        try:
            yield runtime, server
        finally:
            await runtime.aclose()
            runtime.store.close()


class TurnOutput(FakeStream):
    on_text = FakeStream.append
    on_finish = FakeStream.finish


async def turn(runtime, text="问题"):
    ctx = TurnContext("local:dm:local", "local", "local", Role.OWNER, "主人")
    return await runtime.agent.run_turn(ctx, text, TurnOutput(), asyncio.Event())


async def test_reload_switches_model_for_next_turn(home, reload_runtime):
    runtime, server = reload_runtime
    server.script(reply("第一答"), reply("第二答"))
    assert (await turn(runtime)).text == "第一答"
    update_config(home, "models.chat.model", "new")
    await runtime.reload()
    assert (await turn(runtime)).text == "第二答"
    assert [request["model"] for request in server.requests] == ["old", "new"]


async def test_reload_does_not_interrupt_running_turn(home, reload_runtime, monkeypatch):
    runtime, server = reload_runtime
    entered, release = asyncio.Event(), asyncio.Event()
    closed = asyncio.Event()
    old_model = runtime.model
    close = old_model.aclose

    async def track_close():
        await close()
        closed.set()

    monkeypatch.setattr(old_model, "aclose", track_close)

    async def blocked(request, payload):
        entered.set()
        await release.wait()
        return await tool_calls(("todo_list", '{"action":"list"}'))(request, payload)

    server.script(blocked, reply("旧轮完成"))
    async with asyncio.TaskGroup() as group:
        running = group.create_task(turn(runtime))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            update_config(home, "models.chat.model", "new")
            update_config(home, "tools.owner", ["todo"])
            await asyncio.wait_for(runtime.reload(), 3)
            assert not closed.is_set()
        finally:
            release.set()
    assert running.result().status == "ok"
    assert running.result().text == "旧轮完成"
    assert [request["model"] for request in server.requests] == ["old", "old"]
    assert all(
        "terminal" in {tool["function"]["name"] for tool in request["tools"]}
        for request in server.requests
    )
    await asyncio.wait_for(closed.wait(), 3)


@pytest.mark.parametrize("failure", ["yaml", "provider", "secret", "url"])
async def test_reload_with_broken_config_keeps_old(home, reload_runtime, monkeypatch, failure):
    runtime, server = reload_runtime
    original = runtime.config, runtime.secrets, runtime.model
    if failure == "yaml":
        home.config_file.write_text("models: [", encoding="utf-8")
    elif failure == "provider":
        update_config(home, "models.chat.provider", "missing")
    elif failure == "url":
        update_config(home, "providers.test.base_url", "relative/path")
    else:
        monkeypatch.setenv("PION_TEST_RELOAD_KEY", "")
    with pytest.raises(UserFacingError):
        await runtime.reload()
    assert all(
        current is previous
        for current, previous in zip((runtime.config, runtime.secrets, runtime.model), original)
    )
    server.script(reply("仍然可用"))
    assert (await turn(runtime)).text == "仍然可用"
    assert [request["model"] for request in server.requests] == ["old"]


async def test_reload_applies_toolsets(home, reload_runtime):
    from pion_agent.admin import run_admin

    runtime, server = reload_runtime
    server.script(reply("第一答"), reply("第二答"))
    assert (await turn(runtime)).status == "ok"
    assert run_admin(home, ["toolsets", "disable", "terminal"])[0] == 0
    await runtime.reload()
    assert (await turn(runtime)).status == "ok"
    before, after = [
        {item["function"]["name"] for item in request["tools"]}
        for request in server.requests
    ]
    assert "terminal" in before
    assert "terminal" not in after
    assert "todo_list" in after


async def test_reload_applies_mcp_changes_without_interrupting_turn(home, reload_runtime):
    from test_mcp_cmd import ECHO, stdio, tool_names

    runtime, server = reload_runtime
    update_config(home, "mcp_servers", {"fake": stdio()})
    await runtime.reload()
    await runtime.start_services()
    await runtime.mcp.wait_ready(3)
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked(request, payload):
        entered.set()
        await release.wait()
        return await reply("旧轮完成")(request, payload)

    server.script(blocked, reply("新轮完成"))
    async with asyncio.TaskGroup() as group:
        running = group.create_task(turn(runtime))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            update_config(home, "mcp_servers", {"other": stdio()})
            await asyncio.wait_for(runtime.reload(), 3)
        finally:
            release.set()
    assert running.result().text == "旧轮完成"
    await runtime.mcp.wait_ready(3)
    assert (await turn(runtime)).text == "新轮完成"
    assert ECHO in tool_names(server.requests[0])
    assert ECHO not in tool_names(server.requests[1])
    assert "mcp__other__echo" in tool_names(server.requests[1])


async def test_reload_with_bad_mcp_config_keeps_old(home, reload_runtime):
    from test_mcp_cmd import ECHO, stdio, tool_names

    runtime, server = reload_runtime
    update_config(home, "mcp_servers", {"fake": stdio()})
    await runtime.reload()
    await runtime.start_services()
    await runtime.mcp.wait_ready(3)
    original = runtime.mcp, runtime.config, runtime.registry.get(ECHO)
    update_config(home, "mcp_servers", {"fake": {"command": "bad", "url": "file:///bad"}})
    with pytest.raises(UserFacingError, match="mcp_servers.fake"):
        await runtime.reload()
    assert (runtime.mcp, runtime.config, runtime.registry.get(ECHO)) == original
    assert runtime.mcp.status()[0].state == "connected"
    server.script(reply("仍在运行"))
    assert (await turn(runtime)).text == "仍在运行"
    assert ECHO in tool_names(server.requests[-1])
