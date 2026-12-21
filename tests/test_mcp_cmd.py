import asyncio
import os
import sys
from pathlib import Path

import pytest
import yaml
from fakes.model_server import FakeModelServer, reply, tool_calls
from test_run import configure_model, running, wait_until

from pion_agent.cli import chat_cmd
from pion_agent.cli.main import build_runtime, main
from pion_agent.config import load_config, update_config
from pion_agent.console.transport import SocketBackend
from pion_agent.mcp import manager as mcp_manager
from pion_agent.paths import Home
from pion_agent.tools.registry import ToolRegistry

FAKE = Path(__file__).resolve().parent / "fakes" / "mcp_server.py"
OFFLINE = "网关未运行，用 mcp test 检查连通性"
ECHO = "mcp__fake__echo"


def stdio(*options):
    return {"command": sys.executable, "args": [str(FAKE), *options]}


def add_stdio(name="fake", *options):
    return ["add", name, "--command", sys.executable, "--arg", str(FAKE),
            *(f"--arg={option}" for option in options)]


@pytest.fixture(autouse=True)
def cli_home(home, monkeypatch):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    monkeypatch.delenv("PION_AGENT_PROFILE", raising=False)


def cli(*args):
    return main(["mcp", *args])


def test_add_stdio_and_http_then_list(home, capsys):
    assert cli("add", "local", "--command", "fake-bin", "--arg", "a",
               "--env", "KEY=local-value") == 0
    url = "http://127.0.0.1/mcp?token=private-query"
    assert cli("add", "remote", "--url", url, "--transport", "sse",
               "--header", "Authorization=remote-value") == 0
    raw = yaml.safe_load(home.config_file.read_text())["mcp_servers"]
    assert raw == {
        "local": {"command": "fake-bin", "args": ["a"], "env": {"KEY": "local-value"}},
        "remote": {"url": url, "transport": "sse", "headers": {"Authorization": "remote-value"}},
    }
    capsys.readouterr()
    assert cli("list") == 0
    output = capsys.readouterr().out
    assert any(all(word in line for word in ("local", "stdio", "已启用", "fake-bin", "KEY"))
               for line in output.splitlines())
    assert any(all(word in line for word in ("remote", "sse", "已启用",
                                             "http://127.0.0.1/mcp", "Authorization"))
               for line in output.splitlines())
    assert all(value not in output for value in ("private-query", "local-value", "remote-value"))


def test_add_rejects_duplicates_and_bad_input(home):
    assert cli("add", "exists", "--command", "program") == 0
    before = home.config_file.read_bytes()
    for args in (
        ["exists", "--command", "another"],
        ["both", "--command", "program", "--url", "http://127.0.0.1"],
        ["neither"],
        ["env", "--command", "program", "--env", "PRIVATE_VALUE"],
        ["bad name", "--command", "program"],
    ):
        assert cli("add", *args) == 1
        assert home.config_file.read_bytes() == before


def test_add_warns_about_inline_secret(home, capsys):
    inline = "Bearer abcdefghijklmnopqrstuvwxyz"
    placeholder = "Bearer ${KEY}"
    for name, value in (("inline", inline), ("reference", placeholder)):
        assert cli("add", name, "--url", "http://127.0.0.1",
                   "--header", f"Authorization={value}") == 0
        output = capsys.readouterr().out
        assert (".env" in output and "${变量名}" in output) == (name == "inline")
        assert value not in output
        assert load_config(home).mcp_servers[name].headers == {"Authorization": value}


def test_remove_enable_disable(home, capsys):
    assert cli("add", "fake", "--command", "program") == 0
    for action, enabled in (("disable", False), ("enable", True)):
        assert cli(action, "fake") == 0
        assert load_config(home).mcp_servers["fake"].enabled is enabled
    assert cli("disable", "fake") == 0
    capsys.readouterr()
    assert cli("list") == 0
    assert "已停用" in capsys.readouterr().out
    assert cli("remove", "fake") == 0
    assert load_config(home).mcp_servers == {}
    for action in ("remove", "enable", "disable", "test"):
        assert cli(action, "fake") == 1


def assert_gone(marker):
    with pytest.raises(ProcessLookupError):
        os.kill(int(marker.read_text()), 0)


