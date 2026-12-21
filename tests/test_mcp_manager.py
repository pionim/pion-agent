import asyncio
import builtins
import json
import logging
import os
import re
import stat
import sys
from dataclasses import replace
from pathlib import Path
from time import monotonic

import pytest
import test_agent
from fakes.model_server import reply, tool_calls
from fakes.subprocesses import SUBPROCESS_TIMEOUT
from test_agent import CTX, RecordingSink

from pion_agent.agent import Agent
from pion_agent.config import ProviderConfig, load_config
from pion_agent.identity import Role
from pion_agent.mcp import manager as implementation
from pion_agent.mcp.config import parse_mcp_servers
from pion_agent.mcp.manager import McpManager, probe
from pion_agent.tools.registry import ToolContext, ToolRegistry, toolsets_for_turn
from pion_agent.tools.terminal import filtered_environment

FAKE = Path(__file__).parent / "fakes" / "mcp_server.py"
ALLOWED = frozenset({"mcp:fake", "mcp:good", "mcp:other", "mcp:third"})
SECRETS = {"MODEL_KEY": "model-secret", "API_KEY": "private-mcp-value"}
session = test_agent.session


def stdio(name="fake", *options, **settings):
    return parse_mcp_servers({name: {
        "command": sys.executable, "args": [str(FAKE), *options], **settings,
    }})[name]


class Harness:
    def __init__(self, home):
        self.registry = ToolRegistry()
        config = replace(load_config(home), providers={
            "fake": ProviderConfig("测试模型", "http://127.0.0.1", "MODEL_KEY", {}),
        })
        self.ctx = ToolContext(CTX, 1, home, config, SECRETS, asyncio.Event(), {})
        self.options = {
            "home": home, "secrets": SECRETS, "child_env": lambda: filtered_environment(self.ctx),
        }
        self.manager = McpManager(registry=self.registry, **self.options)

    async def start(self, *entries):
        await self.manager.apply({entry.name: entry for entry in entries})
        await self.manager.wait_ready(SUBPROCESS_TIMEOUT)
        return {item.name: item for item in self.manager.status()}

    async def call(self, tool, server="fake", **arguments):
        return await self.registry.dispatch(
            f"mcp__{server}__{tool}", json.dumps(arguments), self.ctx, ALLOWED,
        )

    async def pid(self, name="fake"):
        return int(await self.call("pid", name))


@pytest.fixture
async def system(home, monkeypatch):
    monkeypatch.setattr(implementation, "_TERMINATE_TIMEOUT", 0.3)
    harness = Harness(home)
    try:
        yield harness
    finally:
        await harness.manager.close()


def assert_gone(pid):
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_stdio_server_tools_registered_and_callable(system):
    status = await system.start(stdio())
    assert status["fake"].state == "connected"
    tool = system.registry.get("mcp__fake__echo")
    assert tool.toolset == "mcp:fake"
    assert len(tool.description) == 1024
    assert tool.parameters["properties"] == {"text": {"type": "string"}}
    assert await system.call("echo", text="你好") == "你好"
    assert await system.call("add", a=2, b=3) == "5"
    assert json.loads(await system.call("structured")) == {"count": 2}
    for turn in (replace(CTX, role=Role.RESTRICTED), replace(CTX, chat_kind="group")):
        assert "mcp:fake" not in toolsets_for_turn(turn, system.ctx.config, system.registry)
    assert not system.registry.unregister("no_such_tool")


async def test_http_server(system, caplog):
    from fakes.mcp_server import http_server

    header = f"Bearer {SECRETS['API_KEY']}".encode()
    caplog.set_level(logging.DEBUG)
    async with http_server(required_header=header) as (url, seen):
        config = parse_mcp_servers({"fake": {
            "url": url + "?private=some-query-value",
            "headers": {"Authorization": "Bearer ${API_KEY}"},
        }})["fake"]
        assert (await system.start(config))["fake"].state == "connected"
        assert await system.call("echo", text="HTTP 回显") == "HTTP 回显"
        await system.manager.close()
        assert any(method == "DELETE" for method, _ in seen)
        assert all(value == header for _, value in seen)

    assert SECRETS["API_KEY"] not in caplog.text
    assert "some-query-value" not in caplog.text


async def test_include_exclude_filter(system, caplog):
    await system.start(stdio(tools={"include": ["echo", "add", "missing"], "exclude": ["add"]}))
    assert system.registry.names() == ["mcp__fake__echo"]
    assert sum("missing" in record.message for record in caplog.records) == 1


