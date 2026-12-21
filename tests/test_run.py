import asyncio
import socket
from contextlib import asynccontextmanager

import pytest
from fakes.channel import FakeChannel
from fakes.model_server import FakeModelServer, reply
from fakes.pion_server import FakePionServer

from pion_agent.channels.registry import register_channel
from pion_agent.cli.main import build_runtime, main
from pion_agent.cli.run_cmd import run_gateway
from pion_agent.config import set_secret, update_config
from pion_agent.errors import UserFacingError
from pion_agent.lock import GatewayLock


def configure_model(home, base_url):
    update_config(home, "providers.local", {
        "base_url": base_url, "api_key_env": "TASK12_TEST_API_KEY", "models": {"test": {}},
    })
    update_config(home, "models.chat", {"provider": "local", "model": "test"})
    set_secret(home, "TASK12_TEST_API_KEY", "test-model-secret")


def configure_pion(home, pion):
    set_secret(home, "PION_API_ROOT", pion.api_root)
    set_secret(home, "PION_BOT_TOKEN", pion.token)
    update_config(home, "channels.pion.enabled", True)


async def wait_until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


@asynccontextmanager
async def running(runtime):
    stop = asyncio.Event()
    task = asyncio.create_task(run_gateway(runtime, stop=stop))
    try:
        yield task
    finally:
        stop.set()
        try:
            await asyncio.wait_for(task, 5)
        finally:
            runtime.store.close()


@pytest.fixture
async def services(home):
    async with FakeModelServer() as model, FakePionServer() as pion:
        configure_model(home, model.base_url)
        configure_pion(home, pion)
        yield model, pion


def test_run_without_model_points_to_setup(home, monkeypatch, capsys):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    assert main(["--profile", "default", "run"]) == 1
    assert "没有配置对话模型，请运行 pion-agent setup" in capsys.readouterr().err


async def test_run_without_channels_points_to_setup(home):
    configure_model(home, "http://127.0.0.1:1/v1")
    runtime = build_runtime(home)
    try:
        with pytest.raises(UserFacingError) as error:
            await run_gateway(runtime, stop=asyncio.Event())
        assert str(error.value).splitlines() == [
            "没有启用任何渠道。请运行 pion-agent setup 连接渠道，或用 pion-agent chat 在本机对话。"
        ]
    finally:
        runtime.store.close()


async def test_run_serves_pion_until_stopped(home, services):
    model, pion = services
    model.script(reply("收到"))
    runtime = build_runtime(home)
    async with running(runtime) as task:
        pion.push_text("chat", "user", "第一次")
        await wait_until(lambda: bool(pion.messages))
        pending, = runtime.identity.pending("pion")
        assert pending.code in pion.messages[0]["text"]
        assert model.requests == []
        runtime.identity.approve("pion", pending.code, owner=True)
        pion.push_text("chat", "user", "第二次")
        await wait_until(lambda: any(
            msg["finished"] and msg["text"] == "收到" for msg in pion.messages
        ))
        assert model.requests[0]["messages"][-1]["content"] == "第二次"
        assert not task.done()
    assert task.result() == 0
    lock = GatewayLock(home.lock_file)
    lock.acquire()
    lock.release()


async def test_second_gateway_on_same_profile_refuses(home, services):
    _, pion = services
    first = build_runtime(home)
    second = build_runtime(home)
    try:
        async with running(first):
            await wait_until(lambda: bool(pion.calls["events.poll"]))
            with pytest.raises(UserFacingError, match="已经在运行"):
                await run_gateway(second, stop=asyncio.Event())
            assert len(pion.calls["commands.set"]) == len(pion.calls["me.get"]) == 1
            assert [poll["cursor"] for poll in pion.calls["events.poll"]] == [0]
    finally:
        second.store.close()


async def test_fatal_channel_error_ends_run_with_message(home, services, capsys):
    _, pion = services
    async with running(build_runtime(home)) as task:
        await wait_until(lambda: bool(pion.calls["events.poll"]))
        pion.revoke_token()
        assert await asyncio.wait_for(asyncio.shield(task), 5) == 1
    assert "重新配对" in capsys.readouterr().out


