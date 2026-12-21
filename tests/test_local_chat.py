import asyncio
import io
import os
import re
import shlex
import sys
from contextlib import AsyncExitStack

import pytest
from fakes.model_server import FakeModelServer, drop_after, hang, reply, tool_calls
from test_tools_e2e import call

from pion_agent.cli.main import main
from pion_agent.config import set_secret, update_config
from pion_agent.identity import Identity, Role


@pytest.fixture
async def model_server(home, monkeypatch):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    monkeypatch.delenv("PION_AGENT_PROFILE", raising=False)
    monkeypatch.delenv("LOCAL_TEST_KEY", raising=False)
    async with FakeModelServer() as server:
        update_config(home, "providers.fake", {
            "base_url": server.base_url,
            "api_key_env": "LOCAL_TEST_KEY",
        })
        update_config(home, "models.chat", {"provider": "fake", "model": "test-model"})
        set_secret(home, "LOCAL_TEST_KEY", "sk-local-test")
        yield server


async def _chat(monkeypatch, text, *args):
    stdout, stderr = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    result = await asyncio.wait_for(asyncio.to_thread(main, ["chat", *args]), timeout=5)
    return result, stdout.getvalue(), stderr.getvalue()


async def test_plain_chat_round_trip(model_server, monkeypatch):
    model_server.script(reply("第一轮回复", chunks=["第一轮", "回复"]), reply("第二轮回复"))
    assert await _chat(monkeypatch, "你好\n继续\n", "--plain") == (0, "第一轮回复\n第二轮回复\n", "")
    assert model_server.requests[1]["messages"][1:] == [
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "第一轮回复"},
        {"role": "user", "content": "继续"},
    ]


@pytest.mark.parametrize("configured", [False, True])
async def test_plain_chat_uses_launch_directory_as_tool_default(
    home, model_server, monkeypatch, tmp_path, configured,
):
    launch = tmp_path / "launch"
    system_home = tmp_path / "system-home"
    override = tmp_path / "configured"
    for directory in (launch, system_home, override):
        directory.mkdir()
    monkeypatch.chdir(launch)
    monkeypatch.setenv("HOME", str(system_home))
    if configured:
        update_config(home, "terminal.cwd", str(override))
    model_server.script(
        tool_calls(call("terminal", command="echo terminal > terminal.txt")),
        tool_calls(call("write_file", path="file.txt", content="files")),
        tool_calls(call(
            "execute_code", code="from pathlib import Path\nPath('code.txt').write_text('code')",
        )),
        reply("完成"),
    )
    status, output, error = await _chat(monkeypatch, "请创建文件\n", "--plain")
    assert (status, error) == (0, "")
    assert output.rstrip().endswith("完成")
    expected = override if configured else launch
    assert (expected / "terminal.txt").is_file(), output
    assert (expected / "terminal.txt").read_text() == "terminal\n"
    assert (expected / "file.txt").read_text() == "files"
    assert (expected / "code.txt").read_text() == "code"
    assert not (system_home / "terminal.txt").exists()
    assert not (system_home / "file.txt").exists()
    assert not (system_home / "code.txt").exists()


