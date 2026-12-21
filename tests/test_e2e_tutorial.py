import asyncio
import json
import shlex
import subprocess
import sys
from io import StringIO
from pathlib import Path

import pytest
import yaml
from fakes.model_server import FakeModelServer, reply, tool_calls
from fakes.pion_server import FakePionServer
from test_docs import _FENCE
from test_run import configure_model, configure_pion, running, wait_until

from pion_agent.cli.main import build_runtime, main
from pion_agent.config import load_config, update_config
from pion_agent.identity import Role
from pion_agent.plugins.testing import load_plugin

TUTORIAL = Path(__file__).resolve().parents[1] / "docs/tutorial.md"
LEDGER = Path("plugins/ledger")
PERSONA = "你是一本认真核对的午饭账本。"
TOOLS = {"ledger_add", "ledger_total"}


def blocks(kind):
    """Select fences by language or a single info-string option."""
    found = []
    marker = None
    for line in TUTORIAL.read_bytes().decode("utf-8").splitlines(keepends=True):
        match = _FENCE.match(line)
        if marker is None:
            if match:
                marker, info = match.groups()
                body = []
        elif match and match[1][0] == marker[0] and len(match[1]) >= len(marker) and not match[2].strip():
            if any(option == kind or option.startswith(kind + "=") for option in info.split()):
                found.append((info.strip(), "".join(body)))
            marker = None
        else:
            body.append(line)
    assert marker is None, "教程有未关闭的代码围栏"
    return found


def _files():
    return {
        Path(next(option.removeprefix("file=") for option in info.split()
                  if option.startswith("file="))): body
        for info, body in blocks("file")
    }


def _write_files(root):
    files = _files()
    assert files, "教程缺少 file= 代码块"
    for relative, body in files.items():
        assert not relative.is_absolute() and ".." not in relative.parts
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")


def _commands():
    commands = []
    for info, body in blocks("run"):
        assert info == "sh run"
        for line in body.splitlines():
            if not line.strip():
                continue
            executable, *args = shlex.split(line)
            assert executable == "pion-agent", line
            commands.append(args)
    assert commands, "教程缺少 sh run 命令"
    return commands


@pytest.fixture
async def rig(home, monkeypatch):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    monkeypatch.setenv("PION_AGENT_PROFILE", home.profile)
    _write_files(home.root)
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        yield home, model


def _tool_names(request):
    return {entry["function"]["name"] for entry in request.get("tools") or []}


def test_tutorial_has_all_pieces():
    assert _files().keys() == {
        Path("SOUL.md"), LEDGER / "plugin.yaml", LEDGER / "plugin.py", LEDGER / "test_ledger.py",
    }


async def test_build_the_agent_from_the_tutorial(rig, monkeypatch, capsys):
    home, model = rig
    model.script(
        tool_calls(("ledger_add", '{"amount":12.5,"note":"午饭"}', "add")),
        tool_calls(("ledger_total", "{}", "total")),
        reply("合计 12.5 元"),
    )
    monkeypatch.setattr(sys, "stdin", StringIO("记一笔午饭 12.5\n/ledger\n/exit\n"))
    for args in _commands():
        assert await asyncio.to_thread(main, args) == 0, args

    output = capsys.readouterr().out.splitlines()
    assert any(line.startswith("▸ ledger_add ") and "✓" in line for line in output)
    assert any(line.startswith("▸ ledger_total ") and "✓" in line for line in output)
    assert output[-2:] == ["合计 12.5 元", "合计 12.5 元"]

    first, second, third = model.requests
    assert TOOLS <= _tool_names(first)
    assert PERSONA in home.soul_file.read_text(encoding="utf-8")
    assert any(message["role"] == "system" and PERSONA in message["content"]
               for message in first["messages"])
    assert first["messages"][-1]["content"] == "记一笔午饭 12.5"
    for request, call_id, expected in (
        (second, "add", "已记账 12.5 元：午饭"), (third, "total", "合计 12.5 元"),
    ):
        result = request["messages"][-1]
        assert (result["role"], result["tool_call_id"], result["content"]) == (
            "tool", call_id, expected,
        )

    ledger = home.root / LEDGER / "data/ledger.jsonl"
    line, = ledger.read_text(encoding="utf-8").splitlines()
    assert json.loads(line) == {"amount": 12.5, "note": "午饭"}


def test_tutorial_plugin_tests_pass(tmp_path):
    _write_files(tmp_path)
    ledger = tmp_path / LEDGER / "data/ledger.jsonl"
    ledger.parent.mkdir()
    original = '{"amount":12.5,"note":"先试用"}\n'
    ledger.write_text(original, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", str(LEDGER / "test_ledger.py")],
        cwd=tmp_path, capture_output=True, text=True, timeout=8, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout
    assert ledger.read_text(encoding="utf-8") == original


async def test_restricted_user_cannot_use_ledger(rig):
    home, model = rig
    for args in _commands():
        if args[0] == "plugins":
            assert await asyncio.to_thread(main, args) == 0, args
    _, settings = next((info, body) for info, body in blocks("yaml") if info == "yaml")
    update_config(home, "tools", yaml.safe_load(settings)["tools"])
    config = load_config(home)
    assert config.owner_toolsets == ("plugin:ledger",)
    assert config.restricted_toolsets == ("todo",)

    model.script(reply("收到"))
    async with FakePionServer() as pion:
        configure_pion(home, pion)
        runtime = build_runtime(home)
        async with running(runtime):
            assert all(runtime.registry.get(name) is not None for name in TOOLS)
            pion.push_text("guest-chat", "guest", "你好")
            await wait_until(lambda: runtime.identity.pending("pion"))
            pending, = runtime.identity.pending("pion")
            runtime.identity.approve("pion", pending.code)
            assert runtime.identity.role("pion", "guest") is Role.RESTRICTED
            pion.push_text("guest-chat", "guest", "查看账本")
            await wait_until(lambda: any(msg["text"] == "收到" and msg["finished"]
                                         for msg in pion.messages))

    request, = model.requests
    assert request["messages"][-1]["content"] == "查看账本"
    assert _tool_names(request) == {"todo_list"}


def test_tutorial_survives_bad_input(tmp_path):
    _write_files(tmp_path)
    harness = load_plugin(tmp_path / LEDGER, home=tmp_path)
    ledger = harness.data_dir / "ledger.jsonl"
    original = '{"amount":4.25,"note":"早餐"}\n'
    ledger.write_text(original, encoding="utf-8")

    async def check_ledger():
        for args in ({"amount": "abc", "note": ""}, {"amount": -1, "note": "x"}):
            result = await harness.call_tool("ledger_add", args)
            assert json.loads(result) == {"error": "金额必须是有限的正数。"}
            assert ledger.read_text(encoding="utf-8") == original

        ledger.write_text(original + "{损坏\n" + '{"amount":8.25,"note":"午饭"}\n',
                          encoding="utf-8")
        assert await harness.call_tool("ledger_total", {}) == "合计 12.5 元，跳过了 1 行"

    asyncio.run(check_ledger())
