import os
from stat import S_IMODE

import pytest
import yaml

from pion_agent.errors import UserFacingError
from pion_agent.lock import GatewayLock
from pion_agent.paths import resolve_home


@pytest.fixture
def env(tmp_path):
    return {"PION_AGENT_HOME": str(tmp_path / "home")}


def test_list_includes_default_first(env):
    from pion_agent.profiles import list_profiles

    root = resolve_home(env=env).root
    assert [(p.name, p.home.root, p.configured, p.running_pid) for p in list_profiles(env)] == [
        ("default", root, False, None),
    ]
    assert not root.exists()
    for name in ("z", "a", "Invalid", ".hidden", "default"):
        (root / "profiles" / name).mkdir(parents=True)
    (root / "profiles" / "file").touch()
    (root / "profiles" / "alias").symlink_to(root / "profiles" / "z")
    home = resolve_home("a", env)
    home.config_file.write_text("models: {chat: {provider: local, model: example}}\n")
    lock = GatewayLock(home.lock_file)
    lock.acquire()
    try:
        assert [(p.name, p.configured, p.running_pid) for p in list_profiles(env)] == [
            ("default", False, None), ("a", True, os.getpid()), ("z", False, None),
        ]
    finally:
        lock.release()


def test_create_and_duplicates(env):
    from pion_agent.profiles import create_profile

    home = create_profile("work", env)
    assert home == resolve_home("work", env)
    for directory in (home.root, home.root.parent, home.memories_dir, home.skills_dir):
        assert directory.is_dir()
        assert S_IMODE(directory.stat().st_mode) == 0o700
    assert not home.config_file.exists()
    assert not home.env_file.exists()
    assert not home.state_db.exists()
    with pytest.raises(UserFacingError, match="已存在"):
        create_profile("work", env)


@pytest.mark.parametrize("name", ["default", "../escape", "-flag", "UP", "", "a" * 65])
def test_invalid_and_reserved_names(env, name):
    from pion_agent.profiles import create_profile

    with pytest.raises(UserFacingError):
        create_profile(name, env)
    assert not resolve_home(env=env).root.exists()


def test_clone_copies_only_settings(home, env):
    from pion_agent.profiles import clone_profile

    home.config_file.write_text("agent: {max_iterations: 42}\n")
    copied = (".env", "SOUL.md", "skills/one/SKILL.md", "skills/.installed.json", "plugins/p/code.py")
    omitted = (
        "skills/.trash/old/SKILL.md", "skills/.staging-ab/new", "state.db", "pairing/owners.json",
        "cron/jobs.json", "platforms/pion/cursor", "inbox/image", "outbox/output", "api_keys.json",
        "browser/state.json", "logs/run.log", "cache/data", "run/socket", "gateway.lock",
        "memories/MEMORY.md",
    )
    for path in copied + omitted:
        item = home.root / path
        item.parent.mkdir(parents=True, exist_ok=True)
        item.write_text(path)
    lock = GatewayLock(home.lock_file)
    lock.acquire()
    try:
        target, _ = clone_profile("default", "copy", env=env)
        assert target == resolve_home("copy", env)
        assert yaml.safe_load(target.config_file.read_text())["agent"] == {"max_iterations": 42}
        assert S_IMODE(target.config_file.stat().st_mode) == 0o600
        for path in copied:
            item = target.root / path
            assert item.read_text() == path
            assert S_IMODE(item.stat().st_mode) == 0o600
        for path in omitted:
            assert not (target.root / path).exists(), path
    finally:
        lock.release()


def test_clone_disables_channels_and_api(home, env):
    from pion_agent.profiles import clone_profile

    settings = {
        "channels": {
            name: {"enabled": True} for name in ("pion", "telegram", "feishu", "api", "custom")
        },
        "plugins": {"enabled": ["custom"], "config": {"custom": {"enabled": True}}},
        "home_chat": {"channel": "pion", "chat_id": "one"},
    }
    home.config_file.write_text(yaml.safe_dump(settings))
    target, hints = clone_profile("default", "copy", env=env)
    new = yaml.safe_load(target.config_file.read_text())
    for name in ("pion", "telegram", "feishu", "api"):
        assert new["channels"][name]["enabled"] is False
    assert new["channels"]["custom"] == {"enabled": True}
    assert new["plugins"] == settings["plugins"]
    assert "home_chat" not in new
    assert yaml.safe_load(home.config_file.read_text()) == settings
    assert any("渠道已关闭" in hint and "机器人凭据" in hint for hint in hints)
    assert any("没有主人" in hint and "--profile copy owner add" in hint for hint in hints)


