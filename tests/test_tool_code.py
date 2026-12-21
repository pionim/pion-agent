import asyncio
import json
import os
import shlex
import stat
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from pion_agent.agent import TurnContext
from pion_agent.approval import ApprovalManager
from pion_agent.config import ProviderConfig, WebSearchConfig, load_config
from pion_agent.identity import Role
from pion_agent.prompts_io import Answer
from pion_agent.tools import build_registry
from pion_agent.tools.registry import ToolContext, toolsets_for_turn

_RAW_CALL = """\
import json, os, socket
def raw_call(tool, arguments, token=os.environ["PION_AGENT_CODE_TOKEN"]):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.connect(os.environ["PION_AGENT_CODE_SOCKET"])
        request = dict(token=token, tool=tool, arguments=arguments)
        sock.sendall((json.dumps(request) + "\\n").encode())
        with sock.makefile() as stream:
            return json.loads(stream.readline())
"""


@pytest.fixture
def script(home, tmp_path):
    registry = build_registry()
    config = replace(load_config(home), terminal_cwd=str(tmp_path), code_timeout=1)
    ctx = ToolContext(
        TurnContext("local:1", "local", "1", Role.OWNER, "主人"),
        1, home, config, {}, asyncio.Event(), {},
    )

    async def invoke(**arguments):
        allowed = toolsets_for_turn(ctx.turn, ctx.config, registry)
        assert registry.get("execute_code") is not None
        async with asyncio.timeout(8):
            return json.loads(await registry.dispatch(
                "execute_code", json.dumps(arguments), ctx, allowed,
            ))

    return ctx, invoke


class ApprovalCards:
    def __init__(self):
        self.cards = asyncio.Queue()
        self.choice = asyncio.Queue()

    def can_prompt(self, channel):
        return channel == "local"

    async def ask(self, target, prompt, rows, **kwargs):
        await self.cards.put((target, prompt, rows[0]))
        return Answer("button", await self.choice.get())


@pytest.fixture
def cards(script):
    ctx, _ = script
    cards = ApprovalCards()
    ctx.services["approvals"] = ApprovalManager(ctx.home, ctx.config, cards, None)
    return cards


async def wait_for_file(path):
    async with asyncio.timeout(2):
        while not path.exists() or not (value := path.read_text().strip()):
            await asyncio.sleep(0.01)
    return value


def assert_gone(pid):
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_stdout_is_returned(script):
    _, invoke = script
    result = await invoke(code="print(1 + 1)")
    assert result["status"] == "ok"
    assert result["output"] == "2\n"
    assert result["tool_calls"] == 0
    assert result["seconds"] >= 0


async def test_script_calls_tools(script, tmp_path):
    _, invoke = script
    result = await invoke(code="""
from pion_tools import write_file, read_file
write_file(path="written.txt", content="hello")
print(read_file(path="written.txt")["content"].split("|", 1)[1], end="")
""")
    assert result["status"] == "ok"
    assert result["output"] == "hello\n"
    assert result["tool_calls"] == 2
    assert (tmp_path / "written.txt").read_text() == "hello"


async def test_tool_result_is_parsed(script):
    _, invoke = script
    result = await invoke(code='from pion_tools import terminal\n'
                          'print(terminal(command="echo hi")["output"], end="")')
    assert result["status"] == "ok"
    assert result["output"] == "hi\n"


async def test_only_whitelisted_tools_in_stub(script):
    _, invoke = script
    result = await invoke(code="""
import pion_tools
print(sorted(n for n in dir(pion_tools) if not n.startswith("_")))
""")
    assert result["status"] == "ok"
    assert {"terminal", "read_file", "web_extract"} <= set(
        result["output"].strip("[]\n").replace("'", "").split(", ")
    )
    for name in ("delegate_task", "cronjob", "send_message", "memory", "clarify", "execute_code"):
        assert repr(name) not in result["output"]


async def test_forged_call_to_other_tool_is_refused(script):
    ctx, invoke = script
    messages = []

    async def send_text(chat, text):
        messages.append((chat, text))

    ctx.services["gateway"] = SimpleNamespace(
        channel=lambda name: SimpleNamespace(send_text=send_text),
    )
    result = await invoke(code=_RAW_CALL + """
print(raw_call("send_message", {"text": "blocked"})["error"])
print(raw_call("terminal", {"command": "echo blocked"}, token="wrong")["error"])
""")
    assert result["status"] == "ok"
    assert "send_message" in result["output"]
    assert "不可用" in result["output"]
    assert "令牌" in result["output"]
    assert messages == []
    assert result["tool_calls"] == 0


