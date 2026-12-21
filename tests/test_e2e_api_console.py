import asyncio
import json
import shlex
import socket
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fakes.model_server import FakeModelServer, reply, tool_calls
from openai import AsyncOpenAI, AuthenticationError
from test_console_service import Events
from test_e2e_telegram_feishu import call, script_approval
from test_run import configure_model, running, services, wait_until

from pion_agent.channels.registry import build_channels
from pion_agent.cli.main import build_runtime, main
from pion_agent.config import update_config
from pion_agent.console import BackendError
from pion_agent.console.channel import ConsoleChannel
from pion_agent.console.service import ConsoleService
from pion_agent.console.transport import (
    InProcessBackend,
    SocketBackend,
    gateway_running,
)
from pion_agent.identity import Role
from pion_agent.paths import Home

__all__ = ["services"]


@pytest.fixture
async def entry(home, monkeypatch):
    monkeypatch.chdir(home.root.parent)
    monkeypatch.setattr("tempfile.tempdir", ".")
    home = Home(Path(home.root.name), home.profile)
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        update_config(home, "channels.api", {"enabled": True, "port": 0, "model_name": "入口模型"})
        runtime = build_runtime(home)
        async with running(runtime):
            await wait_until(home.console_socket.is_socket)
            api = runtime._services["gateway"].channel("api")
            yield home, model, f"http://127.0.0.1:{api.port}/v1", runtime


@asynccontextmanager
async def attached(home):
    backend = SocketBackend(home.console_socket)
    events = Events()
    await backend.connect(events.append_event)
    try:
        yield backend, events
    finally:
        await backend.close()


def cli(*args):
    return main(["--profile", "default", *args])


def create_key(capsys, *, owner=False):
    assert cli("api-keys", "create", "端到端", *(["--owner"] if owner else [])) == 0
    secret, = [line for line in capsys.readouterr().out.splitlines() if line.startswith("bak_")]
    assert cli("api-keys", "list") == 0
    key_id = capsys.readouterr().out.split("\t", 1)[0]
    return key_id, secret


def user(text):
    return {"role": "user", "content": text}


async def complete(client, text):
    response = await client.chat.completions.create(model="入口模型", messages=[user(text)])
    return response.choices[0].message.content


async def assert_console_reply(backend, events, text, chunks):
    assert await backend.request("send", text=text) == {}
    await wait_until(lambda: any(event["event"] == "finish" for event in events))
    assert [event["delta"] for event in events if event["event"] == "text"] == chunks


async def test_openai_sdk_talks_to_entry(entry, capsys):
    _, model, url, _ = entry
    key_id, secret = create_key(capsys)
    model.script(reply("第一轮回答"), reply("第二轮回答", chunks=["第二轮", "回答"]))
    async with AsyncOpenAI(
        base_url=url, api_key=secret, default_headers={"X-Pion-Session": "thread"},
        timeout=3, max_retries=0,
    ) as client:
        assert [item.id for item in (await client.models.list()).data] == ["入口模型"]
        assert await complete(client, "第一轮问题") == "第一轮回答"
        stream = await client.chat.completions.create(
            model="入口模型", messages=[user("第二轮问题")], stream=True,
        )
        async with stream:
            deltas = [chunk.choices[0].delta.content async for chunk in stream]
        assert [delta for delta in deltas if delta] == ["第二轮", "回答"]
        assert model.requests[1]["messages"][-3:] == [
            user("第一轮问题"), {"role": "assistant", "content": "第一轮回答"}, user("第二轮问题"),
        ]
        assert cli("api-keys", "revoke", key_id) == 0
        with pytest.raises(AuthenticationError):
            await complete(client, "密钥已经吊销")
        assert len(model.requests) == 2


async def test_console_attached_to_running_gateway(entry):
    home, model, _, _ = entry
    model.script(reply("控制台你好", chunks=["控制台", "你好"]))
    async with attached(home) as (backend, events):
        status = await backend.request("status")
        assert status["mode"] == "gateway"
        api, = [row for row in status["channels"] if row["name"] == "api"]
        assert api["state"] == "ok" and api["detail"] == ""
        await assert_console_reply(backend, events, "控制台消息", ["控制台", "你好"])
        assert await backend.request("reload") == {}
        with pytest.raises(BackendError, match="未知参数"):
            await backend.request("reload", extra=True)