@pytest.mark.parametrize("with_gateway", [False, True])
async def test_fullscreen_chat_uses_client_launch_directory(
    home, model_server, monkeypatch, tmp_path, with_gateway,
):
    from pion_agent.cli.main import build_runtime
    from pion_agent.console.channel import ConsoleChannel
    from pion_agent.console.service import ConsoleService
    from pion_agent.console.transport import ConsoleServer
    from pion_agent.tui.app import ChatApp

    launch = tmp_path / "launch"
    system_home = tmp_path / "system-home"
    launch.mkdir()
    system_home.mkdir()
    monkeypatch.chdir(launch)
    monkeypatch.setenv("HOME", str(system_home))
    monkeypatch.setattr("pion_agent.cli.chat_cmd.use_tui", lambda args: True)
    model_server.script(
        tool_calls(call("terminal", command="echo terminal > terminal.txt")),
        reply("完成"),
    )

    async def run_without_display(app):
        backend = await app._backend_factory()
        finished = asyncio.Event()

        async def receive(event):
            if event["event"] == "finish":
                finished.set()

        await backend.connect(receive)
        try:
            app._backend = backend
            await app._send(backend, "请创建文件")
            await asyncio.wait_for(finished.wait(), 2)
        finally:
            await backend.close()

    monkeypatch.setattr(ChatApp, "run_async", run_without_display)
    async with AsyncExitStack() as cleanup:
        if with_gateway:
            runtime = build_runtime(home)
            cleanup.callback(runtime.store.close)
            cleanup.push_async_callback(runtime.aclose)
            channel = ConsoleChannel(runtime.console_secrets)
            gateway = runtime.build_gateway([channel])
            cleanup.push_async_callback(gateway.stop)
            await gateway.start()
            service = ConsoleService(runtime, gateway, channel, mode="gateway")
            server = ConsoleServer(service, home.console_socket)
            cleanup.push_async_callback(server.stop)
            await server.start()

        assert await asyncio.to_thread(main, ["chat"]) == 0

    assert (launch / "terminal.txt").is_file()
    assert (launch / "terminal.txt").read_text() == "terminal\n"
    assert not (system_home / "terminal.txt").exists()


async def test_local_is_owner_without_pairing(home, model_server, monkeypatch):
    model_server.script(reply("你好"))
    assert Identity(home.pairing_dir).role("local", "local") is Role.UNKNOWN
    assert await _chat(monkeypatch, "你好\n", "--plain") == (0, "你好\n", "")
    prompt = model_server.requests[0]["messages"][0]
    assert prompt["role"] == "system"
    assert "当前渠道：local。对方是主人。" in prompt["content"]
    assert Identity(home.pairing_dir).pending() == []


async def test_chat_without_model_configured_returns_1(home, monkeypatch):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    monkeypatch.delenv("PION_AGENT_PROFILE", raising=False)
    status, output, error = await _chat(monkeypatch, "", "--plain")
    assert status == 1
    assert output == ""
    assert "还没有配置对话模型" in error
    assert len(error.splitlines()) == 1


@pytest.mark.parametrize(
    ("provider", "message"),
    [("missing", "不存在的服务商：missing"), ("fake", "密钥没有设置")],
)
async def test_chat_reports_invalid_model_configuration(home, monkeypatch, provider, message):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    monkeypatch.delenv("PION_AGENT_PROFILE", raising=False)
    monkeypatch.delenv("LOCAL_TEST_KEY", raising=False)
    update_config(home, "providers.fake", {
        "base_url": "http://127.0.0.1:1/v1",
        "api_key_env": "LOCAL_TEST_KEY",
    })
    update_config(home, "models.chat", {"provider": provider, "model": "test-model"})
    status, output, error = await _chat(monkeypatch, "", "--plain")
    assert (status, output) == (1, "")
    assert message in error
    assert len(error.splitlines()) == 1


@pytest.mark.parametrize("text", ["", "/exit\n这行不应发送\n"])
async def test_exit_command_and_eof_end_cleanly(model_server, monkeypatch, text):
    assert await _chat(monkeypatch, text) == (0, "", "")
    assert model_server.requests == []


async def test_chat_session_survives_restart(model_server, monkeypatch):
    model_server.script(reply("记住了"), reply("蓝色"))
    assert await _chat(monkeypatch, "记住蓝色", "--plain") == (0, "记住了\n", "")
    assert await _chat(monkeypatch, "什么颜色？\n", "--plain") == (0, "蓝色\n", "")
    assert model_server.requests[1]["messages"][1:] == [
        {"role": "user", "content": "记住蓝色"},
        {"role": "assistant", "content": "记住了"},
        {"role": "user", "content": "什么颜色？"},
    ]


async def test_stream_note_is_on_its_own_line(model_server, monkeypatch):
    model_server.script(drop_after("前半段"), reply("下一轮"))
    result, output, error = await _chat(monkeypatch, "第一轮\n再来\n", "--plain")
    assert (result, error) == (0, "")
    assert output.splitlines() == ["前半段", "出错了：模型回复中途中断：对端断开（fake）", "下一轮"]


