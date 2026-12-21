import pytest
import test_reload
from fakes.channel import FakeChannel
from fakes.model_server import reply

from pion_agent.config import ModelRef, load_config, update_config

reload_runtime = test_reload.reload_runtime


@pytest.fixture
async def model_gateway(reload_runtime):
    runtime, server = reload_runtime
    channel = FakeChannel()
    gateway = runtime.build_gateway([channel])
    await gateway.start()
    identity = runtime.identity
    for user, owner in (("u1", True), ("u2", False)):
        code = identity.request_code("fake", user, user, user)
        identity.approve("fake", code, owner=owner)
    try:
        yield gateway, channel, identity, server
    finally:
        await gateway.stop()


async def test_model_command_lists_and_switches(home, model_gateway):
    gateway, channel, _, server = model_gateway
    await channel.inject("/model")
    lines = channel.sent[-1][1].splitlines()
    assert "当前：test/old" in lines
    assert "test/old" in lines and "test/new" in lines
    await channel.inject("/model test/new")
    assert "已切换到 test/new" in channel.sent[-1][1]
    assert load_config(home).chat == ModelRef("test", "new")
    assert server.requests == []
    server.script(reply("新模型回答"))
    await channel.inject("问题")
    await gateway.wait_idle()
    assert [request["model"] for request in server.requests] == ["new"]
    assert channel.streams[-1].text == "新模型回答"


async def test_model_command_refused(home, model_gateway):
    _, channel, identity, server = model_gateway
    before = home.config_file.read_bytes()
    await channel.inject("/model", user_id="u2")
    assert channel.sent[-1][1] == "只有主人可以使用这个命令。"
    code = identity.request_group_code("fake", "group", "群")
    identity.approve("fake", code)
    await channel.inject("/model", chat_id="group", chat_kind="group", addressed=True)
    assert channel.sent[-1][1] == "只有主人可以在私聊里使用这个命令。"
    await channel.inject("/model test/missing")
    lines = channel.sent[-1][1].splitlines()
    assert "test/missing" in lines[0] and "不存在" in lines[0]
    assert "test/old" in lines and "test/new" in lines
    assert home.config_file.read_bytes() == before
    assert server.requests == []


async def test_model_command_lists_and_switches_unregistered_refs(
    home, model_gateway, reload_runtime,
):
    gateway, channel, _, server = model_gateway
    runtime, _ = reload_runtime
    # 模拟已有配置里的未登记对话模型和候补模型。
    update_config(home, "providers.test.models", {"new": None})
    update_config(home, "models.fallback", {"provider": "test", "model": "backup"})
    await runtime.reload()

    await channel.inject("/model")
    assert channel.sent[-1][1].splitlines()[:2] == ["当前：test/old", "可选模型："]
    assert sorted(channel.sent[-1][1].splitlines()[2:]) == [
        "test/backup", "test/new", "test/old",
    ]

    await channel.inject("/model test/backup")
    assert "已切换到 test/backup" in channel.sent[-1][1]
    assert load_config(home).chat == ModelRef("test", "backup")
    await channel.inject("/model")
    assert channel.sent[-1][1].splitlines()[2:].count("test/backup") == 1
    server.script(reply("候补模型回答"))
    await channel.inject("问题")
    await gateway.wait_idle()
    assert [request["model"] for request in server.requests] == ["backup"]


async def test_model_command_rolls_back_failed_reload(home, model_gateway, monkeypatch):
    gateway, channel, _, server = model_gateway
    monkeypatch.setenv("PION_TEST_RELOAD_KEY", "")
    await channel.inject("/model test/new")
    assert "密钥没有设置" in channel.sent[-1][1]
    assert load_config(home).chat == ModelRef("test", "old")
    server.script(reply("旧模型回答"))
    await channel.inject("问题")
    await gateway.wait_idle()
    assert [request["model"] for request in server.requests] == ["old"]