async def test_restricted_turn_cannot_reach_terminal(script, tmp_path):
    ctx, invoke = script
    ctx.turn = replace(ctx.turn, role=Role.RESTRICTED)
    ctx.config = replace(ctx.config, restricted_toolsets=("code_execution", "web"))
    marker = tmp_path / "forged"
    result = await invoke(code=_RAW_CALL + f"""
import pion_tools
assert hasattr(pion_tools, "web_extract")
assert not hasattr(pion_tools, "terminal")
print(raw_call("terminal", {{"command": {f"touch {shlex.quote(str(marker))}"!r}}})["error"])
""")
    assert result["status"] == "ok"
    assert "不可用" in result["output"]
    assert not marker.exists()


@pytest.mark.parametrize("choice", ["deny", "once"])
async def test_guardrail_applies_inside_script(script, cards, tmp_path, choice):
    _, invoke = script
    target = tmp_path / "x-to-remove"
    target.mkdir()
    (target / "file").touch()
    command = f"rm -rf {shlex.quote(str(target))}"
    task = asyncio.create_task(invoke(code=f"""
from pion_tools import terminal
result = terminal(command={command!r})
print(result.get("status", result.get("exit_code")))
print("继续")
"""))
    async with asyncio.timeout(2):
        recipient, prompt, buttons = await cards.cards.get()
    assert target.exists()
    assert recipient == ("local", "1")
    assert command in prompt
    assert {"允许一次", "拒绝"} <= {button.label for button in buttons}
    await cards.choice.put(choice)
    result = await task
    assert result["status"] == "ok"
    assert result["output"] == ("denied\n继续\n" if choice == "deny" else "0\n继续\n")
    assert target.exists() == (choice == "deny")


async def test_time_waiting_for_approval_not_counted(script, cards):
    _, invoke = script
    task = asyncio.create_task(invoke(code="""
from pion_tools import terminal
print(terminal(command="rm -rf nonexistent")["exit_code"])
"""))
    async with asyncio.timeout(2):
        await cards.cards.get()
    done, _ = await asyncio.wait({task}, timeout=2)
    assert not done
    await cards.choice.put("once")
    result = await task
    assert result["status"] == "ok"
    assert result["output"] == "0\n"


async def test_timeout_kills_process_group(script):
    _, invoke = script
    assert (await invoke(code="while True: pass"))["status"] == "timeout"
    result = await invoke(code="""
import signal
import subprocess
import sys
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
# 回收被进程组信号终止的子进程，兼容不回收孤儿的容器。
def stop(*args):
    child.wait()
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
print(child.pid, flush=True)
while True: pass
""")
    assert result["status"] == "timeout"
    assert_gone(int(result["output"]))


async def test_parent_cancel_kills_script(script, tmp_path):
    ctx, invoke = script
    marker = tmp_path / "pid"
    task = asyncio.create_task(invoke(code=f"""
import os
from pathlib import Path
Path({str(marker)!r}).write_text(str(os.getpid()))
while True: pass
"""))
    pid = int(await wait_for_file(marker))
    ctx.cancel.set()
    result = await asyncio.wait_for(task, 2)
    assert result["status"] == "cancelled"
    assert_gone(pid)


async def test_max_tool_calls(script, tmp_path):
    ctx, invoke = script
    ctx.config = replace(ctx.config, code_max_tool_calls=3)
    result = await invoke(code="""
from pion_tools import terminal
for i in range(1, 6):
    try:
        result = terminal(command="echo ran >> calls")
        assert result["exit_code"] == 0
        print(f"{i}: ok")
    except RuntimeError:
        print(f"{i}: limit")
""")
    assert result["status"] == "ok"
    assert result["tool_calls"] == 3
    assert result["output"] == "1: ok\n2: ok\n3: ok\n4: limit\n5: limit\n"
    assert (tmp_path / "calls").read_text() == "ran\n" * 3


async def test_huge_output_is_truncated_and_does_not_block(script):
    ctx, invoke = script
    ctx.config = replace(ctx.config, code_max_output_chars=128, code_timeout=2)
    result = await invoke(code='print("BEGIN" + "x" * 20_000_000 + "END")')
    assert result["status"] == "ok"
    assert result["output"].startswith("BEGIN")
    assert result["output"].endswith("END\n")
    assert "20000009" in result["output"]
    assert len(result["output"]) <= 228


