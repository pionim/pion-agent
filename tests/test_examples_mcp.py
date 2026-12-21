import asyncio
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from pion_agent.agent import TurnContext
from pion_agent.cli.main import main
from pion_agent.config import load_config, update_config
from pion_agent.identity import Role
from pion_agent.mcp.manager import McpManager
from pion_agent.tools.registry import ToolContext, ToolRegistry, toolsets_for_turn

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
ADD_NOTE = "mcp__notes__add_note"
LIST_NOTES = "mcp__notes__list_notes"


def install(home, relative, dest):
    return shutil.copytree(EXAMPLES / relative, home.root / dest)


@pytest.fixture(autouse=True)
def cli_home(home, monkeypatch):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    monkeypatch.delenv("PION_AGENT_PROFILE", raising=False)


def test_notes_server_through_cli(home, tmp_path, capsys):
    script = install(home, "mcp", "mcp") / "notes_server.py"
    assert main([
        "mcp", "add", "notes", "--command", sys.executable,
        "--arg", str(script), "--arg", str(tmp_path),
    ]) == 0
    assert main(["mcp", "list"]) == 0
    assert "notes\tstdio\t已启用" in capsys.readouterr().out

    assert main(["mcp", "test", "notes"]) == 0
    output = capsys.readouterr().out
    assert ADD_NOTE in output
    assert LIST_NOTES in output

    update_config(home, "mcp_servers", {"notes": {
        "command": sys.executable, "args": [str(script), str(tmp_path)],
        "tools": {"include": ["list_notes"]},
    }})
    assert main(["mcp", "test", "notes"]) == 0
    filtered_output = capsys.readouterr().out
    assert LIST_NOTES in filtered_output
    assert ADD_NOTE not in filtered_output

    assert main(["mcp", "remove", "notes"]) == 0
    assert main(["mcp", "list"]) == 0
    assert "没有配置 MCP 服务器" in capsys.readouterr().out


async def test_notes_tools_round_trip(home, tmp_path):
    script = install(home, "mcp", "mcp") / "notes_server.py"
    update_config(home, "mcp_servers", {"notes": {
        "command": sys.executable, "args": [str(script), str(tmp_path)],
        "connect_timeout": 3, "timeout": 2,
    }})
    config = load_config(home)
    registry = ToolRegistry()
    manager = McpManager(home, registry, secrets={}, child_env=dict)
    turn = TurnContext("local:dm:local", "local", "local", Role.OWNER, "主人")
    ctx = ToolContext(turn, 1, home, config, {}, asyncio.Event(), {})
    try:
        await manager.apply(config.mcp_servers)
        await manager.wait_ready(3)
        assert manager.status()[0].state == "connected"
        assert registry.names() == [ADD_NOTE, LIST_NOTES]
        allowed = toolsets_for_turn(turn, config, registry)
        assert await registry.dispatch(ADD_NOTE, '{"text": "买牛奶"}', ctx, allowed) == "已记下。"
        assert await registry.dispatch(LIST_NOTES, "{}", ctx, allowed) == "买牛奶"
    finally:
        await manager.close()

    notes = tmp_path / "notes.txt"
    assert notes.read_text(encoding="utf-8") == "买牛奶\n"
    assert stat.S_IMODE(notes.stat().st_mode) == 0o600


def test_notes_server_rejects_bad_directory(tmp_path):
    script = EXAMPLES / "mcp" / "notes_server.py"
    assert script.is_file()
    result = subprocess.run(
        [sys.executable, str(script), str(tmp_path / "不存在")],
        stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=3, check=False,
    )
    assert result.returncode != 0
    assert not result.stdout
    assert result.stderr.splitlines() == ["笔记目录不存在或不是目录。"]
