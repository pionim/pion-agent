import asyncio
import json
import stat
import sys
from contextlib import asynccontextmanager

import pytest
from fakes.channel import FakeChannel
from fakes.model_server import FakeModelServer, reply, tool_calls
from test_plugin_discovery import directory_plugin, package_plugin
from test_run import configure_model
from test_tool_delegate import schemas

from pion_agent.agent import TurnContext
from pion_agent.channels.registry import build_channels
from pion_agent.cli.main import build_runtime
from pion_agent.cli.run_cmd import run_gateway
from pion_agent.config import update_config
from pion_agent.identity import Role
from pion_agent.tools.registry import ToolContext, toolsets_for_turn

TOOL = """
from pion_agent.plugins.api import Tool
async def hello(args, ctx):
    return {"message": "插件结果"}
tool = Tool("hello", "terminal", "Say hello.", {"type": "object"}, hello)
"""

CHANNEL = """
from fakes.channel import FakeChannel
def register(ctx):
    ctx.register_channel("echo", lambda home, config, secrets: Echo("echo"))
"""


@pytest.fixture(autouse=True)
def clean_plugins():
    yield
    for name in tuple(sys.modules):
        if name.startswith(("pion_plugin_", "pion_test_fixture_plugin")):
            sys.modules.pop(name, None)


def write_plugin(home, name="hello", source=None, *, provides=None, env=()):
    path = directory_plugin(
        home, name, provides={"tools": ["hello"]} if provides is None else provides,
        requires={"env": list(env)},
    )
    (path / "plugin.py").write_text(
        TOOL + "\ndef register(ctx): ctx.register_tool(tool)\n" if source is None else source,
    )
    return path


@asynccontextmanager
async def runtime_for(home, monkeypatch, names, *, model=False, channel=None):
    update_config(home, "plugins.enabled", names)
    async with FakeModelServer() as server:
        if model:
            configure_model(home, server.base_url)
        runtime = build_runtime(home)
        gateway = None
        try:
            if channel is not None:
                gateway = runtime.build_gateway([channel])
                await gateway.start()
            yield runtime, server, gateway
        finally:
            if gateway is not None:
                await gateway.stop()
            await runtime.aclose()
            runtime.store.close()


def approve(runtime, channel="fake", user="u1", *, owner=True):
    code = runtime.identity.request_code(channel, user, user, "c1")
    runtime.identity.approve(channel, code, owner=owner)


async def test_enabled_plugin_registers_tool(home, monkeypatch):
    write_plugin(home)
    channel = FakeChannel()
    async with runtime_for(home, monkeypatch, ["hello"], model=True, channel=channel) as (
        runtime, server, gateway,
    ):
        assert runtime.registry.get("hello").toolset == "plugin:hello"
        approve(runtime)
        server.script(tool_calls(("hello", "{}")), reply("收到"))
        await channel.inject("问候")
        await gateway.wait_idle()
        assert "hello" in schemas(server.requests[0])
        assert "插件结果" in server.requests[1]["messages"][-1]["content"]


