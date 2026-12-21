import socket
import stat

import pytest

from pion_agent.errors import UserFacingError
from pion_agent.paths import DEFAULT_PROFILE, resolve_home


def test_default_home_is_under_user_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PION_AGENT_HOME", str(tmp_path / "ignored"))
    monkeypatch.setenv("PION_AGENT_PROFILE", "ignored")
    home = resolve_home(env={})
    assert home.root == tmp_path / ".pion-agent"
    assert home.profile == DEFAULT_PROFILE == "default"


def test_env_overrides_root(tmp_path, monkeypatch):
    monkeypatch.setenv("PION_AGENT_HOME", str(tmp_path / "x"))
    monkeypatch.delenv("PION_AGENT_PROFILE", raising=False)
    home = resolve_home()
    assert home.root == tmp_path / "x"
    assert home.profile == "default"
    assert resolve_home(env={"PION_AGENT_HOME": str(tmp_path / "y")}).root == tmp_path / "y"


def test_named_profile_lives_under_profiles(tmp_path):
    base = tmp_path / "pion"
    home = resolve_home("work", env={"PION_AGENT_HOME": str(base)})
    assert home.root == base / "profiles" / "work"
    assert home.state_db == base / "profiles" / "work" / "state.db"

    home.ensure()
    for directory in (base, base / "profiles", home.root):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_argument_beats_env_profile(tmp_path):
    env = {"PION_AGENT_HOME": str(tmp_path), "PION_AGENT_PROFILE": "a"}
    assert resolve_home("b", env=env).profile == "b"
    assert resolve_home(None, env=env).profile == "a"


@pytest.mark.parametrize("bad", ["", "../x", "A", "a b", "-a", "a/b", "a\n", "a" * 65])
def test_bad_profile_name_is_rejected(bad, tmp_path):
    env = {"PION_AGENT_HOME": str(tmp_path), "PION_AGENT_PROFILE": "work"}
    with pytest.raises(UserFacingError) as error:
        resolve_home(bad, env=env)
    assert str(error.value) == (
        f"profile 名只能包含小写字母、数字、连字符和下划线，且以字母或数字开头：{bad}"
    )


def test_ensure_creates_private_dirs(home):
    assert home.config_file == home.root / "config.yaml"
    assert home.env_file == home.root / ".env"
    assert home.soul_file == home.root / "SOUL.md"
    assert home.lock_file == home.root / "gateway.lock"
    assert home.pairing_dir == home.root / "pairing"
    assert home.inbox_dir == home.root / "inbox"
    assert home.outbox_dir == home.root / "outbox"
    assert home.platform_dir("pion") == home.root / "platforms" / "pion"
    assert home.platform_dir("other") == home.root / "platforms" / "other"

    for directory in (
        home.root,
        home.pairing_dir,
        home.inbox_dir,
        home.outbox_dir,
        home.root / "platforms",
        home.platform_dir("pion"),
    ):
        assert directory.is_dir()
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_network_fence_blocks_outside_hosts():
    with pytest.raises(AssertionError, match=r"^测试中出现了对外连接: example\.com$"):
        socket.getaddrinfo("example.com", 443)
    assert socket.getaddrinfo("127.0.0.1", 80)[0][4][0] == "127.0.0.1"

    with socket.socket() as client:
        client.settimeout(2)
        with pytest.raises(AssertionError, match=r"^测试中出现了对外连接: 192\.0\.2\.1$"):
            client.connect(("192.0.2.1", 443))

        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            client.connect(listener.getsockname())
            connection, address = listener.accept()
            with connection:
                assert address[0] == "127.0.0.1"


def test_home_has_memory_and_skill_paths(tmp_path):
    home = resolve_home("work", env={"PION_AGENT_HOME": str(tmp_path)})
    root = tmp_path / "profiles" / "work"
    assert home.memories_dir == root / "memories"
    assert home.memory_file == root / "memories" / "MEMORY.md"
    assert home.user_file == root / "memories" / "USER.md"
    assert home.skills_dir == root / "skills"

    home.ensure()
    for directory in (home.memories_dir, home.skills_dir):
        assert directory.is_dir()
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_platform_dirs_created(tmp_path):
    home = resolve_home("work", env={"PION_AGENT_HOME": str(tmp_path)})
    home.ensure()

    for channel in ("pion", "telegram", "feishu"):
        directory = home.platform_dir(channel)
        assert directory == tmp_path / "profiles" / "work" / "platforms" / channel
        assert directory.is_dir()
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
