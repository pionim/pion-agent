import asyncio
import os
import subprocess
import sys
from pathlib import Path

import test_e2e_cron_delegation
from fakes.model_server import reply, tool_calls
from test_e2e_cron_delegation import call, check_reply, send, start, tick, tool_names
from test_mcp_cmd import add_stdio, assert_gone
from test_quiet_start import connections  # noqa: F401
from test_run import wait_until
from test_tools_e2e import after_results, results

from pion_agent.cli.main import main
from pion_agent.config import load_config

rig = test_e2e_cron_delegation.rig
ADD = "mcp__fake__add"


async def cli(*args):
    return await asyncio.to_thread(main, ["--profile", "default", *args])


def write_plugin(home, name, source, declarations=""):
    directory = home.plugins_dir / name
    directory.mkdir()
    (directory / "plugin.yaml").write_text(
        f"name: {name}\nversion: '1.0'\ndescription: 测试插件\napi_version: 1\n"
        + declarations, encoding="utf-8",
    )
    (directory / "plugin.py").write_text(source, encoding="utf-8")


async def install_hello(rig, *, enable=True):
    directory = rig.home.plugins_dir / "hello"
    source = Path(__file__).resolve().parents[1] / "examples/plugins/hello"
    directory.mkdir(mode=0o700)
    for filename in ("plugin.yaml", "plugin.py"):
        target = directory / filename
        target.write_bytes((source / filename).read_bytes())
        target.chmod(0o600)
    if enable:
        assert await cli("plugins", "enable", "hello") == 0
    return directory


async def add_server(rig, name="fake", *options):
    assert await cli("mcp", *add_stdio(name, *options)) == 0


async def ready(runtime, name="fake", state="connected"):
    await runtime.mcp.wait_ready(4)
    statuses = {status.name: status for status in runtime.mcp.status()}
    assert statuses[name].state == state


def expect_value(value):
    def check(values):
        assert values[-1] == value
    return check


def after_hello(text, name):
    async def step(request, payload):
        messages = [message for message in payload["messages"] if message["role"] == "tool"]
        assert messages[-1]["content"] == f"你好，{name}！"
        return await reply(text)(request, payload)
    return step


def use_tool(name, /, **arguments):
    async def step(request, payload):
        assert name in tool_names(payload)
        return await tool_calls(call(name, **arguments))(request, payload)
    return step


async def test_example_plugin_adds_tool_and_command(rig, monkeypatch):
    directory = await install_hello(rig, enable=False)
    log = directory / "data" / "turns.log"
    monkeypatch.delitem(sys.modules, "pion_plugin_hello", raising=False)
    rig.model.script(reply("收到"))
    async with start(rig) as runtime:
        assert "hello" not in {item.name for item in rig.channel.commands}
        await rig.channel.inject("/hello 小明")
        await runtime._services["gateway"].wait_idle()
        assert rig.channel.sent[-1] == ("c1", "未知命令：/hello。输入 /help 查看可用命令。")
        assert rig.model.requests == []
        await check_reply(await send(rig, "检查缺省状态"), "收到")
        assert "hello" not in tool_names(rig.model.requests[-1])
        assert not log.exists()
        assert "pion_plugin_hello" not in sys.modules

    assert await cli("plugins", "enable", "hello") == 0
    assert "pion_plugin_hello" not in sys.modules
    async def reply_with_greeting(request, payload):
        tool_message, = [message for message in payload["messages"] if message["role"] == "tool"]
        return await reply(f'工具回复：{tool_message["content"]}')(request, payload)

    rig.model.script(use_tool("hello", name="小明"), reply_with_greeting)
    async with start(rig) as runtime:
        assert "hello" in {item.name for item in rig.channel.commands}
        await rig.channel.inject("/hello 小明")
        assert rig.channel.sent[-1] == ("c1", "你好，小明！")
        assert not log.exists()
        await check_reply(await send(rig, "请打招呼"), "工具回复：你好，小明！")
        await runtime._services["gateway"].wait_idle()
        assert log.read_text().splitlines() == ["ok\t" + str(len("工具回复：你好，小明！"))]