async def test_tool_error_timeout_and_big_result(system):
    await system.start(stdio(timeout=0.3))
    assert "假服务器工具失败" in json.loads(await system.call("fail"))["error"]
    started = monotonic()
    assert "超时" in json.loads(await system.call("slow", seconds=5))["error"]
    assert monotonic() - started < 1
    assert await system.call("echo", text="still here") == "still here"
    result = await system.call("big", size=300000)
    assert result.startswith("x" * 100_000)
    assert result.endswith("[result truncated: 300000 chars total]")


async def test_non_text_content_placeholder(system):
    await system.start(stdio())
    assert await system.call("image") == "[image: image/png, 8 bytes]"


async def test_weird_and_colliding_tool_names(system):
    await system.start(stdio("fake", "--weird"))
    names = system.registry.names()
    assert len(set(names)) == 3
    assert all(re.fullmatch(r"[A-Za-z0-9_]{1,64}", name) for name in names)
    results = {await system.registry.dispatch(name, "{}", system.ctx, ALLOWED) for name in names}
    assert results == {"get.item/v2", "a.b", "a_b"}


async def test_too_many_tools_capped(system, caplog):
    await system.start(stdio("fake", "--many"))
    assert len(system.registry.names()) == 200
    assert "200" in caplog.text


async def assert_isolated(system, config, states):
    async with asyncio.timeout(0.2):
        await system.manager.apply({"fake": config, "good": stdio("good")})
    await system.manager.wait_ready(SUBPROCESS_TIMEOUT)
    status = {item.name: item for item in system.manager.status()}
    assert status["fake"].state in states
    assert re.search(r"[\u4e00-\u9fff]", status["fake"].detail)
    assert status["good"].state == "connected"
    assert await system.call("echo", "good", text="正常") == "正常"


async def test_server_exits_immediately(system):
    await assert_isolated(system, stdio("fake", "--exit"), {"failed"})


async def test_handshake_hangs(system):
    await assert_isolated(system, stdio("fake", "--hang", connect_timeout=0.3), {"failed"})


async def test_garbage_on_stdout(system):
    await assert_isolated(system, stdio("fake", "--garbage"), {"failed", "connected"})
    if system.registry.get("mcp__fake__echo"):
        assert await system.call("echo", text="正常") == "正常"


async def test_disconnect_unregisters_and_reconnects(system, monkeypatch):
    monkeypatch.setattr(implementation, "_RECONNECT_INITIAL", 0.08)
    await system.start(stdio())
    old_pid = await system.pid()
    old_tool = system.registry.get("mcp__fake__echo")
    assert json.loads(await system.call("die")) == {"error": "MCP server fake is not connected"}
    assert system.registry.names() == []
    assert await old_tool.handler({"text": "hello"}, system.ctx) == {
        "error": "MCP server fake is not connected",
    }

    async with asyncio.timeout(SUBPROCESS_TIMEOUT):
        while system.registry.get(old_tool.name) is None:
            await asyncio.sleep(0.01)
    assert await system.pid() != old_pid
    assert await system.call("echo", text="重连") == "重连"


async def test_apply_reconciles(system):
    await system.start(stdio(), stdio("other"))
    fake_pid, other_pid = await system.pid(), await system.pid("other")
    changed = stdio("other", "--stderr", "乙已更改")
    third = stdio("third")
    await system.start(changed, third)
    assert not any(name.startswith("mcp__fake__") for name in system.registry.names())
    assert_gone(fake_pid)
    assert_gone(other_pid)
    new_other_pid, third_pid = await system.pid("other"), await system.pid("third")
    await system.start(changed, third)
    assert await system.pid("other") == new_other_pid
    assert await system.pid("third") == third_pid


async def test_reload_allows_started_tool_to_finish(system, home):
    await system.start(stdio())
    call = asyncio.create_task(system.call("slow", seconds=0.3))
    try:
        path = home.logs_dir / "mcp-fake.log"
        async with asyncio.timeout(2):
            while "慢工具已开始" not in path.read_text():
                await asyncio.sleep(0.01)
        await system.manager.apply({})
        assert system.registry.names() == []
        assert await call == "finished"
        await system.manager.wait_ready(1)
    finally:
        await asyncio.gather(call, return_exceptions=True)


async def test_disabled_server_not_started(system, tmp_path):
    marker = tmp_path / "should-not-start"
    status = await system.start(stdio("fake", "--pid-file", str(marker), enabled=False))
    assert status["fake"].state == "disabled"
    assert status["fake"].tools == ()
    assert system.registry.names() == []
    await system.manager.close()
    assert not marker.exists()


