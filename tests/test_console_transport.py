import asyncio
import json
import os
import socket
import stat
from pathlib import Path

import pytest
from fakes.model_server import reply
from test_console_service import Events, console
from test_run import running, services

from pion_agent.cli.main import build_runtime
from pion_agent.cli.run_cmd import run_gateway
from pion_agent.config import update_config
from pion_agent.console import BackendError
from pion_agent.console.transport import ConsoleServer, SocketBackend, gateway_running
from pion_agent.errors import UserFacingError
from pion_agent.paths import Home

__all__ = ["console", "services"]


@pytest.fixture
def socket_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return Path("run/console.sock")


@pytest.fixture
async def listener(console, socket_path):
    server = ConsoleServer(console[-1], socket_path)
    await server.start()
    try:
        yield server, socket_path
    finally:
        await server.stop()


async def test_socket_roundtrip(console, listener):
    _, model, _, _, _ = console
    _, path = listener
    backend = SocketBackend(path)
    events = Events()
    finished = asyncio.Event()

    async def receive(event):
        events.append(event)
        if event["event"] == "finish":
            finished.set()

    await backend.connect(receive)
    try:
        assert (await backend.request("status"))["mode"] == "standalone"
        model.script(reply("来自模型"))
        assert await backend.request("send", text="请求") == {}
        await asyncio.wait_for(finished.wait(), 3)
        assert events == [
            {"event": "text", "delta": "来自模型"}, {"event": "finish", "note": None},
        ]
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    finally:
        await backend.close()


async def test_stale_socket_file_is_replaced(console, socket_path):
    path = socket_path
    assert not await gateway_running(path)
    path.parent.mkdir()
    with socket.socket(socket.AF_UNIX) as old:
        old.bind(str(path))
    assert path.is_socket() and not await gateway_running(path)
    server = ConsoleServer(console[-1], path)
    await server.start()
    try:
        assert await gateway_running(path)
    finally:
        await server.stop()
    assert not path.exists()
    path.parent.rmdir()
    Path("other").mkdir(mode=0o755)
    original_mode = Path("other").stat().st_mode
    path.parent.symlink_to("other", target_is_directory=True)
    with pytest.raises(BackendError, match="符号链接"):
        await server.start()
    assert Path("other").stat().st_mode == original_mode
    assert list(Path("other").iterdir()) == []


async def test_long_home_path_uses_short_socket_path(console, tmp_path, monkeypatch):
    # 保留真实 Unix 监听，同时把测试创建的临时套接字留在 pytest 的临时目录。
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("tempfile.tempdir", ".")
    first = Home(Path("/") / ("a" * 199), "default")
    second = Home(Path("/") / ("b" * 199), "default")
    path = first.console_socket
    assert len(os.fsencode(path)) <= 100
    assert first.console_socket == path and second.console_socket != path
    server = ConsoleServer(console[-1], path)
    await server.start()
    try:
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert await gateway_running(path)
    finally:
        await server.stop()


async def test_server_stop_sets_backend_closed(console, listener):
    server, path = listener
    service = console[-1]
    entered = asyncio.Event()
    release = asyncio.Event()

    async def block(event):
        entered.set()
        await release.wait()

    unsubscribe = service.subscribe(block)
    backend = SocketBackend(path)
    await backend.connect(Events().append_event)
    pending = asyncio.create_task(backend.request("send", text="/help"))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await asyncio.wait_for(server.stop(), 3)
        await asyncio.wait_for(backend.closed.wait(), 3)
        with pytest.raises(BackendError, match="断开"):
            await pending
    finally:
        release.set()
        unsubscribe()
        await asyncio.gather(pending, return_exceptions=True)
        await backend.close()


async def test_oversized_and_malformed_lines(listener):
    _, path = listener
    reader, writer = await asyncio.open_unix_connection(path)
    try:
        writer.write(
            b'not json\n{"id":1,"op":"send","text":1}\n'
            b'{"id":2,"op":"unknown"}\n{"id":3,"op":"status"}\n',
        )
        await writer.drain()
        malformed = json.loads(await asyncio.wait_for(reader.readline(), 3))
        assert malformed["ok"] is False and malformed["error"]
        for request_id, error in [(1, "类型"), (2, "未知")]:
            rejected = json.loads(await asyncio.wait_for(reader.readline(), 3))
            assert rejected["id"] == request_id and rejected["ok"] is False
            assert error in rejected["error"]
        status = json.loads(await asyncio.wait_for(reader.readline(), 3))
        assert status["ok"] is True and status["id"] == 3
        writer.write(b"x" * (8 * 1024 * 1024 + 1) + b"\n")
        try:
            await asyncio.wait_for(writer.drain(), 3)
            assert await asyncio.wait_for(reader.read(), 3) == b""
        except (BrokenPipeError, ConnectionResetError):
            pass
    finally:
        writer.close()
        await asyncio.gather(writer.wait_closed(), return_exceptions=True)
    backend = SocketBackend(path)
    await backend.connect(Events().append_event)
    try:
        assert (await backend.request("status"))["mode"] == "standalone"
    finally:
        await backend.close()


