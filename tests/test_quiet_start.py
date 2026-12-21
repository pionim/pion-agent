import socket
from urllib.parse import urlsplit

import pytest
from fakes.model_server import FakeModelServer, reply
from fakes.pion_server import FakePionServer
from test_run import configure_model, configure_pion, running, wait_until

from pion_agent.channels.registry import build_channels
from pion_agent.cli.main import build_runtime, main
from pion_agent.config import set_secret, update_config
from pion_agent.gateway import Gateway


@pytest.fixture
def connections(network_fence, monkeypatch):
    targets = []
    connect = socket.socket.connect

    def record(sock, address):
        targets.append(address)
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", record)
    return targets


def test_empty_home_commands_make_no_connections(tmp_path, monkeypatch, connections):
    monkeypatch.setenv("PION_AGENT_HOME", str(tmp_path / "empty"))
    for command, status in [
        (["--help"], 0), (["pairing", "list"], 0), (["owner", "list"], 0),
        (["model"], 0), (["doctor"], 1), (["skills", "list"], 0),
    ]:
        assert main(["--profile", "default", *command]) == status
        assert connections == [], command


async def test_gateway_without_channels_makes_no_connections(home, connections):
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        runtime = build_runtime(home)
        gateway = Gateway(home, runtime.config, runtime.store, runtime.identity, runtime.agent, [])
        try:
            await gateway.start()
            await gateway.stop()
        finally:
            await runtime.model.aclose()
            runtime.store.close()
        assert model.requests == []
    assert connections == []


async def test_run_connects_only_to_configured_services(home, connections):
    async with FakeModelServer() as model, FakePionServer() as pion:
        model.script(reply("好"))
        configure_model(home, model.base_url)
        configure_pion(home, pion)
        runtime = build_runtime(home)
        code = runtime.identity.request_code("pion", "user", "小明", "chat")
        runtime.identity.approve("pion", code, owner=True)
        async with running(runtime):
            pion.push_text("chat", "user", "你好")
            await wait_until(lambda: any(
                msg["finished"] and msg["text"] == "好" for msg in pion.messages
            ))
        assert set(connections) == {
            ("127.0.0.1", urlsplit(url).port) for url in (model.base_url, pion.api_root)
        }

async def test_registering_tools_makes_no_connections(home, connections):
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        runtime = build_runtime(home)
        try:
            assert set(runtime.registry.names()) == {
                "terminal", "process_manage", "read_file", "write_file", "patch", "search_files",
                "web_search", "web_extract", "todo_list", "clarify", "vision_analyze", "send_message",
                "memory", "skills_list", "skill_view", "skill_manage", "session_search",
                "cronjob", "delegate_task", "execute_code", "image_generate", "text_to_speech",
                *(f"kanban_{name}" for name in (
                    "show", "list", "create", "comment", "link", "complete", "block",
                    "request_review", "request_changes", "unblock", "assign",
                )),
                *(f"browser_{name}" for name in (
                    "navigate", "snapshot", "click", "type", "scroll", "press", "back",
                    "screenshot", "close",
                )),
            }
            gateway = runtime.build_gateway([])
            await gateway.start()
            await gateway.stop()
            assert model.requests == []
            assert connections == []
        finally:
            await runtime.model.aclose()
            runtime.store.close()



async def test_quiet_start(home, connections):
    home.memories_dir.mkdir(exist_ok=True)
    home.memory_file.write_text("主人的猫叫年糕")
    skill = home.skills_dir / "weekly-report"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: weekly-report\ndescription: 编写周报\n---\n"
    )
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        runtime = build_runtime(home)
        gateway = runtime.build_gateway([])
        try:
            await gateway.start()
            assert runtime._services["memory"].entries("memory") == ["主人的猫叫年糕"]
            assert runtime._services["skills"].get("weekly-report").description == "编写周报"
        finally:
            await gateway.stop()
            await runtime.aclose()
            runtime.store.close()
        assert model.requests == []
    assert connections == []


async def test_disabled_telegram_feishu_channels_make_no_connections_or_sdk_import(home, connections, monkeypatch):
    import builtins
    import sys

    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        assert name.split(".")[0] != "lark_oapi"
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    for channel in ("telegram", "feishu"):
        update_config(home, f"channels.{channel}.enabled", False)
        update_config(home, f"channels.{channel}.api_base", "http://127.0.0.1:1")
    for name in ("TELEGRAM_BOT_TOKEN", "FEISHU_APP_ID", "FEISHU_APP_SECRET"):
        set_secret(home, name, "test-configured-but-disabled")
    sdk_modules = {name for name in sys.modules if name.split(".")[0] == "lark_oapi"}
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        runtime = build_runtime(home)
        channels = build_channels(home, runtime.config, runtime.secrets)
        gateway = runtime.build_gateway(channels)
        try:
            await gateway.start()
            assert channels == []
        finally:
            await gateway.stop()
            await runtime.aclose()
            runtime.store.close()
        assert model.requests == []
    assert connections == []
    assert {name for name in sys.modules if name.split(".")[0] == "lark_oapi"} == sdk_modules
