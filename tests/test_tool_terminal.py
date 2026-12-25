import asyncio
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from pion_agent.agent import TurnContext
from pion_agent.approval import Risk
from pion_agent.config import ProviderConfig, WebSearchConfig, load_config
from pion_agent.identity import Role
from pion_agent.tools.registry import ToolContext, ToolRegistry
from pion_agent.tools.terminal import TOOLS, ProcessTable, _signal_group


class Approvals:
    allowed = True

    def __init__(self):
        self.calls = []

    async def check(self, ctx, *, action, risk):
        self.calls.append((ctx, action, risk))
        return self.allowed


@pytest.fixture
async def terminal(home):
    table = ProcessTable()
    ctx = ToolContext(
        TurnContext("local:1", "local", "1", Role.OWNER, "主人"),
        1, home, load_config(home), {}, asyncio.Event(),
        {"processes": table, "approvals": Approvals()},
    )
    registry = ToolRegistry()
    for tool in TOOLS:
        registry.register(tool)

    async def invoke(name, **args):
        return json.loads(await asyncio.wait_for(
            registry.dispatch(name, json.dumps(args), ctx, frozenset({"terminal"})), 8,
        ))

    async def run(command, **args):
        return await invoke("terminal", command=command, **args)

    async def manage(action, **args):
        return await invoke("process_manage", action=action, **args)

    try:
        yield ctx, run, manage
    finally:
        await table.shutdown()


async def test_runs_command_and_returns_output_and_exit_code(terminal):
    _, run, _ = terminal
    assert await run("echo hi; exit 3") == {"output": "hi\n", "exit_code": 3}


async def test_stderr_is_merged(terminal):
    _, run, _ = terminal
    assert (await run("echo first; echo second >&2"))["output"] == "first\nsecond\n"


async def test_workdir_and_default_cwd(terminal, tmp_path):
    ctx, run, _ = terminal
    assert Path((await run("pwd -P"))["output"].strip()) == Path.home().resolve()
    ctx.config = replace(ctx.config, terminal_cwd=str(tmp_path))
    assert Path((await run("pwd -P"))["output"].strip()) == tmp_path.resolve()
    assert Path((await run("pwd -P", workdir=str(ctx.home.root)))["output"].strip()) == (
        ctx.home.root.resolve()
    )


async def test_missing_workdir_is_error(terminal, tmp_path):
    _, run, _ = terminal
    assert "error" in await run("true", workdir=str(tmp_path / "missing"))


async def test_stdin_is_empty_so_reading_does_not_hang(terminal):
    _, run, _ = terminal
    assert await run("cat", timeout=1) == {"output": "", "exit_code": 0}


def assert_gone(pid):
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def sleeping_group():
    # 让 shell 回收两个 sleep，避免测试受 Linux 容器的 PID 1 回收策略影响。
    return (
        "trap 'wait \"$a\"; wait \"$b\"; exit' TERM; "
        "sleep 30 & a=$!; sleep 30 & b=$!; echo \"$a $b\"; wait"
    )


async def test_timeout_kills_whole_process_group(terminal):
    _, run, _ = terminal
    result = await run(sleeping_group(), timeout=1)
    assert result["exit_code"] == 124
    assert result["error"] == "Command timed out after 1s"
    first, second = map(int, result["output"].split())
    assert_gone(first)
    assert_gone(second)


async def test_timeout_above_max_is_refused(terminal, tmp_path):
    ctx, run, _ = terminal
    marker = tmp_path / "ran"
    result = await run(f"touch {shlex.quote(str(marker))}",
                       timeout=ctx.config.terminal_max_timeout + 1)
    assert "background=true" in result["error"]
    assert not marker.exists()


async def test_cancel_kills_running_command(terminal, tmp_path):
    ctx, run, _ = terminal
    marker = tmp_path / "pid"
    task = asyncio.create_task(run(
        f"echo $$ > {shlex.quote(str(marker))}; exec sleep 30"
    ))
    async with asyncio.timeout(2):
        while not marker.exists() or not marker.read_text().strip():
            await asyncio.sleep(0.01)
    ctx.cancel.set()
    assert "error" in await task
    assert_gone(int(marker.read_text()))