async def test_run_hints_when_no_owner(home, services, capsys):
    _, pion = services
    async with running(build_runtime(home)):
        await wait_until(lambda: bool(pion.calls["events.poll"]))
        output = capsys.readouterr().out
        assert "网关已启动：Pion IM。按 Ctrl+C 停止。" in output
        assert "还没有指定主人" in output
        assert "pion-agent pairing approve pion <配对码> --owner" in output


async def test_run_exits_and_releases_lock_when_only_api_port_is_occupied(home, capsys):
    configure_model(home, "http://127.0.0.1:1/v1")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        update_config(home, "channels.api", {"enabled": True, "port": listener.getsockname()[1]})
        runtime = build_runtime(home)
        try:
            assert await asyncio.wait_for(run_gateway(runtime, stop=asyncio.Event()), 1) == 1
            output = capsys.readouterr().out
            assert "没有渠道启动成功" in output and "pion-agent doctor" in output
            assert "网关已启动" not in output
            assert runtime.mcp is None
            assert not home.console_socket.exists()
        finally:
            runtime.store.close()

    stop = asyncio.Event()
    stop.set()
    runtime = build_runtime(home)
    try:
        assert await run_gateway(runtime, stop=stop) == 0
        assert capsys.readouterr().out.splitlines() == ["网关已启动：api。按 Ctrl+C 停止。"]
    finally:
        runtime.store.close()


async def test_run_keeps_pion_running_when_api_port_is_occupied(home, services, capsys):
    _, pion = services
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        update_config(home, "channels.api", {"enabled": True, "port": listener.getsockname()[1]})
        async with running(build_runtime(home)) as task:
            await wait_until(lambda: task.done() or bool(pion.calls["events.poll"]))
            output = capsys.readouterr().out.splitlines()
            assert "网关已启动：Pion IM。按 Ctrl+C 停止。" in output
            assert any("渠道 api 启动失败" in line and "监听地址和端口" in line for line in output)
            assert not task.done()
        assert task.result() == 0


async def test_run_lists_both_channels_when_all_start(home, services, capsys):
    _, pion = services
    update_config(home, "channels.api", {"enabled": True, "port": 0})
    async with running(build_runtime(home)) as task:
        await wait_until(lambda: task.done() or bool(pion.calls["events.poll"]))
        output = capsys.readouterr().out
        assert "网关已启动：api、Pion IM。按 Ctrl+C 停止。" in output
        assert "启动失败" not in output
        assert not task.done()
    assert task.result() == 0


async def test_run_rejects_failed_plugin_without_exposing_exception_message(home, capsys, caplog):
    class BrokenChannel(FakeChannel):
        async def start(self, handler):
            raise UserFacingError("private-start-value")

    configure_model(home, "http://127.0.0.1:1/v1")
    runtime = build_runtime(home)
    register_channel("broken", lambda *_: BrokenChannel("broken"), config=runtime.config)
    stop = asyncio.Event()
    stop.set()
    try:
        code = await run_gateway(runtime, stop=stop)
        output = capsys.readouterr().out
        assert code == 1
        assert "没有渠道启动成功" in output
        assert "网关已启动" not in output
        assert "private-start-value" not in output + caplog.text
    finally:
        runtime.store.close()


def test_run_warns_about_unknown_config_on_stderr(home, monkeypatch, capsys):
    from pion_agent.cli import run_cmd

    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    update_config(home, "extra", {"secret": "unused-config-value"})
    update_config(home, "channels.pion.webhook_port", 9000)

    async def start_and_stop(runtime, *, stop):
        assert runtime.config.pion.webhook_port == 8644
        return 0

    monkeypatch.setattr(run_cmd, "run_gateway", start_and_stop)
    assert main(["run"]) == 0
    captured = capsys.readouterr()
    assert captured.err.splitlines() == [
        "未识别的配置键 channels.pion.webhook_port，将被忽略，是否想写 channels.pion.webhook.port？",
        "未识别的配置键 extra，将被忽略",
    ]
    assert "未识别的配置键" not in captured.out