def test_test_command(home, capsys):
    good, bad = home.root / "good.pid", home.root / "bad.pid"
    update_config(home, "mcp_servers", {
        "fake": stdio("--pid-file", str(good)),
        "dead": stdio("--pid-file", str(bad), "--exit"),
    })
    assert cli("test", "fake") == 0
    output = capsys.readouterr().out
    assert "已连接" in output and ECHO in output and "mcp__fake__add" in output
    assert_gone(good)
    assert cli("test", "dead") == 1
    output = capsys.readouterr().out
    assert len(output.splitlines()) == 1 and "失败" in output and "无法连接" in output
    assert_gone(bad)


@pytest.fixture
async def gateway_home(home, monkeypatch):
    monkeypatch.chdir(home.root.parent)
    monkeypatch.setattr("tempfile.tempdir", ".")
    home = Home(Path(home.root.name), home.profile)
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        update_config(home, "channels.api", {"enabled": True, "port": 0})
        yield home, model


async def test_list_shows_live_status_when_gateway_running(gateway_home, capsys):
    home, _ = gateway_home
    update_config(home, "mcp_servers", {"fake": stdio()})
    assert await asyncio.to_thread(cli, "list") == 0
    assert OFFLINE in capsys.readouterr().out
    runtime = build_runtime(home)
    async with running(runtime):
        await wait_until(home.console_socket.is_socket)
        await runtime.mcp.wait_ready(3)
        assert "MCP：1 个服务器" in capsys.readouterr().out
        assert await asyncio.to_thread(cli, "list") == 0
        output = capsys.readouterr().out
        assert any("fake" in line and "已连接" in line and "10 个工具" in line
                   for line in output.splitlines())
        assert OFFLINE not in output
        backend = SocketBackend(home.console_socket)
        await backend.connect(ignore_event)
        try:
            assert (await backend.request("status"))["mcp"] == [
                {"name": "fake", "state": "connected", "detail": "已连接", "tools": 10},
            ]
            result = await backend.request("admin", argv=["mcp", "list"])
            assert result["code"] == 0 and result["output"] == output
        finally:
            await backend.close()


async def ignore_event(event):
    pass


def tool_names(request):
    return {tool["function"]["name"] for tool in request["tools"]}


async def test_cli_change_notifies_running_gateway(gateway_home, capsys):
    home, model = gateway_home
    runtime = build_runtime(home)
    async with running(runtime):
        await wait_until(home.console_socket.is_socket)
        backend = SocketBackend(home.console_socket)
        await backend.connect(ignore_event)
        try:
            assert await asyncio.to_thread(cli, *add_stdio()) == 0
            assert "已通知运行中的网关" in capsys.readouterr().out
            await runtime.mcp.wait_ready(3)
            model.script(reply("已添加"), reply("已移除"))
            gateway = runtime._services["gateway"]
            await backend.request("send", text="添加之后")
            await gateway.wait_idle()
            assert ECHO in tool_names(model.requests[-1])
            assert await asyncio.to_thread(cli, "remove", "fake") == 0
            await backend.request("send", text="移除之后")
            await gateway.wait_idle()
            assert ECHO not in tool_names(model.requests[-1])
        finally:
            await backend.close()


async def test_chat_plain_starts_and_stops_mcp(home, monkeypatch, capsys):
    marker = home.root / "plain.pid"
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        update_config(home, "mcp_servers", {"fake": stdio("--pid-file", str(marker))})
        runtime = build_runtime(home)

        async def wait_for_mcp(request, payload):
            assert runtime.mcp is not None
            await runtime.mcp.wait_ready(3)
            return await reply("已连接")(request, payload)

        model.script(wait_for_mcp, tool_calls((ECHO, '{"text":"来自 MCP"}')), reply("完成"))
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd) as piped, os.fdopen(write_fd, "w") as writer:
            writer.write("先确认启动\n调用回显\n")
            writer.close()
            monkeypatch.setattr(sys, "stdin", piped)
            try:
                assert await chat_cmd.run(None, runtime) == 0
            finally:
                await runtime.aclose()
                runtime.store.close()
    assert ECHO in tool_names(model.requests[1])
    assert any(message.get("role") == "tool" and "来自 MCP" in message["content"]
               for message in model.requests[2]["messages"])
    assert "完成" in capsys.readouterr().out
    assert_gone(marker)


def test_test_command_prints_original_registered_and_first_description_line(home, capsys):
    update_config(home, "mcp_servers", {"fake": stdio("--weird")})
    assert cli("test", "fake") == 0
    output = capsys.readouterr().out
    assert "get.item/v2\tmcp__fake__get_item_v2\t查询条目" in output.splitlines()
    assert "说明第二行" not in output


