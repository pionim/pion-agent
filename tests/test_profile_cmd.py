import io
import os
import sys

import pytest

from pion_agent.cli.main import main
from pion_agent.lock import GatewayLock
from pion_agent.profiles import create_profile


@pytest.fixture
def env(home, monkeypatch):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    return {"PION_AGENT_HOME": str(home.root)}


def test_profile_list(env, home, monkeypatch, capsys):
    new = create_profile("work", env)
    new.config_file.write_text("models: {chat: {provider: local, model: example}}\n")
    lock = GatewayLock(new.lock_file)
    monkeypatch.setenv("PION_AGENT_PROFILE", "ignored")
    lock.acquire()
    try:
        assert main(["--profile", "also-ignored", "profile", "list"]) == 0
        default, work = capsys.readouterr().out.splitlines()
        assert "default" in default and str(home.root) in default and "未配置" in default
        assert "work" in work and str(new.root) in work and "已配置" in work
        assert f"进程号 {os.getpid()}" in work
        assert not (home.root / "profiles" / "ignored").exists()
    finally:
        lock.release()


def test_profile_create(home, env, capsys):
    assert main(["profile", "create", "work"]) == 0
    output = capsys.readouterr().out
    target = home.root / "profiles" / "work"
    assert str(target) in output
    assert "pion-agent --profile work setup" in output
    assert (target / "skills").is_dir()
    assert not (target / "config.yaml").exists()


def test_profile_clone_prints_hints(home, env, capsys):
    home.memory_file.write_text("memory")
    assert main(["profile", "clone", "default", "work", "--with-memory"]) == 0
    output = capsys.readouterr().out
    target = home.root / "profiles" / "work"
    assert str(target) in output
    assert "渠道已关闭" in output and "机器人凭据" in output
    assert "没有主人" in output and "pion-agent --profile work owner add" in output
    assert (target / "memories" / "MEMORY.md").read_text() == "memory"


def test_profile_show(env, capsys):
    home = create_profile("work", env)
    home.config_file.write_text(
        "models: {chat: {provider: local, model: example}}\n"
        "channels: {pion: {enabled: true}, api: {enabled: true}, telegram: {enabled: false}}\n"
    )
    skill = home.skills_dir / "example"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: example\ndescription: Example\n---\n")
    home.state_db.write_bytes(b"x" * 123)
    assert main(["profile", "show", "work"]) == 0
    output = capsys.readouterr().out
    assert str(home.root) in output
    assert "local" in output and "example" in output
    assert "pion" in output and "api" in output and "telegram" not in output
    assert "技能数：1" in output
    assert "123 字节" in output


class _Terminal(io.StringIO):
    def isatty(self):
        return True


def test_profile_delete_confirms_exact_name(env, monkeypatch, capsys):
    home = create_profile("work", env)
    monkeypatch.setattr(sys, "stdin", _Terminal("work\n"))
    assert main(["profile", "delete", "work"]) == 0
    output = capsys.readouterr().out
    for text in ("work", "配置", "密钥", "记忆", "会话", "不可恢复", "已删除"):
        assert text in output
    assert not home.root.exists()


def test_profile_delete_rejects_different_input(env, monkeypatch, capsys):
    home = create_profile("work", env)
    monkeypatch.setattr(sys, "stdin", _Terminal("work \n"))
    assert main(["profile", "delete", "work"]) != 0
    assert "取消" in capsys.readouterr().err
    assert home.root.is_dir()


def test_profile_delete_noninteractive(env, monkeypatch, capsys):
    home = create_profile("work", env)
    stdin = io.StringIO("work\n")
    monkeypatch.setattr(sys, "stdin", stdin)
    assert main(["profile", "delete", "work"]) != 0
    assert "非交互" in capsys.readouterr().err
    assert stdin.tell() == 0
    assert home.root.is_dir()


def test_profile_delete_yes_noninteractive(env, monkeypatch, capsys):
    home = create_profile("work", env)
    stdin = io.StringIO()
    monkeypatch.setattr(sys, "stdin", stdin)
    assert main(["profile", "delete", "work", "--yes"]) == 0
    assert "已删除" in capsys.readouterr().out
    assert not home.root.exists()