async def test_child_env_and_secret_hygiene(system, monkeypatch, caplog, capfd):
    monkeypatch.setenv("MODEL_KEY", SECRETS["MODEL_KEY"])
    caplog.set_level(logging.DEBUG)
    await system.start(stdio(env={"API_TOKEN": "${API_KEY}"}))
    assert await system.call("env", name="MODEL_KEY") == ""
    assert await system.call("env", name="API_TOKEN") == SECRETS["API_KEY"]
    captured = capfd.readouterr()
    for text in (repr(system.manager.status()), caplog.text, captured.out, captured.err):
        assert all(value not in text for value in SECRETS.values())


async def test_close_terminates_children(system):
    await system.start(stdio(), stdio("other", "--ignore-term"))
    pids = [await system.pid(), await system.pid("other")]
    started = monotonic()
    async with asyncio.timeout(2):
        await system.manager.close()
    assert 0.25 <= monotonic() - started < 2
    assert system.registry.names() == []
    for pid in pids:
        assert_gone(pid)


async def test_sdk_missing(system, monkeypatch):
    original_import = builtins.__import__
    for name in list(sys.modules):
        if name == "mcp" or name.startswith("mcp."):
            monkeypatch.delitem(sys.modules, name)

    attempted = []

    def without_mcp(name, *args, **kwargs):
        if name == "mcp" or name.startswith("mcp."):
            attempted.append(name)
            raise ModuleNotFoundError("MCP SDK 缺失", name="mcp")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_mcp)
    assert await system.start() == {}
    assert not attempted
    assert not any(name == "mcp" or name.startswith("mcp.") for name in sys.modules)
    status = await system.start(stdio())
    assert attempted
    assert status["fake"].state == "failed"
    assert "pip install 'pion-agent[mcp]'" in status["fake"].detail


async def test_stderr_goes_to_log_file(system, home):
    await system.start(stdio("fake", "--stderr", "来自假服务器"))
    await system.manager.close()
    path = home.logs_dir / "mcp-fake.log"
    assert "来自假服务器" in path.read_text()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(home.logs_dir.stat().st_mode) == 0o700


async def test_stderr_is_bounded_and_redacted(system, home):
    await system.start(stdio(
        "fake", "--stderr-size", "1100000", "--stderr", SECRETS["API_KEY"],
        env={"API_TOKEN": "${API_KEY}"},
    ))
    await system.manager.close()
    path = home.logs_dir / "mcp-fake.log"
    assert 0 < path.stat().st_size <= 1024 * 1024
    assert "日志末尾" in path.read_text()
    assert "***" in path.read_text()
    assert SECRETS["API_KEY"] not in path.read_text()


async def test_probe(system, tmp_path):
    for flag, state in (((), "connected"), (("--exit",), "failed")):
        marker = tmp_path / state
        config = stdio("fake", "--pid-file", str(marker), *flag)
        status = await probe(config, **system.options)
        assert status.state == state
        if flag:
            assert status.detail and status.tools == ()
        else:
            assert "mcp__fake__echo" in status.tools
        assert_gone(int(marker.read_text()))
    assert system.registry.names() == []


class TimingSink(RecordingSink):
    def __init__(self):
        super().__init__()
        self.starts = []
        self.ends = []

    async def on_tool_start(self, call_id, name, arguments):
        self.starts.append(monotonic())

    async def on_tool_end(self, call_id, name, ok, seconds):
        assert ok
        self.ends.append(monotonic())


async def test_readonly_hint_enables_parallel(system, session, home):
    _, model_server, store, config, model = session
    await system.start(stdio())
    assert system.registry.get("mcp__fake__slow").read_only
    assert not system.registry.get("mcp__fake__die").read_only
    call = ("mcp__fake__slow", '{"seconds":0.3}')
    model_server.script(tool_calls(call, call), reply("完成"))
    agent = Agent(home, config, store, model, registry=system.registry)
    sink = TimingSink()
    result = await agent.run_turn(CTX, "请并行调用", sink, asyncio.Event())
    assert result.text == "完成"
    assert len(sink.starts) == len(sink.ends) == 2
    assert max(sink.starts) < min(sink.ends)
    assert max(sink.ends) - min(sink.starts) < 0.5
    assert [m["content"] for m in model_server.requests[-1]["messages"]
            if m["role"] == "tool"] == ["finished", "finished"]