@pytest.fixture
async def two_mcp_urls():
    from fakes.mcp_server import http_server

    async with http_server() as (first_url, _), http_server() as (second_url, _):
        yield first_url, second_url


async def test_registered_names_match_gateway_in_both_connection_orders(
    home, capsys, monkeypatch, two_mcp_urls,
):
    first_url, second_url = two_mcp_urls
    update_config(home, "mcp_servers", {"a-b": {"url": first_url}, "a_b": {"url": second_url}})
    servers = load_config(home).mcp_servers
    selected_tools = mcp_manager._selected_tools

    async def registered_names(first):
        release = asyncio.Event()
        registry = ToolRegistry()
        manager = mcp_manager.McpManager(home, registry, secrets={}, child_env=dict)

        async def ordered_tools(session, config):
            if config.name != first:
                await release.wait()
            return await selected_tools(session, config)

        monkeypatch.setattr(mcp_manager, "_selected_tools", ordered_tools)
        try:
            await manager.apply(servers)
            await wait_until(lambda: any(item.name == first and item.state == "connected"
                                         for item in manager.status()))
            release.set()
            await manager.wait_ready(3)
            return {
                name: {tool for tool in registry.names()
                       if registry.get(tool).toolset == f"mcp:{name}"}
                for name in servers
            }
        finally:
            await manager.close()

    forward = await registered_names("a-b")
    backward = await registered_names("a_b")
    assert forward == backward
    assert forward["a-b"].isdisjoint(forward["a_b"])
    monkeypatch.setattr(mcp_manager, "_selected_tools", selected_tools)
    for name, registered in forward.items():
        assert await asyncio.to_thread(cli, "test", name) == 0
        rows = [line.split("\t") for line in capsys.readouterr().out.splitlines()[1:]]
        assert len(rows) == len(registered) == 10
        assert {row[1] for row in rows} == registered


async def test_disabled_server_probe_predicts_names_after_enable(home, capsys, two_mcp_urls):
    first_url, second_url = two_mcp_urls
    configs = {"a-b": {"url": first_url}, "a_b": {"url": second_url, "enabled": False}}
    update_config(home, "mcp_servers", configs)
    registry = ToolRegistry()
    manager = mcp_manager.McpManager(home, registry, secrets={}, child_env=dict)
    try:
        await manager.apply(load_config(home).mcp_servers)
        await manager.wait_ready(3)
        assert registry.get("mcp__a_b__echo").toolset == "mcp:a-b"
        assert await asyncio.to_thread(cli, "test", "a_b") == 0
        rows = [line.split("\t") for line in capsys.readouterr().out.splitlines()[1:]]
        assert load_config(home).mcp_servers["a_b"].enabled is False

        update_config(home, "mcp_servers", {**configs, "a_b": {"url": second_url}})
        await manager.apply(load_config(home).mcp_servers)
        await manager.wait_ready(3)
        status = {item.name: item for item in manager.status()}
        assert len(rows) == len(status["a_b"].tools) == 10
        assert {row[1] for row in rows} == set(status["a_b"].tools)
        assert set(status["a-b"].tools).isdisjoint(status["a_b"].tools)
        assert registry.get("mcp__a_b__echo") is None
    finally:
        await manager.close()


def test_test_command_filters_env_declared_by_enabled_plugin(home, monkeypatch):
    from test_e2e_plugins_mcp import write_plugin

    entry_marker, leak_marker = home.root / "plugin-import", home.root / "env-leak"
    write_plugin(home, "private", (
        "from pathlib import Path\n"
        f"Path({str(entry_marker)!r}).touch()\n"
        "def register(ctx): pass\n"
    ), "requires: {env: [PRIVATE_SETTING]}\n")
    monkeypatch.setenv("PRIVATE_SETTING", "keep-in-agent")
    update_config(home, "plugins.enabled", ["private"])
    wrapper = home.root / "mcp-wrapper.py"
    wrapper.write_text(
        "import os, runpy\n"
        "from pathlib import Path\n"
        "if 'PRIVATE_SETTING' in os.environ:\n"
        f"    Path({str(leak_marker)!r}).touch()\n"
        f"runpy.run_path({str(FAKE)!r}, run_name='__main__')\n",
        encoding="utf-8",
    )
    update_config(home, "mcp_servers", {"fake": {"command": sys.executable, "args": [str(wrapper)]}})
    assert cli("test", "fake") == 0
    assert not entry_marker.exists()
    assert not leak_marker.exists()