async def test_approval_from_entry_reaches_console(entry, capsys):
    home, model, url, runtime = entry
    _, secret = create_key(capsys, owner=True)
    target = home.root.resolve() / "approve-delete"
    denied = home.root.resolve() / "deny-delete"
    script_approval(model, target)
    denied.mkdir()
    model.script(
        tool_calls(call("terminal", command=f"rm -rf {shlex.quote(str(denied))}")),
        reply("未执行删除"),
    )
    async with AsyncOpenAI(base_url=url, api_key=secret, timeout=3, max_retries=0) as client:
        async with attached(home) as (backend, events):
            async with asyncio.TaskGroup() as tasks:
                pending = tasks.create_task(complete(client, "删除测试目录"))
                await wait_until(lambda: any(event["event"] == "prompt" for event in events))
                prompt, = [event for event in events if event["event"] == "prompt"]
                assert target.name in prompt["text"] and target.exists() and not pending.done()
                allow, = [item["value"] for item in prompt["options"] if item["label"] == "允许一次"]
                assert await backend.request("answer", message_id=prompt["message_id"], value=allow) == {}
            assert pending.result() == "已完成删除"
            assert not target.exists()

        # 等服务端观察到 Unix 客户端关闭，避免把下一次批准投给已退出的界面。
        console = runtime._services["gateway"].channel("local")
        await wait_until(lambda: not console.can_prompt)
        assert await complete(client, "再删除一个测试目录") == "未执行删除"
        assert denied.is_dir()
    allowed_result, denied_result = [
        json.loads(request["messages"][-1]["content"]) for request in model.requests[1::2]
    ]
    assert allowed_result["exit_code"] == 0
    assert denied_result["status"] == "denied" and "递归删除" in denied_result["error"]


async def test_pairing_via_console_admin(home, services, monkeypatch):
    model, pion = services
    monkeypatch.chdir(home.root.parent)
    monkeypatch.setattr("tempfile.tempdir", ".")
    home = Home(Path(home.root.name), home.profile)
    runtime = build_runtime(home)
    async with running(runtime):
        await wait_until(home.console_socket.is_socket)
        async with attached(home) as (backend, _):
            pion.push_text("chat", "stranger", "初次见面")
            await wait_until(lambda: bool(pion.messages))
            pending, = (await backend.request("status"))["pending"]
            assert pending["code"] in pion.messages[0]["text"]
            assert not model.requests
            result = await backend.request(
                "admin", argv=["pairing", "approve", "pion", pending["code"], "--owner"],
            )
            assert result["code"] == 0
            assert runtime.identity.role("pion", "stranger") == Role.OWNER
            model.script(reply("主人你好"))
            pion.push_text("chat", "stranger", "配对后的消息")
            await wait_until(lambda: any(
                message["finished"] and message["text"] == "主人你好" for message in pion.messages
            ))
            assert "terminal" in {tool["function"]["name"] for tool in model.requests[0]["tools"]}


async def test_standalone_tui_backend_when_gateway_not_running(home, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", ".")
    assert not await gateway_running(home.console_socket)
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        model.script(reply("独立对话", chunks=["独立", "对话"]))
        runtime = build_runtime(home)
        channel = ConsoleChannel(runtime.console_secrets)
        gateway = runtime.build_gateway([channel])
        service = ConsoleService(runtime, gateway, channel, mode="standalone")
        backend = InProcessBackend(service)
        events = Events()
        try:
            await gateway.start()
            await backend.connect(events.append_event)
            assert (await backend.request("status"))["mode"] == "standalone"
            await assert_console_reply(backend, events, "本机消息", ["独立", "对话"])
            assert runtime.store.current_session("local:dm:local").role == "owner"
        finally:
            await backend.close()
            await gateway.stop()
            await runtime.aclose()
            runtime.store.close()


async def test_quiet_start_still_holds(home, monkeypatch):
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        calls = []
        connect, bind = socket.socket.connect, socket.socket.bind

        def record_connect(sock, address):
            calls.append(("connect", address))
            return connect(sock, address)

        def record_bind(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                calls.append(("bind", address))
            return bind(sock, address)

        monkeypatch.setattr(socket.socket, "connect", record_connect)
        monkeypatch.setattr(socket.socket, "bind", record_bind)
        runtime = build_runtime(home)
        channels = build_channels(home, runtime.config, runtime.secrets)
        gateway = runtime.build_gateway(channels)
        try:
            await gateway.start()
            assert channels == [] and not model.requests
            assert calls == []
        finally:
            await gateway.stop()
            await runtime.aclose()
            runtime.store.close()