async def test_nonzero_exit_reports_stderr_tail(script):
    _, invoke = script
    result = await invoke(code="""
import sys
print("before")
print("dropped" + "x" * 3000, file=sys.stderr)
raise ValueError("broken")
""")
    assert result["status"] == "error"
    assert result["output"] == "before\n"
    assert "ValueError: broken" in result["error"]
    assert "dropped" not in result["error"]


async def test_syntax_error_reported(script):
    _, invoke = script
    result = await invoke(code="print(")
    assert result["status"] == "error"
    assert result["output"] == ""
    assert "SyntaxError" in result["error"]


async def test_secrets_not_in_child_env_and_redacted(script, tmp_path, monkeypatch):
    ctx, invoke = script
    secret = "mock-channel-key"
    ctx.config = replace(
        ctx.config,
        providers={"test": ProviderConfig("test", "http://127.0.0.1", "MODEL_TEST_KEY", {})},
        web_search=WebSearchConfig("brave", "http://127.0.0.1", "SEARCH_TEST_KEY"),
    )
    keys = (
        "PION_BOT_TOKEN", "PION_WEBHOOK_SECRET", "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_WEBHOOK_SECRET", "FEISHU_APP_ID", "FEISHU_APP_SECRET",
        "FEISHU_VERIFICATION_TOKEN", "FEISHU_ENCRYPT_KEY", "MODEL_TEST_KEY", "SEARCH_TEST_KEY",
    )
    for key in keys:
        monkeypatch.setenv(key, secret)
        ctx.secrets[key] = secret
    (tmp_path / "example").write_text(secret)
    result = await invoke(code=f"""
import os
from pion_tools import read_file
assert not set({keys!r}).intersection(os.environ)
assert "mock-channel-key" not in repr(dict(os.environ))
print(read_file(path="example")["content"], end="")
""")
    assert result["status"] == "ok"
    assert result["output"] == "1|***\n"


@pytest.mark.parametrize("ending", ["ok", "timeout", "cancelled"])
async def test_temp_dir_and_socket_removed(script, tmp_path, ending, monkeypatch):
    ctx, invoke = script
    socket = None
    start_unix_server = asyncio.start_unix_server

    async def record_socket(callback, *, path, **kwargs):
        nonlocal socket
        socket = Path(path)
        assert stat.S_IMODE(socket.parent.stat().st_mode) == 0o700
        assert (socket.parent / "script.py").is_file()
        assert (socket.parent / "pion_tools.py").is_file()
        server = await start_unix_server(callback, path=path, **kwargs)
        assert socket.is_socket()
        return server

    # The timeout can fire before the child executes its first instruction.
    monkeypatch.setattr(asyncio, "start_unix_server", record_socket)
    if ending == "cancelled":
        marker = tmp_path / "started"
        source = f"from pathlib import Path\nPath({str(marker)!r}).write_text('ready')"
        task = asyncio.create_task(invoke(code=source + "\nwhile True: pass"))
        await wait_for_file(marker)
        ctx.cancel.set()
        result = await task
    else:
        result = await invoke(code="while True: pass" if ending == "timeout" else "pass")

    assert result["status"] == ending
    assert socket is not None
    assert not socket.exists()
    assert not socket.parent.exists()


async def test_concurrent_scripts_are_isolated(script):
    _, invoke = script

    async def run(label, count):
        return await invoke(code=f"""
from pion_tools import terminal
for _ in range({count}):
    print(terminal(command="echo {label}")["output"], end="")
""")

    a, b = await asyncio.gather(run("first", 1), run("second", 2))
    assert a["status"] == b["status"] == "ok"
    assert (a["output"], a["tool_calls"]) == ("first\n", 1)
    assert (b["output"], b["tool_calls"]) == ("second\nsecond\n", 2)


@pytest.mark.parametrize("arguments", [{}, {"code": ""}, {"code": " \n"}, {"code": 42}])
async def test_bad_arguments(script, arguments):
    _, invoke = script
    result = await invoke(**arguments)
    assert "code" in result["error"]
    assert result.get("status", "error") == "error"


def test_short_env_values_are_not_redacted(script):
    from pion_agent.config import set_secret
    from pion_agent.tools import code

    ctx, _ = script
    set_secret(ctx.home, "FLAG", "1")
    set_secret(ctx.home, "KEY", "long-secret-value")
    process = code._ScriptProcess(ctx, "t" * 64)
    process.stdout.feed(b"1 + 1 = 2, long-secret-value", final=True)
    assert process.stdout.stdout() == "1 + 1 = 2, ***"