async def test_mcp_server_tool_is_called(rig):
    marker = rig.home.root / "fake.pid"
    await add_server(rig, "fake", "--pid-file", str(marker))
    async def reply_with_sum(request, payload):
        total, = results(payload)
        return await reply(f"总和是 {total}")(request, payload)

    rig.model.script(use_tool(ADD, a=4, b=7), reply_with_sum)
    async with start(rig) as runtime:
        await ready(runtime)
        await check_reply(await send(rig, "求和"), "总和是 11")
        assert int(marker.read_text()) > 0
    assert_gone(marker)


async def test_restricted_user_gets_neither(rig):
    await install_hello(rig)
    await add_server(rig)
    rig.model.script(reply("收到"))
    async with start(rig) as runtime:
        await ready(runtime)
        assert runtime.registry.get("hello") and runtime.registry.get(ADD)
        await check_reply(await send(rig, "你好", guest=True), "收到")
        names = tool_names(rig.model.requests[-1])
        assert "hello" not in names and not any(name.startswith("mcp__fake__") for name in names)
        await rig.channel.inject("/hello 小明", user_id="guest", chat_id="guest-chat")
        assert rig.channel.sent[-1] == ("guest-chat", "只有主人可以使用这个命令。")


async def test_broken_plugin_and_dead_mcp_do_not_block_gateway(rig, capsys):
    await install_hello(rig)
    write_plugin(rig.home, "broken", "raise RuntimeError('插件异常')\n")
    assert await cli("plugins", "enable", "broken") == 0
    await add_server(rig, "dead", "--exit")
    rig.model.script(
        use_tool("hello", name="小明"), after_hello("完成", "小明"),
        reply("诊断模型正常"),
    )
    async with start(rig) as runtime:
        await ready(runtime, "dead", "failed")
        await check_reply(await send(rig, "请打招呼"), "完成")
        capsys.readouterr()
        assert await cli("doctor") == 1
        lines = capsys.readouterr().out.splitlines()
        assert len([line for line in lines if "broken" in line and "加载失败" in line]) == 1
        assert len([line for line in lines if "dead" in line and "失败" in line]) == 1
        assert "✓ 模型连通" in lines


async def test_plugin_hook_blocks_mcp_tool(rig):
    marker = rig.home.root / "calls.txt"
    await add_server(rig, "fake", "--calls-file", str(marker))
    write_plugin(rig.home, "block", """
from pion_agent.plugins.api import Deny

def register(ctx):
    ctx.register_hook("pre_tool_call", check)

def check(event):
    if event.name.startswith("mcp__"):
        return Deny("测试策略")
""", "provides: {hooks: [pre_tool_call]}\n")
    assert await cli("plugins", "enable", "block") == 0

    def blocked(values):
        assert "Blocked by hook" in values[-1]["error"]
        assert "测试策略" in values[-1]["error"]

    rig.model.script(use_tool(ADD, a=4, b=7), after_results(blocked, "调用已拒绝"))
    async with start(rig) as runtime:
        await ready(runtime)
        await check_reply(await send(rig, "求和"), "调用已拒绝")
        assert not marker.exists()


async def test_cron_and_delegate_see_extension_tools(rig):
    await install_hello(rig)
    await add_server(rig)
    rig.model.script(
        tool_calls(call("cronjob", action="create", name="扩展检查", schedule="1h", prompt="问好")),
        reply("已安排"),
    )
    async with start(rig) as runtime:
        await ready(runtime)
        await check_reply(await send(rig, "建定时任务"), "已安排")
        job, = rig.jobs.list()
        rig.model.script(
            use_tool("hello", name="定时任务"),
            after_hello("问好完成", "定时任务"),
        )
        await tick(rig, job.next_run_at)
        assert rig.channel.sent[-1] == ("c1", "【定时任务：扩展检查】\n问好完成")

        async def child(request, payload):
            assert tool_names(payload) == {
                "mcp__fake__" + name for name in
                ("echo", "add", "slow", "big", "fail", "image", "env", "die", "pid", "structured")
            }
            return await tool_calls(call(ADD, a=5, b=4))(request, payload)

        def check_child(values):
            result, = values[-1]["results"]
            assert (result["status"], result["summary"]) == ("ok", "和是 9")

        rig.model.script(
            tool_calls(call("delegate_task", goal="算和", toolsets=["mcp:fake"])),
            child, after_results(expect_value(9), "和是 9"), after_results(check_child, "汇总完成"),
        )
        await check_reply(await send(rig, "委派求和"), "汇总完成")


