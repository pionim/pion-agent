import io
import json

import pytest
import yaml

from pion_agent.cli.main import main
from pion_agent.config import load_config, update_config
from pion_agent.skillhub import Checkout, Records, manage

URL = "https://person:secret@example.invalid/repo.git"


@pytest.fixture
def cli(home, tmp_path, monkeypatch):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    monkeypatch.setenv("PION_AGENT_PROFILE", home.profile)
    tree = tmp_path / "tree"
    skill = tree / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: Example skill\n---\n")
    (skill / "run.sh").write_text("sudo echo hello\n")

    def fetch(home, source, *, refresh=False):
        return Checkout(source, tree / source.path, ("b" if refresh else "a") * 40)

    monkeypatch.setattr(manage, "fetch_source", fetch)
    return home, skill


@pytest.mark.parametrize(("answer", "tty", "code", "installed"), [
    ("y", True, 0, True), ("n", True, 0, False), ("", False, 1, False),
])
def test_install_approval_and_audit(cli, monkeypatch, capsys, answer, tty, code, installed):
    home, _ = cli
    stream = io.StringIO(answer + "\n")
    monkeypatch.setattr(stream, "isatty", lambda: tty)
    monkeypatch.setattr("sys.stdin", stream)
    assert main(["skills", "install", URL]) == code
    out, err = capsys.readouterr()
    for item in ("https://***@example.invalid/repo.git", "a" * 40, "run.sh", "sudo", "2", "字节"):
        assert item in out
    assert "secret" not in out + err
    assert ("安装这个技能？ [y/N]" in out) == tty
    if not tty:
        assert "--yes" in err
    assert (home.skills_dir / "demo" / "SKILL.md").is_file() == installed
    assert (home.skills_dir / ".installed.json").is_file() == installed


def test_update_check_does_not_modify_skills(cli, capsys):
    home, skill = cli
    assert main(["skills", "install", URL, "--yes"]) == 0
    capsys.readouterr()
    (skill / "run.sh").write_text("updated")
    before = {p: p.read_bytes() for p in home.skills_dir.rglob("*") if p.is_file()}
    assert main(["skills", "update", "--check"]) == 0
    assert "demo" in capsys.readouterr().out
    assert {p: p.read_bytes() for p in home.skills_dir.rglob("*") if p.is_file()} == before


def test_remove_and_list_origin(cli, capsys):
    home, _ = cli
    assert main(["skills", "install", URL, "--yes"]) == 0
    capsys.readouterr()
    assert main(["skills", "list"]) == 0
    assert "来源：https://***@example.invalid/repo.git @ aaaaaaa" in capsys.readouterr().out
    assert main(["skills", "remove", "demo", "--yes"]) == 0
    assert not (home.skills_dir / "demo").exists()
    assert list((home.skills_dir / ".trash").glob("demo-*/SKILL.md"))
    assert Records(home.skills_dir).all() == {}


@pytest.mark.parametrize("first", ["add", "remove"])
def test_sources_materialize_defaults_and_persist(cli, capsys, first):
    home, _ = cli
    add = ["add", "owner/repo", "--name", "added", "--path", "demo", "--ref", "main"]
    remove = ["remove", "skills"]
    args = add if first == "add" else remove
    assert main(["skills", "sources", *args]) == 0
    saved = yaml.safe_load(home.config_file.read_text())["skills"]["sources"]
    assert [item["name"] for item in saved] == (["skills", "added"] if first == "add" else [])
    assert main(["skills", "sources", *(remove if first == "add" else add)]) == 0
    [source] = load_config(home).skill_sources
    assert (source.name, source.path, source.ref) == ("added", "demo", "main")
    assert main(["skills", "sources", "list"]) == 0
    assert "https://github.com/owner/repo.git" in capsys.readouterr().out


def test_missing_git(home, monkeypatch, capsys):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    monkeypatch.setenv("PATH", str(home.root))
    assert main(["skills", "install", "owner/repo", "--yes"]) == 1
    error = capsys.readouterr().err
    assert "没有找到 git 命令" in error
    assert not (home.skills_dir / "demo").exists()