async def test_terminal_prompts_and_accepts_stop_during_reply(model_server, monkeypatch):
    model_server.script(hang(), reply("已恢复"))
    output = io.StringIO()
    master, slave = os.openpty()
    try:
        with os.fdopen(slave, encoding="utf-8") as stdin:
            monkeypatch.setattr(sys, "stdin", stdin)
            monkeypatch.setattr(sys, "stdout", output)
            task = asyncio.create_task(asyncio.to_thread(main, ["chat", "--plain"]))
            try:
                async with asyncio.timeout(5):
                    while "> " not in output.getvalue():
                        await asyncio.sleep(0.001)
                    os.write(master, "第一轮\n".encode())
                    while not model_server.requests:
                        await asyncio.sleep(0.001)
                    os.write(master, b"/stop\n")
                    while "（已中断）" not in output.getvalue():
                        await asyncio.sleep(0.001)
                    os.write(master, "再来\n".encode())
                    while "已恢复" not in output.getvalue():
                        await asyncio.sleep(0.001)
            finally:
                os.write(master, b"/exit\n")
                assert await asyncio.wait_for(task, timeout=5) == 0
    finally:
        os.close(master)
    assert len(model_server.requests) == 2


async def test_local_prompt_reads_choice_from_stdin(running_gateway_for_local_prompt):
    from pion_agent.channels.base import Button
    from pion_agent.prompts_io import Answer, Prompter

    gateway, channel, output = running_gateway_for_local_prompt
    ask = asyncio.create_task(Prompter(gateway).ask(
        ("local", "local"), "请选择", ((Button("甲", "a"), Button("乙", "b")),), timeout=1,
    ))
    await asyncio.sleep(0)
    await channel.run(wait_idle=gateway.wait_idle)
    assert await ask == Answer("button", "b")
    assert "2. 乙\n回复编号选择" in output.getvalue()


@pytest.fixture
async def running_gateway_for_local_prompt(home):
    from pion_agent.agent import Agent
    from pion_agent.channels.local import LocalChannel
    from pion_agent.config import Config
    from pion_agent.gateway import Gateway
    from pion_agent.store import Store

    output = io.StringIO()
    channel = LocalChannel(io.StringIO("2\n"), output)
    config = Config({}, None, None)
    store = Store(home.state_db)
    agent = Agent(home, config, store, None)
    gateway = Gateway(home, config, store, Identity(home.pairing_dir), agent, [channel])
    await gateway.start()
    try:
        yield gateway, channel, output
    finally:
        await gateway.stop()
        store.close()


async def test_plain_chat_shows_tool_progress(home, model_server, monkeypatch):
    path = home.root / ("长" * 45)
    model_server.script(
        tool_calls(call("write_file", content="sk-local-test", path=str(path))),
        tool_calls(call("read_file", path=str(path.with_name("missing")))),
        reply("完成"),
    )
    status, output, error = await _chat(monkeypatch, "执行\n", "--plain")
    assert (status, error) == (0, "")
    written, missing, text = output.splitlines()
    match = re.fullmatch(r"▸ write_file (.{1,80}) ✓ \d+\.\d+s", written)
    assert match
    assert len(match[1]) == 80 and match[1].endswith("…")
    assert re.fullmatch(r"▸ read_file .{1,80} ✗ \d+\.\d+s", missing)
    assert "sk-local-test" not in output and "***" in written
    assert path.read_text() == "sk-local-test"
    assert text == "完成"


async def test_plain_chat_approval_prompt_in_terminal(home, model_server, monkeypatch):
    path = home.root / "deletion"
    path.mkdir()
    model_server.script(
        tool_calls(call("terminal", command=f"rm -rf {shlex.quote(str(path))}")),
        reply("删除完成"),
    )
    status, output, error = await _chat(monkeypatch, "删除目录\n1\n", "--plain")
    assert (status, error) == (0, "")
    assert "有风险的操作" in output
    assert "1. 允许一次\n2. 本次会话都允许\n3. 始终允许\n4. 拒绝\n回复编号选择" in output
    assert re.search(r"✓ \d+\.\d+s", output)
    assert output.rstrip().endswith("删除完成")
    assert not path.exists()