async def test_script_cannot_call_extension_tools(rig):
    await install_hello(rig)
    await add_server(rig)
    source = """
import json
import os
import socket

for name in ("hello", "mcp__fake__add"):
    with socket.socket(socket.AF_UNIX) as client:
        client.connect(os.environ["PION_AGENT_CODE_SOCKET"])
        request = {"token": os.environ["PION_AGENT_CODE_TOKEN"], "tool": name, "arguments": {}}
        client.sendall(json.dumps(request).encode() + b"\\n")
        with client.makefile("rb") as stream:
            print(json.loads(stream.readline())["error"])
"""

    def check_denied(values):
        result, = values
        assert result["status"] == "ok" and result["tool_calls"] == 0
        assert result["output"].splitlines() == [
            "工具在本轮脚本中不可用：hello", "工具在本轮脚本中不可用：mcp__fake__add",
        ]

    rig.model.script(
        tool_calls(call("execute_code", code=source)), after_results(check_denied, "脚本调用被拒"),
    )
    async with start(rig) as runtime:
        await ready(runtime)
        assert runtime.registry.get("hello") and runtime.registry.get(ADD)
        await check_reply(await send(rig, "试用脚本"), "脚本调用被拒")


async def test_agent_cannot_enable_plugin_silently(rig):
    await install_hello(rig, enable=False)
    before = rig.home.config_file.read_bytes()

    def denied(values):
        assert values[-1]["status"] == "denied"

    async with start(rig):
        for index, command in enumerate((
            "pion-agent plugins enable hello", "pion-agent mcp add x --command y",
        )):
            rig.model.script(tool_calls(call("terminal", command=command)), after_results(denied, "已拒绝"))
            stream = await send(rig, "执行扩展配置")
            await wait_until(lambda index=index, stream=stream: len(rig.channel.buttons) > index or stream.done.is_set())
            assert len(rig.channel.buttons) == index + 1
            chat, prompt, rows, message_id = rig.channel.buttons[-1]
            assert chat == "c1" and command in prompt
            reject, = [button for row in rows for button in row if button.label == "拒绝"]
            await rig.channel.click(message_id, reject.data)
            await check_reply(stream, "已拒绝")
        assert rig.home.config_file.read_bytes() == before
        config = load_config(rig.home)
        assert not config.plugins_enabled and not config.mcp_servers


async def test_quiet_start_still_holds(rig, connections):  # noqa: F811
    # 清除其他用例导入的扩展，用独立解释器验证真正的冷启动。
    code = """
import asyncio
import sys
from fakes.channel import FakeChannel
from test_run import running
from pion_agent.cli.main import build_runtime
from pion_agent.paths import resolve_home

def audit(event, args):
    if event == "socket.connect":
        raise AssertionError((event, args[1]))
    if event in {"subprocess.Popen", "os.posix_spawn", "os.exec", "os.fork", "os.system"}:
        raise AssertionError(event)

async def check():
    sys.addaudithook(audit)
    home = resolve_home()
    runtime = build_runtime(home)
    async with running(runtime) as gateway:
        async with asyncio.timeout(3):
            while not home.console_socket.is_socket() and not gateway.done():
                await asyncio.sleep(0.01)
        assert not gateway.done()
        assert not any(name == "mcp" or name.startswith(("mcp.", "pion_plugin_"))
                       for name in sys.modules)
    assert gateway.result() == 0

import pion_agent.cli.run_cmd as run_cmd
run_cmd.build_channels = lambda *_: [FakeChannel("pion")]
asyncio.run(check())
"""
    env = os.environ | {
        "PYTHONPATH": str(Path(__file__).resolve().parent), "PION_AGENT_PROFILE": "default",
    }
    result = await asyncio.to_thread(
        subprocess.run, [sys.executable, "-c", code], capture_output=True,
        text=True, env=env, timeout=8, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert rig.model.requests == [] and connections == []
