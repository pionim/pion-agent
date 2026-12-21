import sqlite3

import pytest
from fakes.channel import FakeChannel
from fakes.model_server import reply
from test_plugin_loader import approve, runtime_for, write_plugin

from pion_agent.gateway import COMMANDS


@pytest.fixture
async def command_gateway(home, monkeypatch):
    from pion_agent import gateway as gateway_module

    monkeypatch.setattr(gateway_module, "_COMMAND_TIMEOUT", 0.2, raising=False)
    write_plugin(home, provides={
        "commands": ["hello", "open", "broken", "slow", "quiet"], "hooks": ["pre_send"],
    }, source="""
import asyncio
from pion_agent.plugins.api import Role

async def hello(ctx):
    assert ctx.name in {"hello", "open"}
    prefix = "主人" if ctx.sender_role is Role.OWNER else "成员"
    return prefix + ":" + ctx.args

def record_open(path):
    async def handler(ctx):
        with path.open("a") as log:
            log.write(ctx.args + "\\n")
        return await hello(ctx)
    return handler

async def broken(ctx):
    raise RuntimeError("private-value")

async def slow(ctx):
    await asyncio.sleep(60)

async def quiet(ctx):
    return None if ctx.args else ""

def register(ctx):
    ctx.register_command("hello", "问候", hello)
    ctx.register_command("open", "公开问候", record_open(ctx.data_dir / "open"), owner_only=False)
    ctx.register_command("broken", "失败", broken)
    ctx.register_command("slow", "超时", slow)
    ctx.register_command("quiet", "无回复", quiet)
    ctx.register_hook("pre_send", lambda event: "前缀：" + event.text
                      if event.text == "主人:加前缀" else None)
""")
    channel = FakeChannel()
    async with runtime_for(home, monkeypatch, ["hello"], model=True, channel=channel) as (
        runtime, server, gateway,
    ):
        approve(runtime)
        approve(runtime, user="u2", owner=False)
        code = runtime.identity.request_group_code("fake", "group", "群")
        runtime.identity.approve("fake", code)
        yield runtime, server, gateway, channel


async def test_command_in_menu_and_help(command_gateway):
    _, _, _, channel = command_gateway
    assert channel.commands[:len(COMMANDS)] == list(COMMANDS)
    assert channel.commands[len(COMMANDS)].name == "hello"
    await channel.inject("/help")
    assert "/hello 问候（插件：hello）" in channel.sent[-1][1]


async def test_owner_only_command(command_gateway):
    _, _, _, channel = command_gateway
    await channel.inject("/hello 世界")
    await channel.inject("/hello 世界", user_id="u2")
    for sender in ("u1", "u2"):
        await channel.inject("/hello 世界", user_id=sender, chat_id="group",
                             chat_kind="group", addressed=True)
    assert [text for _, text in channel.sent] == [
        "主人:世界", "只有主人可以使用这个命令。", "主人:世界", "只有主人可以使用这个命令。",
    ]


async def test_open_command(command_gateway, home):
    _, server, _, channel = command_gateway
    await channel.inject("/open 私聊", user_id="u2")
    await channel.inject("/open 群聊", user_id="unknown", chat_id="group",
                         chat_kind="group", addressed=True)
    await channel.inject("/open 陌生人", user_id="unknown", chat_id="dm")
    assert [text for _, text in channel.sent[:2]] == ["成员:私聊", "成员:群聊"]
    assert len(channel.sent) == 3 and "配对码" in channel.sent[-1][1]
    calls = home.plugins_dir / "hello" / "data" / "open"
    assert calls.read_text().splitlines() == ["私聊", "群聊"]
    assert not server.requests


async def test_bot_suffix_outside_telegram_is_plain_text(command_gateway):
    _, server, gateway, channel = command_gateway
    server.script(reply("模型答复"))
    await channel.inject("/hello@MyBot 世界")
    await gateway.wait_idle()
    assert channel.sent == []
    request, = server.requests
    assert request["messages"][-1]["content"] == "/hello@MyBot 世界"


async def test_command_error_and_timeout(command_gateway, caplog):
    _, server, gateway, channel = command_gateway
    await channel.inject("/broken")
    await channel.inject("/slow")
    assert [text for _, text in channel.sent] == ["命令执行失败", "命令执行失败"]
    assert "RuntimeError" in caplog.text and "TimeoutError" in caplog.text
    assert "private-value" not in caplog.text
    server.script(reply("继续回答"))
    await channel.inject("普通消息")
    await gateway.wait_idle()
    assert channel.streams[-1].text == "继续回答"


async def test_command_reply_goes_through_pre_send(command_gateway):
    _, _, _, channel = command_gateway
    await channel.inject("/hello 加前缀")
    assert channel.sent == [("c1", "前缀：主人:加前缀")]


async def test_command_does_not_start_a_turn(command_gateway, home):
    _, server, _, channel = command_gateway
    await channel.inject("/hello 世界")
    await channel.inject("/quiet value")
    await channel.inject("/quiet")
    assert channel.sent == [("c1", "主人:世界")]
    assert not server.requests
    with sqlite3.connect(home.state_db) as db:
        assert db.execute("SELECT COUNT(*) FROM sessions").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM messages").fetchone() == (0,)


async def test_builtin_commands_cannot_be_replaced(home, monkeypatch):
    from pion_agent.gateway import CommandTable

    async def handler(ctx):
        return "替换"

    table = CommandTable()
    with pytest.raises(ValueError, match="help"):
        table.register("help", "替换", handler, owner_only=False, source="hello")
    assert table.all() == list(COMMANDS)
    write_plugin(home, provides={"commands": ["hello"]}, source="""
async def handler(ctx): return "替换"
def register(ctx): ctx.register_command("help", "替换", handler)
""")
    channel = FakeChannel()
    async with runtime_for(home, monkeypatch, ["hello"], model=True, channel=channel) as (
        runtime, _, _,
    ):
        assert not runtime.plugins[0].ok and "help" in runtime.plugins[0].problem
        approve(runtime)
        await channel.inject("/help")
        assert "/help 查看帮助" in channel.sent[-1][1]


async def test_channel_rejecting_plugin_menu_keeps_builtin_commands(home, monkeypatch, caplog):
    class LimitedChannel(FakeChannel):
        async def set_commands(self, commands):
            if any(command.name == "hello" for command in commands):
                raise ValueError("命令菜单不兼容")
            await super().set_commands(commands)

    write_plugin(home, provides={"commands": ["hello"]}, source="""
async def hello(ctx): return "插件回答"
def register(ctx): ctx.register_command("hello", "问候", hello)
""")
    channel = LimitedChannel()
    async with runtime_for(home, monkeypatch, ["hello"], model=True, channel=channel) as (
        runtime, _, _,
    ):
        assert channel.commands == list(COMMANDS)
        assert "命令菜单" in caplog.text
        approve(runtime)
        await channel.inject("/hello")
        assert channel.sent == [("c1", "插件回答")]
