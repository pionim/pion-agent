import asyncio
import io
import os
import sys

import pytest
import test_local_chat
from fakes.model_server import reply
from fakes.subprocesses import LOOPBACK_FENCE, SUBPROCESS_TIMEOUT, subprocess_env
from tui.test_tui_chat import editor, markdown_text, submit, until, visible_text

from pion_agent.cli.main import build_runtime, main
from pion_agent.config import update_config
from pion_agent.console.channel import ConsoleChannel
from pion_agent.console.service import ConsoleService
from pion_agent.console.transport import ConsoleServer, gateway_running

cli_model_server = test_local_chat.model_server


@pytest.mark.parametrize("terminal", [False, True], ids=["pipe", "dumb"])
async def test_chat_falls_back_to_plain_when_not_a_tty(cli_model_server, monkeypatch, terminal):
    cli_model_server.script(reply("逐行回复"))
    stdout = io.StringIO()
    reader, writer = os.pipe()
    with (os.fdopen(reader, encoding="utf-8") as stdin,
          os.fdopen(writer, "w", encoding="utf-8") as pipe_input):
        monkeypatch.setenv("TERM", "dumb" if terminal else "xterm-256color")
        monkeypatch.setattr(stdin, "isatty", lambda: terminal)
        monkeypatch.setattr(stdout, "isatty", lambda: terminal)
        monkeypatch.setattr(sys, "stdin", stdin)
        monkeypatch.setattr(sys, "stdout", stdout)
        pipe_input.write("你好\n")
        pipe_input.flush()
        task = asyncio.create_task(asyncio.to_thread(main, ["chat"]))
        try:
            async with asyncio.timeout(5):
                while "逐行回复" not in stdout.getvalue() and not task.done():
                    await asyncio.sleep(0.001)
        finally:
            pipe_input.write("/exit\n")
            pipe_input.flush()
            assert await asyncio.wait_for(task, 5) == 0
    assert "逐行回复" in stdout.getvalue()
    assert "全屏界面尚未提供" not in stdout.getvalue()
    assert len(cli_model_server.requests) == 1


@pytest.mark.parametrize("args", [("doctor",), ("chat", "--plain")])
async def test_textual_not_imported_outside_tui(cli_model_server, args):
    cli_model_server.script(reply("测试回复"))
    script = LOOPBACK_FENCE + """
from pion_agent.cli.main import main
code = main(sys.argv[1:])
assert not any(name == "textual" or name.startswith("textual.") for name in sys.modules)
raise SystemExit(code)
"""
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-c", script, *args, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=subprocess_env(),
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            child.communicate("你好\n".encode()), SUBPROCESS_TIMEOUT,
        )
        assert child.returncode == 0, (stdout.decode(), stderr.decode())
        if args[0] == "chat":
            assert stdout.decode() == "测试回复\n"
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


@pytest.mark.parametrize("remote", [False, True], ids=["standalone", "gateway"])
async def test_tty_chat_uses_real_console(cli_model_server, home, monkeypatch, tmp_path, remote):
    from pion_agent.tui.app import ChatApp

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("tempfile.tempdir", ".")
    monkeypatch.setenv("TERM", "xterm-256color")
    stdin, stdout = io.StringIO(), io.StringIO()
    monkeypatch.setattr(stdin, "isatty", lambda: True)
    monkeypatch.setattr(stdout, "isatty", lambda: True)
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)
    cli_model_server.script(reply("实际协议的回复"))

    async def drive_headless(app):
        async with app.run_test() as pilot:
            await until(pilot, lambda: not editor(app).disabled)
            footer = visible_text(app, "#status")
            assert ("网关未运行（仅本机对话）" in footer) == (not remote)
            await submit(app, pilot, "测试本地会话")
            await until(pilot, lambda: "实际协议的回复" in markdown_text(app))
            await pilot.press("ctrl+d")

    monkeypatch.setattr(ChatApp, "run_async", drive_headless)
    if remote:
        runtime = build_runtime(home)
        channel = ConsoleChannel(runtime.console_secrets)
        gateway = runtime.build_gateway([channel])
        server = ConsoleServer(ConsoleService(runtime, gateway, channel, mode="gateway"),
                               home.console_socket)
        try:
            await gateway.start()
            await server.start()
            # 连接模式必须跳过本地模型初始化，即便磁盘上的配置已改坏。
            update_config(home, "models.chat", {"provider": "missing", "model": "test-model"})
            assert await asyncio.wait_for(asyncio.to_thread(main, ["chat"]), 5) == 0
            assert await gateway_running(home.console_socket)
            assert runtime.store.current_session("local:dm:local") is not None
        finally:
            await server.stop()
            await gateway.stop()
            await runtime.aclose()
            runtime.store.close()
    else:
        assert await asyncio.wait_for(asyncio.to_thread(main, ["chat"]), 5) == 0

    assert len(cli_model_server.requests) == 1
    messages = cli_model_server.requests[0]["messages"]
    assert "当前渠道：local。对方是主人。" in messages[0]["content"]
    assert messages[-1] == {"role": "user", "content": "测试本地会话"}
