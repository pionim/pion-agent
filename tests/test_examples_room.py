import asyncio
import re
import socket
from pathlib import Path

import pytest
from aiohttp import ClientSession, ClientTimeout
from fakes.model_server import FakeModelServer, reply
from test_run import configure_model

from pion_agent.channels.registry import build_channels, plugin_channel_names
from pion_agent.cli.main import build_runtime
from pion_agent.config import set_secret, update_config
from pion_agent.identity import Role

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
ROOM = EXAMPLES / "plugins/room"
TOKEN = "room-test-token"
MESSAGE = {"user": "u1", "name": "小王", "text": "你好"}


def install_room(home):
    directory = home.plugins_dir / "room"
    directory.mkdir(mode=0o700)
    for filename in ("plugin.yaml", "plugin.py", "room.py"):
        target = directory / filename
        target.write_bytes((ROOM / filename).read_bytes())
        target.chmod(0o600)
    update_config(home, "plugins.enabled", ["room"])


@pytest.fixture
async def rig(home, unused_tcp_port):
    install_room(home)
    update_config(home, "plugins.config.room", {"enabled": True, "port": unused_tcp_port})
    set_secret(home, "ROOM_TOKEN", TOKEN)
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        runtime = build_runtime(home)
        channels = build_channels(home, runtime.config, runtime.secrets)
        gateway = runtime.build_gateway(channels)
        try:
            room, = [channel for channel in channels if channel.name == "room"]
            await gateway.start()
            async with ClientSession(timeout=ClientTimeout(total=2)) as client:
                yield runtime, gateway, room, model, client, unused_tcp_port
        finally:
            await gateway.stop()
            await runtime.aclose()
            runtime.store.close()


@pytest.fixture
def endpoint(rig):
    *_, port = rig
    return f"http://127.0.0.1:{port}/messages"


AUTH = {"Authorization": f"Bearer {TOKEN}"}


async def test_room_end_to_end(rig, endpoint, monkeypatch):
    runtime, gateway, room, model, client, _ = rig
    monkeypatch.setattr(room, "poll_timeout", 0.3)
    async with client.post(endpoint, json=MESSAGE, headers=AUTH) as response:
        assert response.status == 202
        first = (await response.json())["id"]
        assert type(first) is int
    async with client.get(endpoint, params={"user": "u1"}, headers=AUTH) as response:
        assert response.status == 200
        pairing, = (await response.json())["messages"]
    code = re.search(r"配对码：([A-Z0-9]{8})\b", pairing["text"])
    assert code is not None
    assert model.requests == []
    pending, = runtime.identity.pending("room")
    assert (pending.user_id, pending.user_name, pending.chat_id) == ("u1", "小王", "u1")
    runtime.identity.approve("room", code[1], owner=True)
    assert runtime.identity.role("room", "u1") is Role.OWNER

    model.script(reply("完整回复", chunks=["完整", "回复"]))
    async with client.post(endpoint, json=MESSAGE, headers=AUTH) as response:
        assert response.status == 202
        assert (await response.json())["id"] == first + 1
    params = {"user": "u1", "after": pairing["id"]}
    async with client.get(endpoint, params=params, headers=AUTH) as response:
        assert response.status == 200
        answer, = (await response.json())["messages"]
    await gateway.wait_idle()
    assert answer == {"id": pairing["id"] + 1, "text": "完整回复"}
    request, = model.requests
    assert request["messages"][-1] == {"role": "user", "content": "你好"}
    assert runtime.store.current_session("room:dm:u1") is not None

    params["after"] = answer["id"]
    loop = asyncio.get_running_loop()
    start = loop.time()
    async with asyncio.timeout(1), client.get(endpoint, params=params, headers=AUTH) as response:
        assert response.status == 200
        assert await response.json() == {"messages": []}
    assert loop.time() - start >= 0.25


async def test_room_rejects_without_token(rig, endpoint, monkeypatch):
    runtime, gateway, _, model, client, port = rig
    original = gateway.on_message
    events = []

    async def record(message):
        events.append(message)
        await original(message)

    monkeypatch.setattr(gateway, "on_message", record)
    for headers in ({}, {"Authorization": "Bearer wrong"}):
        async with client.post(endpoint, json=MESSAGE, headers=headers) as response:
            assert response.status == 401
        async with client.get(endpoint, params={"user": "u1"}, headers=headers) as response:
            assert response.status == 401
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(
            b"GET /messages?user=u1 HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Authorization: Bearer \xff\r\nConnection: close\r\n\r\n",
        )
        await writer.drain()
        async with asyncio.timeout(1):
            status = await reader.readline()
        assert status.split()[1] == b"401"
    finally:
        writer.close()
        await writer.wait_closed()
    assert events == model.requests == runtime.identity.pending("room") == []


async def test_room_binds_loopback_only(rig):
    _, _, room, _, _, port = rig
    assert room._runner.addresses == [("127.0.0.1", port)]
    address = await room.check()
    assert f"127.0.0.1:{port}" in address
    assert re.search(r"[\u4e00-\u9fff]", address) and "\n" not in address


@pytest.mark.parametrize("missing_token", [False, True])
def test_room_disabled_by_default(home, monkeypatch, missing_token):
    install_room(home)
    monkeypatch.delenv("ROOM_TOKEN", raising=False)
    if missing_token:
        update_config(home, "plugins.config.room", {"enabled": True})
    else:
        set_secret(home, "ROOM_TOKEN", TOKEN)
    bound = []
    original_bind = socket.socket.bind

    def record_bind(sock, address):
        bound.append(address)
        return original_bind(sock, address)

    monkeypatch.setattr(socket.socket, "bind", record_bind)
    runtime = build_runtime(home)
    try:
        assert "room" in plugin_channel_names(runtime.config)
        assert all(
            channel.name != "room"
            for channel in build_channels(home, runtime.config, runtime.secrets)
        )
        assert bound == []
    finally:
        runtime.store.close()


async def test_room_stops_cleanly(rig, endpoint, monkeypatch):
    _, gateway, room, _, client, port = rig
    # 等请求确实进入长轮询，再停止网关。
    started = asyncio.Event()
    condition = room._messages_changed
    original_wait = condition.wait

    async def signal_wait():
        started.set()
        return await original_wait()

    monkeypatch.setattr(condition, "wait", signal_wait)

    async def poll():
        async with client.get(endpoint, params={"user": "u1"}, headers=AUTH) as response:
            return response.status, await response.json()

    async with asyncio.timeout(1), asyncio.TaskGroup() as tasks:
        request = tasks.create_task(poll())
        await started.wait()
        assert not request.done()
        await gateway.stop()
    assert request.result() == (200, {"messages": []})
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        sock.listen()


def test_room_code_is_short():
    sources = [(ROOM / filename).read_text() for filename in ("plugin.py", "room.py")]
    assert sum(len(source.splitlines()) for source in sources) <= 200