def test_clone_with_memory(home, env):
    from pion_agent.profiles import clone_profile

    home.memory_file.write_text("memory")
    home.user_file.write_text("user")
    target, _ = clone_profile("default", "copy", with_memory=True, env=env)
    assert target.memory_file.read_text() == "memory"
    assert target.user_file.read_text() == "user"
    assert not target.config_file.exists()


def test_clone_does_not_follow_symlinks(home, env, tmp_path):
    from pion_agent.profiles import clone_profile

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("secret")
    home.config_file.symlink_to(outside / "secret")
    home.env_file.symlink_to(outside / "secret")
    home.soul_file.symlink_to(outside / "missing")
    home.skills_dir.rmdir()
    home.skills_dir.symlink_to(outside)
    (home.plugins_dir / "nested").symlink_to(outside, target_is_directory=True)
    (home.plugins_dir / "file").symlink_to(outside / "secret")
    target, _ = clone_profile("default", "copy", with_memory=True, env=env)
    for path in (target.config_file, target.env_file, target.soul_file):
        assert not path.exists() and not path.is_symlink()
    assert list(target.skills_dir.iterdir()) == []
    assert list(target.plugins_dir.iterdir()) == []
    alias = target.root.parent / "alias"
    alias.symlink_to(outside, target_is_directory=True)
    with pytest.raises(UserFacingError):
        clone_profile("alias", "other", env=env)


def test_clone_failure_leaves_nothing(home, env):
    from pion_agent.profiles import clone_profile, create_profile

    existing = create_profile("keep", env)
    existing.soul_file.write_text("keep")
    home.env_file.write_text("TEST_SECRET=private")
    home.config_file.write_text("[invalid")
    with pytest.raises(UserFacingError, match="config.yaml"):
        clone_profile("default", "broken", env=env)
    assert list(existing.root.parent.iterdir()) == [existing.root]
    assert existing.soul_file.read_text() == "keep"
    assert home.config_file.read_text() == "[invalid"


def test_delete_refuses_default_running_and_service(env):
    from pion_agent.profiles import create_profile, delete_profile

    with pytest.raises(UserFacingError, match="default"):
        delete_profile("default", env=env)
    with pytest.raises(UserFacingError, match="不存在"):
        delete_profile("missing", env=env)
    home = create_profile("work", env)
    lock = GatewayLock(home.lock_file)
    lock.acquire()
    try:
        with pytest.raises(UserFacingError, match=f"运行.*{os.getpid()}"):
            delete_profile("work", env=env)
        os.truncate(home.lock_file, 0)
        with pytest.raises(UserFacingError, match="运行"):
            delete_profile("work", env=env)
        assert home.root.is_dir()
    finally:
        lock.release()
    with pytest.raises(UserFacingError, match="--profile work service uninstall"):
        delete_profile("work", env=env, service_installed=lambda name: name == "work")
    assert home.root.is_dir()


def test_delete_removes_tree(env, tmp_path):
    from pion_agent.profiles import create_profile, delete_profile

    home = create_profile("work", env)
    other = create_profile("keep", env)
    (home.skills_dir / "external").symlink_to(tmp_path, target_is_directory=True)
    home.env_file.write_text("TEST_SECRET=value")
    delete_profile("work", env=env)
    assert not home.root.exists()
    assert other.root.is_dir()


def test_gateway_pid_does_not_take_lock(home):
    from pion_agent.lock import gateway_pid

    assert gateway_pid(home.lock_file) is None
    assert not home.lock_file.exists()
    first = GatewayLock(home.lock_file)
    second = GatewayLock(home.lock_file)
    first.acquire()
    try:
        assert gateway_pid(home.lock_file) == os.getpid()
        os.truncate(home.lock_file, 0)
        assert gateway_pid(home.lock_file) == 0
    finally:
        first.release()
    home.lock_file.write_text(str(os.getpid()))
    assert gateway_pid(home.lock_file) is None
    assert home.lock_file.read_text() == str(os.getpid())
    try:
        second.acquire()
    finally:
        second.release()


def test_commands_ignore_selected_profile(env):
    from pion_agent.profiles import base_root, create_profile, list_profiles

    selected = env | {"PION_AGENT_PROFILE": "x"}
    assert base_root(selected) == resolve_home(env=env).root
    assert list_profiles(selected) == list_profiles(env)
    assert create_profile("work", selected) == resolve_home("work", env)
    assert list_profiles(selected) == list_profiles(env)