async def test_run_gateway_serves_console(home, services, monkeypatch):
    monkeypatch.chdir(home.root.parent)
    home = Home(Path(home.root.name), home.profile)
    path = home.console_socket
    async with running(build_runtime(home)):
        async with asyncio.timeout(3):
            while not await gateway_running(path):
                await asyncio.sleep(0.01)
        backend = SocketBackend(path)
        await backend.connect(Events().append_event)
        try:
            channels = [
                row["name"] for row in (await backend.request("status"))["channels"]
                if row["state"] == "ok"
            ]
            assert channels == ["pion"]
            assert (await backend.request("status"))["mode"] == "gateway"
        finally:
            await backend.close()
    assert not path.exists()
    update_config(home, "channels.pion.enabled", False)
    runtime = build_runtime(home)
    try:
        with pytest.raises(UserFacingError, match="没有启用任何渠道"):
            await run_gateway(runtime, stop=asyncio.Event())
    finally:
        runtime.store.close()


async def test_status_reflects_channel_health(home, services, monkeypatch):
    _, pion = services
    pion.fail_next("events.poll", "INTERNAL", message=pion.token)
    monkeypatch.chdir(home.root.parent)
    home = Home(Path(home.root.name), home.profile)
    runtime = build_runtime(home)
    async with running(runtime):
        async with asyncio.timeout(3):
            while not await gateway_running(home.console_socket):
                await asyncio.sleep(0.01)
        backend = SocketBackend(home.console_socket)
        await backend.connect(Events().append_event)
        try:
            snapshot = await backend.request("status")
            assert snapshot["mode"] == "gateway"
            channel = runtime._services["gateway"].channel("pion")
            async with asyncio.timeout(2):
                while channel.health() is None:
                    await asyncio.sleep(0.01)
            row, = [row for row in (await backend.request("status"))["channels"]
                    if row["name"] == "pion"]
            assert row["state"] == "error" and row["detail"] == channel.health()
        finally:
            await backend.close()


async def test_cli_model_set_notifies_running_gateway(home, services, monkeypatch, capsys):
    from pion_agent.cli.main import main
    from pion_agent.config import load_config

    model, _ = services
    monkeypatch.chdir(home.root.parent)
    home = Home(Path(home.root.name), home.profile)
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    update_config(home, "providers.local.models", {"test": {}, "new": {}})
    update_config(home, "providers.missing", {
        "base_url": model.base_url, "api_key_env": "TASK7_MISSING_API_KEY", "models": {"bad": {}},
    })
    monkeypatch.delenv("TASK7_MISSING_API_KEY", raising=False)
    notice = "已通知运行中的网关"

    async def cli(*args):
        code = await asyncio.to_thread(main, ["--profile", "default", *args])
        output = capsys.readouterr()
        return code, (output.out + output.err).strip()

    for args in [("model", "set", "local", "test"), ("toolsets", "enable", "file"),
                 ("toolsets", "disable", "file")]:
        code, output = await cli(*args)
        assert code == 0 and notice not in output

    runtime = build_runtime(home)
    async with running(runtime):
        async with asyncio.timeout(3):
            while not await gateway_running(home.console_socket):
                await asyncio.sleep(0.01)
        console_channel = runtime._services["gateway"].channel("local")
        original_reload = runtime.reload
        prompt_availability = []

        async def observe_reload():
            prompt_availability.append(console_channel.can_prompt)
            await original_reload()

        monkeypatch.setattr(runtime, "reload", observe_reload)
        code, output = await cli("model", "set", "local", "new")
        assert code == 0 and output.endswith(notice)
        assert prompt_availability == [False]

        backend = SocketBackend(home.console_socket)
        events = Events()
        await backend.connect(events.append_event)
        try:
            for action, enabled in [("enable", True), ("disable", False)]:
                code, output = await cli("toolsets", action, "file")
                assert code == 0 and output.endswith(notice)
                model.script(reply("工具配置已读取"))
                await backend.request("send", text=f"测试 {action}")
                async with asyncio.timeout(3):
                    while not any(event["event"] == "finish" for event in events):
                        await asyncio.sleep(0.01)
                events.clear()
                assert model.requests[-1]["model"] == "new"
                names = {tool["function"]["name"] for tool in model.requests[-1]["tools"]}
                assert ("read_file" in names) is enabled

            code, output = await cli("model", "set", "missing", "bad")
            assert code == 1 and "TASK7_MISSING_API_KEY" in output and notice not in output
            assert load_config(home).chat.model == "bad"
            assert (await backend.request("status"))["model"] == "local/new"
            code, output = await cli("toolsets", "enable", "file")
            assert code == 1 and "TASK7_MISSING_API_KEY" in output
            assert "file" in load_config(home).owner_toolsets
            row, = [row for row in (await backend.request("status"))["toolsets"]
                    if row["name"] == "file"]
            assert row["owner"] is False
        finally:
            await backend.close()