async def test_huge_output_is_truncated_head_and_tail(terminal):
    _, run, _ = terminal
    result = await run("yes | head -c 5000000")
    output = result["output"]
    assert result["truncated"] is True
    assert result["output_total_chars"] == 5000000
    assert len(output) < 60000
    assert output == (
        "y\n" * 10000 + "\n[output truncated: 5000000 chars total]\n" + "y\n" * 15000
    )


async def test_binary_output_does_not_crash(terminal):
    _, run, _ = terminal
    result = await run(r"printf '\377'; head -c 1000 /dev/urandom")
    assert result["exit_code"] == 0
    assert result["output"].startswith("\ufffd")


async def test_ansi_sequences_are_stripped(terminal):
    _, run, _ = terminal
    result = await run(r"printf '\033[31mred\033[0m\033]0;title\007\n'")
    assert result["output"] == "red\n"


async def test_secrets_are_not_in_child_env(terminal, monkeypatch):
    ctx, run, _ = terminal
    ctx.config = replace(
        ctx.config, providers={"p": ProviderConfig("p", "http://127.0.0.1", "MODEL_KEY", {})},
        web_search=WebSearchConfig("brave", None, "SEARCH_KEY"),
    )
    names = ("MODEL_KEY", "PION_BOT_TOKEN", "PION_WEBHOOK_SECRET", "SEARCH_KEY",
             "TELEGRAM_BOT_TOKEN", "TELEGRAM_WEBHOOK_SECRET", "FEISHU_APP_ID",
             "FEISHU_APP_SECRET", "FEISHU_VERIFICATION_TOKEN", "FEISHU_ENCRYPT_KEY")
    for name in names:
        monkeypatch.setenv(name, f"private-value-for-{name}")
    monkeypatch.setenv("NORMAL_VARIABLE", "visible")
    pattern = "|".join((*names, "NORMAL_VARIABLE"))
    output = (await run(f"env | grep -E '^({pattern})='"))["output"]
    assert output == "NORMAL_VARIABLE=visible\n"


async def test_dangerous_command_asks_and_runs_when_allowed(terminal, tmp_path):
    ctx, run, _ = terminal
    result = await run("rm -rf ./disposable; echo allowed", workdir=str(tmp_path))
    assert result == {"output": "allowed\n", "exit_code": 0}
    assert ctx.services["approvals"].calls[0][2].key == "rm_recursive"


async def test_dangerous_command_denied_does_not_run(terminal, tmp_path):
    ctx, run, _ = terminal
    ctx.services["approvals"].allowed = False
    result = await run("touch marker; rm -rf ./disposable", workdir=str(tmp_path),
                       background=True)
    assert result == {"error": "Denied by owner: 递归删除", "status": "denied"}
    assert not (tmp_path / "marker").exists()


async def test_approval_receives_exact_command(terminal, tmp_path):
    ctx, run, _ = terminal
    command = "  rm -rf './disposable';  printf '%s' 'a b'  "
    assert (await run(command, workdir=str(tmp_path)))["output"] == "a b"
    assert ctx.services["approvals"].calls == [(ctx, command, Risk("rm_recursive", "递归删除"))]


async def test_background_start_poll_wait(terminal):
    _, run, manage = terminal
    started = await run("(echo a; sleep 1; echo b)", background=True)
    assert started["output"] == "Background process started"
    session = {"session_id": started["session_id"]}
    async with asyncio.timeout(0.9):
        while not (poll := await manage("poll", **session))["new_output"]:
            await asyncio.sleep(0.01)
    assert poll == {"status": "running", "exit_code": None, "new_output": "a\n"}
    assert (await manage("poll", **session))["new_output"] == ""
    assert await manage("wait", **session) == {
        "status": "exited", "exit_code": 0, "output": "a\nb\n",
    }
    assert await manage("log", **session) == {"output": "a\nb\n", "total_lines": 2}
    assert await manage("log", offset=1, limit=1, **session) == {
        "output": "b\n", "total_lines": 2,
    }


async def test_background_kill(terminal):
    _, run, manage = terminal
    started = await run("exec sleep 30", background=True)
    assert await manage("kill", session_id=started["session_id"]) == {"status": "killed"}
    assert_gone(started["pid"])