def test_disabled_plugin_is_not_imported(home):
    marker = home.root / "imported"
    write_plugin(home, source=f"from pathlib import Path\nPath({str(marker)!r}).touch()")
    # 独立解释器避免受同一 pytest 进程中其他加载测试的影响。
    import subprocess

    result = subprocess.run([sys.executable, "-c", f"""
from pathlib import Path
import sys
from pion_agent.cli.main import build_runtime
from pion_agent.paths import Home
runtime = build_runtime(Home(Path({str(home.root)!r}), "default"))
assert runtime.plugins == []
assert not any(name.startswith("pion_plugin_") for name in sys.modules)
assert "pion_agent.plugins.loader" not in sys.modules
"""], check=False, capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert not marker.exists()


async def test_relative_import_inside_plugin(home, monkeypatch):
    path = write_plugin(home, source=TOOL + """
from .helper import value
def register(ctx):
    assert value == 42
    ctx.register_tool(tool)
""")
    (path / "helper.py").write_text("value = 42")
    async with runtime_for(home, monkeypatch, ["hello"]) as (runtime, _, _):
        assert runtime.plugins[0].ok
        assert "pion_plugin_hello.helper" in sys.modules


async def test_plugin_sees_only_declared_env_and_own_config(home, monkeypatch):
    home.env_file.write_text("HELLO_TOKEN=token\nOTHER_TOKEN=other\n")
    update_config(home, "plugins.config", {"hello": {"nested": {"values": [1]}}, "other": {"x": 2}})
    path = write_plugin(home, provides={}, env=["HELLO_TOKEN"], source="""
def register(ctx):
    assert ctx.name == "hello"
    assert dict(ctx.secrets) == {"HELLO_TOKEN": "token"}
    assert set(ctx.config) == {"nested"}
    assert tuple(ctx.config["nested"]["values"]) == (1,)
    for mapping in (ctx.config, ctx.config["nested"], ctx.secrets):
        try:
            mapping["unexpected"] = True
        except TypeError:
            pass
        else:
            raise AssertionError("mutable mapping")
    assert ctx.data_dir.is_dir()
""")
    assert not (path / "data").exists()
    async with runtime_for(home, monkeypatch, ["hello"]) as (runtime, _, _):
        assert runtime.plugins[0].ok, runtime.plugins[0].problem
        assert stat.S_IMODE((path / "data").stat().st_mode) == 0o700


@pytest.mark.parametrize(("kind", "statement", "symbol"), [
    ("工具", 'ctx.register_tool(replace(tool, name="unknown_tool"))', "unknown_tool"),
    ("命令", 'ctx.register_command("unknown_command", "问候", hello)', "unknown_command"),
    ("渠道", 'ctx.register_channel("unknown_channel", lambda *args: None)', "unknown_channel"),
    ("钩子", 'ctx.register_hook("pre_send", lambda event: None)', "pre_send"),
])
async def test_undeclared_registration_fails_whole_plugin(
    home, monkeypatch, kind, statement, symbol,
):
    write_plugin(home, source=TOOL + f"""
from dataclasses import replace
def register(ctx):
    ctx.register_tool(tool)
    try:
        {statement}
    except ValueError:
        pass
""")
    async with runtime_for(home, monkeypatch, ["hello"]) as (runtime, _, _):
        result, = runtime.plugins
        assert not result.ok and kind in result.problem and symbol in result.problem
        assert runtime.registry.get("hello") is None


async def test_name_collisions(home, monkeypatch):
    write_plugin(home, "builtin", TOOL + """
from dataclasses import replace
def register(ctx):
    ctx.register_tool(replace(tool, name="terminal"))
""")
    for name in ("alpha", "zeta"):
        write_plugin(home, name, """
async def greet(ctx): return ctx.name
def register(ctx): ctx.register_command("greet", "问候", greet)
""", provides={"commands": ["greet"]})
    channel = FakeChannel()
    async with runtime_for(home, monkeypatch, ["zeta", "builtin", "alpha"], model=True,
                           channel=channel) as (runtime, _, _):
        first, builtin, last = runtime.plugins
        assert first.name == "alpha" and first.ok and first.commands == ("greet",)
        assert not builtin.ok and "terminal" in builtin.problem
        assert runtime.registry.get("terminal").toolset == "terminal"
        assert not last.ok and "greet" in last.problem and "重复" in last.problem
        approve(runtime)
        await channel.inject("/greet")
        assert channel.sent == [("c1", "greet")]
        assert channel.commands[-1].description == "问候（插件：alpha）"


@pytest.mark.parametrize(("source", "problem"), [
    ('raise RuntimeError("private-value")', "RuntimeError"),
    ('def register(ctx): raise ValueError(ctx.secrets["HELLO_TOKEN"])', "ValueError"),
    ("async def register(ctx): pass", "协程"),
    ("value = 1", "register"),
    ("def register(ctx):\n    import time\n    time.sleep(60)", "超时"),
])
async def test_broken_plugins_do_not_stop_startup(home, monkeypatch, source, problem):
    from pion_agent.plugins import loader

    monkeypatch.setattr(loader, "_REGISTER_TIMEOUT", 0.2)
    home.env_file.write_text("HELLO_TOKEN=private-value\n")
    write_plugin(home, "broken", source, provides={}, env=["HELLO_TOKEN"])
    write_plugin(home)
    async with runtime_for(home, monkeypatch, ["broken", "hello"]) as (runtime, _, _):
        bad, good = runtime.plugins
        assert good.ok and runtime.registry.get("hello") is not None
        assert not bad.ok and problem in bad.problem
        assert "Traceback" not in bad.problem and "private-value" not in bad.problem


async def test_toolset_is_forced(home, monkeypatch):
    write_plugin(home)
    async with runtime_for(home, monkeypatch, ["hello"]) as (runtime, _, _):
        assert runtime.registry.get("hello").toolset == "plugin:hello"


async def test_plugin_tool_permissions(home, monkeypatch):
    write_plugin(home)
    channel = FakeChannel()
    async with runtime_for(home, monkeypatch, ["hello"], model=True, channel=channel) as (
        runtime, server, gateway,
    ):
        approve(runtime, user="restricted", owner=False)
        server.script(reply("一"), reply("二"), reply("子代理"))
        await channel.inject("受限", user_id="restricted")
        await gateway.wait_idle()
        assert "hello" not in schemas(server.requests[-1])
        update_config(home, "tools.restricted", ["plugin:hello"])
        await runtime.reload()
        await channel.inject("允许", user_id="restricted", chat_id="c2")
        await gateway.wait_idle()
        assert "hello" in schemas(server.requests[-1])
        owner_turn = TurnContext("local:dm:local", "local", "local", Role.OWNER, "主人")
        ctx = ToolContext(
            owner_turn, 1, home, runtime.config, runtime.secrets, asyncio.Event(), runtime._services,
        )
        allowed = toolsets_for_turn(owner_turn, runtime.config, runtime.registry)
        result = await runtime.registry.dispatch(
            "delegate_task", json.dumps({"goal": "子代理", "toolsets": ["plugin:hello"]}),
            ctx, allowed,
        )
        assert json.loads(result)["results"][0]["summary"] == "子代理"
        assert "hello" in schemas(server.requests[-1])
        result = await runtime.registry.dispatch(
            "execute_code", json.dumps({
                "code": "import pion_tools\nprint(hasattr(pion_tools, 'hello'))",
            }), ctx, allowed,
        )
        assert json.loads(result)["output"].strip() == "False"


async def test_plugin_hook_receives_events(home, monkeypatch):
    write_plugin(home, provides={"hooks": ["turn_end"]}, source="""
def register(ctx):
    def done(event):
        (ctx.data_dir / "turn").write_text(event.text)
    ctx.register_hook("turn_end", done)
""")
    channel = FakeChannel()
    async with runtime_for(home, monkeypatch, ["hello"], model=True, channel=channel) as (
        runtime, server, gateway,
    ):
        approve(runtime)
        server.script(reply("轮次结束"))
        await channel.inject("开始")
        await gateway.wait_idle()
        assert (home.plugins_dir / "hello" / "data" / "turn").read_text() == "轮次结束"


async def test_plugin_hook_can_deny_tool(home, monkeypatch):
    write_plugin(home, provides={"tools": ["hello"], "hooks": ["pre_tool_call"]},
                 source=TOOL + """
from pion_agent.plugins.api import Deny
def register(ctx):
    ctx.register_tool(tool)
    ctx.register_hook("pre_tool_call", lambda event: Deny("插件拒绝"))
""")
    channel = FakeChannel()
    async with runtime_for(home, monkeypatch, ["hello"], model=True, channel=channel) as (
        runtime, server, gateway,
    ):
        approve(runtime)
        server.script(tool_calls(("hello", "{}")), reply("收到"))
        await channel.inject("问候")
        await gateway.wait_idle()
        result = server.requests[1]["messages"][-1]["content"]
        assert "插件拒绝" in result and "插件结果" not in result


async def test_declared_but_unregistered_is_warning(home, monkeypatch, caplog):
    write_plugin(home, source="def register(ctx): pass")
    async with runtime_for(home, monkeypatch, ["hello"]) as (runtime, _, _):
        assert runtime.plugins[0].ok and runtime.plugins[0].tools == ()
        assert any("hello" in record.message and "未登记" in record.message
                   for record in caplog.records)


async def test_plugin_env_excluded_from_child_processes(home, monkeypatch):
    write_plugin(home, env=["HELLO_TOKEN"])
    monkeypatch.setenv("HELLO_TOKEN", "private-value")
    async with runtime_for(home, monkeypatch, ["hello"]) as (runtime, _, _):
        assert runtime._services["plugin_env"] == {"HELLO_TOKEN"}
        turn = TurnContext("local:dm:local", "local", "local", Role.OWNER, "主人")
        ctx = ToolContext(turn, 1, home, runtime.config, runtime.secrets, asyncio.Event(),
                          runtime._services)
        allowed = toolsets_for_turn(turn, runtime.config, runtime.registry)
        output = await runtime.registry.dispatch("terminal", '{"command":"env"}', ctx, allowed)
        assert json.loads(output)["exit_code"] == 0
        assert "HELLO_TOKEN=" not in json.loads(output)["output"]
        output = await runtime.registry.dispatch("execute_code", json.dumps({
            "code": "import os\nprint('HELLO_TOKEN' in os.environ)",
        }), ctx, allowed)
        assert json.loads(output)["output"].strip() == "False"


@pytest.mark.parametrize("change", ["permissions", "symlink", "shadow"])
async def test_unsafe_plugin_dir_not_loaded(home, tmp_path, monkeypatch, change):
    marker = tmp_path / "executed"
    source = f"from pathlib import Path\nPath({str(marker)!r}).touch()\ndef register(ctx): pass"
    path = write_plugin(home, source=source)
    update_config(home, "plugins.enabled", ["hello"])
    entry = path / "plugin.py"
    expected = "写"
    if change == "permissions":
        entry.chmod(0o606)
    elif change == "symlink":
        outside = tmp_path / "outside.py"
        outside.write_text(source)
        entry.unlink()
        entry.symlink_to(outside)
        expected = "目录外"
    else:
        monkeypatch.syspath_prepend(str(tmp_path))
        module, package_marker = package_plugin(tmp_path, "hello")
        (tmp_path / module / "entry.py").write_text(source)
        entry.chmod(0o606)
    runtime = build_runtime(home)
    try:
        result, = runtime.plugins
        assert not result.ok and expected in result.problem and not marker.exists()
        if change == "shadow":
            assert not package_marker.exists()
    finally:
        await runtime.aclose()
        runtime.store.close()


async def test_plugin_channel_registered_and_built(home, monkeypatch):
    write_plugin(home, provides={"channels": ["echo"]}, source=CHANNEL + "Echo = FakeChannel\n")
    async with runtime_for(home, monkeypatch, ["hello"], model=True) as (runtime, server, _):
        channels = build_channels(home, runtime.config, runtime.secrets)
        echo, = channels
        assert echo.name == "echo"
        gateway = runtime.build_gateway(channels)
        await gateway.start()
        try:
            await echo.inject("你好")
            assert "配对码" in echo.sent[-1][1] and not server.requests
            code = runtime.identity.pending("echo")[0].code
            runtime.identity.approve("echo", code, owner=True)
            server.script(reply("渠道回答"))
            await echo.inject("再问一次")
            await gateway.wait_idle()
            assert echo.streams[-1].text == "渠道回答"
        finally:
            await gateway.stop()


async def test_plugin_channel_start_failure_is_isolated(home, monkeypatch, capsys, caplog):
    write_plugin(home, provides={"channels": ["echo", "good"]}, source=CHANNEL + """
class Echo(FakeChannel):
    async def start(self, handler):
        raise RuntimeError("private-value")

    async def wait_closed(self):
        raise AssertionError("失败的渠道不应继续等待关闭")

class Good(FakeChannel):
    async def start(self, handler):
        await super().start(handler)
        self.marker.touch()

def register(ctx):
    def good(*args):
        channel = Good("good")
        channel.marker = ctx.data_dir / "started"
        return channel
    ctx.register_channel("echo", lambda *args: Echo("echo"))
    ctx.register_channel("good", good)
""")
    async with runtime_for(home, monkeypatch, ["hello"], model=True) as (runtime, _, _):
        stop = asyncio.Event()
        stop.set()
        assert await run_gateway(runtime, stop=stop) == 0
        output = capsys.readouterr().out
        assert "渠道 echo 启动失败" in output and "网关已启动：good" in output
        assert "private-value" not in output + caplog.text
        assert (home.plugins_dir / "hello" / "data" / "started").is_file()


async def test_package_plugin_loads_via_entry_point(home, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    module, marker = package_plugin(tmp_path, "package", provides={"tools": ["hello"]})
    (tmp_path / module / "entry.py").write_text(TOOL + """
def register(ctx):
    ctx.register_tool(tool)
""")
    async with runtime_for(home, monkeypatch, ["package"]) as (runtime, _, _):
        assert runtime.plugins[0].ok and marker.exists()
        assert runtime.registry.get("hello").toolset == "plugin:package"


async def test_package_plugin_rejects_shadowed_import(home, tmp_path, monkeypatch):
    distribution = tmp_path / "distribution"
    distribution.mkdir()
    module, marker = package_plugin(distribution, "package", provides={"tools": ["hello"]})
    (distribution / module / "entry.py").write_text(TOOL + """
def register(ctx):
    ctx.register_tool(tool)
""")
    shadow = tmp_path / "shadow"
    (shadow / module).mkdir(parents=True)
    shadow_marker = tmp_path / "shadow-executed"
    (shadow / module / "__init__.py").write_text(
        f"from pathlib import Path\nPath({str(shadow_marker)!r}).touch()\n",
    )
    (shadow / module / "entry.py").write_text("def register(ctx): pass")
    monkeypatch.syspath_prepend(str(distribution))
    monkeypatch.syspath_prepend(str(shadow))
    async with runtime_for(home, monkeypatch, ["package"]) as (runtime, _, _):
        assert not runtime.plugins[0].ok and "来源" in runtime.plugins[0].problem
        assert not marker.exists() and not shadow_marker.exists()


async def test_publication_failure_rolls_back_prior_registrations(home, monkeypatch):
    write_plugin(home, "alpha", """
def register(ctx):
    ctx.register_channel("echo", lambda *args: None)
""", provides={"channels": ["echo"]})
    write_plugin(home, "broken", TOOL + """
async def command(ctx): return "不应生效"
def register(ctx):
    ctx.register_tool(tool)
    ctx.register_command("hello", "问候", command)
    ctx.register_channel("temporary", lambda *args: None)
    ctx.register_channel("echo", lambda *args: None)
    ctx.register_hook("pre_send", lambda event: "不应生效")
""", provides={"tools": ["hello"], "commands": ["hello"], "channels": ["temporary", "echo"],
               "hooks": ["pre_send"]})
    write_plugin(home, "zeta", """
from fakes.channel import FakeChannel
def register(ctx):
    ctx.register_channel("temporary", lambda *args: FakeChannel("temporary"))
""", provides={"channels": ["temporary"]})
    async with runtime_for(home, monkeypatch, ["broken", "zeta", "alpha"], model=True,
                           channel=FakeChannel()) as (runtime, _, gateway):
        first, failed, last = runtime.plugins
        assert first.ok and last.ok and not failed.ok
        assert "echo" in failed.problem
        assert runtime.registry.get("hello") is None and gateway._commands.get("hello") is None
        assert [channel.name for channel in build_channels(home, runtime.config, runtime.secrets)] == [
            "temporary",
        ]
        await gateway.send_text("fake", "c1", "正常")
        assert gateway.channel("fake").sent == [("c1", "正常")]


async def test_plugin_channels_survive_reload_without_importing_new_plugins(home, monkeypatch):
    write_plugin(home, provides={"channels": ["echo"]}, source=CHANNEL + "Echo = FakeChannel\n")
    marker = home.root / "imported"
    write_plugin(home, "another", f"from pathlib import Path\nPath({str(marker)!r}).touch()")
    async with runtime_for(home, monkeypatch, ["hello"], model=True) as (runtime, _, _):
        update_config(home, "plugins.enabled", ["another"])
        await runtime.reload()
        assert [channel.name for channel in build_channels(home, runtime.config, runtime.secrets)] == [
            "echo",
        ]
        assert not marker.exists()


@pytest.mark.parametrize("new_name", ["terminal", "undeclared"])
async def test_tool_cannot_be_renamed_after_staging(home, monkeypatch, new_name):
    write_plugin(home, source=TOOL + f"""
def register(ctx):
    ctx.register_tool(tool)
    object.__setattr__(tool, "name", {new_name!r})
""")
    async with runtime_for(home, monkeypatch, ["hello"]) as (runtime, _, _):
        result, = runtime.plugins
        assert not result.ok and new_name in result.problem
        assert runtime.registry.get("hello") is None
        assert runtime.registry.get("undeclared") is None
        assert runtime.registry.get("terminal").toolset == "terminal"