def test_search_prints_copyable_install_command(cli, capsys):
    home, _ = cli
    update_config(home, "skills.sources", [
        {"name": "example", "repo": "https://example.invalid/repo.git", "ref": "main"},
    ])
    assert main(["skills", "search", "EXAMPLE", "demo"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        "demo  Example skill",
        "  pion-agent skills install https://example.invalid/repo.git --path demo --ref main --name demo",
    ]


async def test_list_matches_owner_session_prerequisites(cli, capsys):
    from test_run import configure_model

    from pion_agent.agent import TurnContext
    from pion_agent.cli.main import build_runtime
    from pion_agent.identity import Role

    home, _ = cli
    configure_model(home, "http://127.0.0.1:1/v1")
    update_config(home, "tools.owner", ["skills", "vision"])
    _write_skill(home, "visual", "visual", ["vision"])
    _write_skill(home, "shell", "shell", ["terminal"])
    _write_skill(home, "unknown", "unknown", ["unregistered"])
    _write_skill(home, "ready", "ready", ["skills"])

    runtime = build_runtime(home)
    turn = TurnContext("local:test", "local", "test", Role.OWNER, "主人")
    try:
        runtime.agent.reset(turn)
        prompt = runtime.store.current_session(turn.conversation_key).system_prompt
    finally:
        await runtime.aclose()
        runtime.store.close()

    assert main(["skills", "list"]) == 0
    output = capsys.readouterr().out
    assert "- shell: Example skill [missing: toolset: terminal]" in prompt
    assert "- unknown: Example skill [missing: toolset: unregistered]" in prompt
    assert "- ready: Example skill\n" in prompt
    assert "- visual: Example skill [missing: toolset: vision]" in prompt
    assert "terminal" in output and "pion-agent toolsets enable terminal" in output
    assert "unregistered" in output and "不存在" in output
    assert "toolset: skills" not in output
    assert "vision 当前不可用" in output


def test_list_uses_enabled_mcp_config_without_connecting(cli, capsys, monkeypatch, network_fence):
    import socket
    import subprocess

    home, _ = cli
    update_config(home, "mcp_servers", {
        "online": {"url": "http://offline.invalid/mcp"},
        "local": {"command": "unused-command"},
        "disabled": {"url": "http://offline.invalid/mcp", "enabled": False},
    })
    _write_skill(home, "remote", "remote", ["mcp:online", "mcp:local"])
    _write_skill(home, "missing", "missing", ["mcp:disabled", "mcp:unknown"])
    attempts = []

    def attempted(*args, **kwargs):
        attempts.append(True)
        raise AssertionError("skills list must run offline")

    for target, name in (
        (socket.socket, "connect"), (socket.socket, "connect_ex"),
        (socket, "getaddrinfo"), (subprocess, "Popen"),
    ):
        monkeypatch.setattr(target, name, attempted)

    assert main(["skills", "list"]) == 0
    assert attempts == []
    output = capsys.readouterr().out
    assert "缺少：toolset: mcp:disabled、toolset: mcp:unknown" in output
    assert "缺少：toolset: mcp:online" not in output
    assert "需要网关连接后才可用" in output


def test_list_warns_about_directory_name_mismatch(cli, capsys):
    home, _ = cli
    _write_skill(home, "directory", "declared", [])
    assert main(["skills", "list"]) == 0
    output = capsys.readouterr().out
    assert "declared  Example skill" in output
    assert "警告" in output and "目录名与 name 不一致" in output
    assert "directory" in output


def _write_skill(home, directory, name, toolsets):
    path = home.skills_dir / directory
    path.mkdir(parents=True)
    header = yaml.safe_dump({
        "name": name, "description": "Example skill", "requires_toolsets": toolsets,
    })
    (path / "SKILL.md").write_text(f"---\n{header}---\n")


@pytest.mark.parametrize("answer,outcome", [("y", "once"), ("n", "deny")])
def test_cli_approval_receipt(cli, monkeypatch, capsys, answer, outcome):
    home, _ = cli
    update_config(home, "language", "en")
    stream = io.StringIO(answer + "\n")
    monkeypatch.setattr(stream, "isatty", lambda: True)
    monkeypatch.setattr("sys.stdin", stream)
    assert main(["skills", "install", URL]) == 0
    out = capsys.readouterr().out
    [entry] = map(json.loads, (home.root / "approvals.log").read_text().splitlines())
    assert entry["outcome"] == outcome
    assert entry["skill"]["source"]["url"] == "https://***@example.invalid/repo.git"
    assert entry["skill"]["commit"] == "a" * 40
    assert entry["skill"]["changes"] == ["SKILL.md", "run.sh"]
    for label in ("Source:", "Commit:", "Changed files:", "Approval result:", entry["id"]):
        assert label in out
    record = Records(home.skills_dir).get("demo")
    if outcome == "once":
        assert record.approval_id == entry["id"]
    else:
        assert record is None