async def test_process_list(terminal):
    _, run, manage = terminal
    command = "exec sleep 30"
    started = await run(command, background=True)
    entry, = (await manage("list"))["processes"]
    assert len(entry["session_id"]) == 8
    int(entry["session_id"], 16)
    assert entry == {
        "session_id": started["session_id"], "pid": started["pid"], "command": command,
        "status": "running", "exit_code": None, "started_at": entry["started_at"],
    }
    assert entry["started_at"]


async def test_unknown_session_id(terminal):
    _, _, manage = terminal
    for action in ("poll", "wait", "log", "kill"):
        assert "error" in await manage(action, session_id="deadbeef")


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin zombie group semantics")
def test_signal_group_with_unreaped_zombie():
    with subprocess.Popen(["/usr/bin/true"], start_new_session=True) as child:
        # 只用 ps 观察、不回收子进程，组里就只剩一个僵尸进程。
        deadline = time.monotonic() + 5
        while not subprocess.run(
            ["/bin/ps", "-o", "stat=", "-p", str(child.pid)],
            capture_output=True, text=True, check=False,
        ).stdout.strip().startswith("Z"):
            assert time.monotonic() < deadline, "子进程没有进入僵尸状态"
            time.sleep(0.01)
        with pytest.raises(PermissionError):
            os.killpg(child.pid, signal.SIGTERM)
        assert not _signal_group(child.pid, signal.SIGTERM)
        assert not _signal_group(child.pid, 0)


@pytest.mark.parametrize("deny_group_signal", [False, True])
async def test_shutdown_kills_background_processes(terminal, monkeypatch, deny_group_signal):
    ctx, run, _ = terminal
    started = [await run("exec sleep 30", background=True) for _ in range(2)]
    if deny_group_signal:
        killpg = os.killpg
        groups = {process["pid"] for process in started}

        def deny_target_groups(pid, sig):
            if pid in groups:
                raise PermissionError
            killpg(pid, sig)

        monkeypatch.setattr(os, "killpg", deny_target_groups)

    await ctx.services["processes"].shutdown()
    for process in started:
        assert_gone(process["pid"])


async def test_binary_output_stays_valid_json_after_truncation(terminal):
    _, run, _ = terminal
    result = await run("head -c 60000 /dev/zero")
    assert result["exit_code"] == 0
    assert result["truncated"] is True
    assert result["output_total_chars"] == 60000
    assert result["output"].startswith("\0")
    assert result["output"].endswith("\0")


async def test_mcp_referenced_variables_stay_out_of_child_environment(home, monkeypatch):
    from pion_agent.mcp.config import parse_mcp_servers, referenced_variables
    from pion_agent.tools.terminal import filtered_environment

    servers = parse_mcp_servers({
        "files": {"command": "/bin/true", "env": {"API_TOKEN": "${FILES_TOKEN}"}},
        "remote": {"url": "https://mcp.example.com/mcp", "enabled": False,
                   "headers": {"Authorization": "Bearer ${REMOTE_TOKEN}", "X-Two": "${A_KEY}${B_KEY}"}},
    })
    names = {"FILES_TOKEN", "REMOTE_TOKEN", "A_KEY", "B_KEY"}
    assert referenced_variables(servers) == names
    for name in (*names, "UNRELATED_SETTING"):
        monkeypatch.setenv(name, "private-value")
    config = replace(load_config(home), mcp_servers=servers)
    table = ProcessTable()
    ctx = ToolContext(
        TurnContext("local:1", "local", "1", Role.OWNER, "主人"),
        1, home, config, {}, asyncio.Event(), {"processes": table, "approvals": Approvals()},
    )
    env = filtered_environment(ctx)
    assert not names & env.keys()
    assert env["UNRELATED_SETTING"] == "private-value"

    registry = ToolRegistry()
    for tool in TOOLS:
        registry.register(tool)
    result = json.loads(await registry.dispatch(
        "terminal", json.dumps({"command": "env"}), ctx, frozenset({"terminal"}),
    ))
    assert result["exit_code"] == 0
    assert "private-value" not in result["output"].replace("UNRELATED_SETTING=private-value", "")
