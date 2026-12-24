from importlib.metadata import version

import pytest

from pion_agent.cli.main import main
from pion_agent.config import ModelRef, load_config, set_secret, update_config
from pion_agent.identity import Identity, Role
from pion_agent.paths import resolve_home


@pytest.fixture(autouse=True)
def cli_home(home, monkeypatch):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    monkeypatch.delenv("PION_AGENT_PROFILE", raising=False)


def _request(home, user_id="user-1", name="小明", channel="fake"):
    code = Identity(home.pairing_dir).request_code(channel, user_id, name, "chat")
    assert code is not None
    return code


def test_version_exits_without_resolving_home(monkeypatch, capsys):
    def unexpected_home(*args):
        pytest.fail("version must not resolve the configuration directory")

    monkeypatch.setattr("pion_agent.cli.main.resolve_home", unexpected_home)
    assert main(["--version"]) == 0
    captured = capsys.readouterr()
    assert captured.out == f"pion-agent {version('pion-agent')}\n"
    assert captured.err == ""


def test_no_command_prints_help_and_returns_2(capsys, home):
    update_config(home, "language", "zh")
    assert main([]) == 2
    out = capsys.readouterr().out
    assert all(word in out for word in ("用法", "--profile", "chat", "pairing", "owner", "model"))
    assert all(word in out for word in ("setup", "doctor", "run"))


def test_user_facing_error_is_one_line_no_traceback(home, capsys):
    home.config_file.write_text("providers: [", encoding="utf-8")
    assert main(["model"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "config.yaml 格式有误" in captured.err
    assert "Traceback" not in captured.err
    assert len(captured.err.splitlines()) == 1


def test_pairing_list_empty(capsys):
    assert main(["pairing", "list"]) == 0
    assert capsys.readouterr().out.strip() == "没有待批准的配对，也没有已批准的用户。"


def test_pairing_approve_and_list(home, capsys):
    code = _request(home)
    _request(home, "other-user", "小红", "other")
    assert main(["pairing", "list", "fake"]) == 0
    pending = capsys.readouterr().out.split("已批准", 1)[0]
    assert "待批准" in pending
    assert all(word in pending for word in ("fake", "小明", "user-1", code, "60 分钟"))
    assert "other-user" not in pending

    assert main(["pairing", "approve", "fake", code]) == 0
    assert "已批准 小明（fake）。" in capsys.readouterr().out
    assert main(["pairing", "list", "fake"]) == 0
    out = capsys.readouterr().out
    approved = out.split("已批准", 1)[1]
    assert all(word in approved for word in ("fake", "小明", "user-1", "受限用户"))
    assert code not in out
    assert Identity(home.pairing_dir).role("fake", "user-1") is Role.RESTRICTED

    assert main(["pairing", "revoke", "fake", "user-1"]) == 0
    assert "已撤销 user-1（fake）。" in capsys.readouterr().out
    assert Identity(home.pairing_dir).role("fake", "user-1") is Role.UNKNOWN


def test_pairing_approve_owner_flag(home, capsys):
    assert main(["pairing", "approve", "fake", _request(home), "--owner"]) == 0
    assert "已批准 小明（fake），并指定为主人。" in capsys.readouterr().out
    assert main(["owner", "list"]) == 0
    assert capsys.readouterr().out.split() == ["fake", "小明", "user-1"]


def test_pairing_approve_bad_code_returns_1(capsys):
    assert main(["pairing", "approve", "fake", "bad"]) == 1
    assert "配对码无效或已过期" in capsys.readouterr().err


def test_pairing_revoke_unknown_returns_1(capsys):
    assert main(["pairing", "revoke", "fake", "unknown"]) == 1
    assert "没有找到已批准的用户：unknown" in capsys.readouterr().err


def test_owner_add_requires_approved_user(home, capsys):
    assert main(["owner", "add", "fake", "user-1"]) == 1
    assert "还没有获得批准" in capsys.readouterr().err
    assert Identity(home.pairing_dir).owners() == []


def test_owner_add_then_remove(home, capsys):
    identity = Identity(home.pairing_dir)
    identity.approve("fake", _request(home))
    assert main(["owner", "add", "fake", "user-1"]) == 0
    assert "已把 user-1（fake）指定为主人。" in capsys.readouterr().out
    assert identity.role("fake", "user-1") is Role.OWNER
    assert main(["owner", "remove", "fake", "user-1"]) == 0
    assert "已移除 user-1（fake）的主人身份。" in capsys.readouterr().out
    assert identity.role("fake", "user-1") is Role.RESTRICTED
    assert main(["owner", "remove", "fake", "user-1"]) == 0
    assert "user-1 不是主人。" in capsys.readouterr().out
    assert main(["owner", "list"]) == 0
    assert "还没有指定主人。本机终端里的对话始终是主人。" in capsys.readouterr().out


@pytest.mark.parametrize("empty_process_key", [False, True])
def test_model_add_provider_then_set(home, capsys, monkeypatch, empty_process_key):
    key = "sk-test-should-never-print"
    monkeypatch.delenv("CUSTOM_KEY", raising=False)
    if empty_process_key:
        monkeypatch.setenv("CUSTOM_KEY", "")
    set_secret(home, "CUSTOM_KEY", key)
    env_before = home.env_file.read_bytes()
    assert main([
        "model", "add-provider", "custom", "--base-url", "http://127.0.0.1:1/v1",
        "--api-key-env", "CUSTOM_KEY", "--model", "test-model", "--model", "backup",
    ]) == 0
    assert main(["model", "set", "custom", "test-model"]) == 0
    assert main(["model", "fallback", "custom", "backup"]) == 0
    assert main(["model"]) == 0
    captured = capsys.readouterr()
    assert "已找到密钥" in captured.out and "CUSTOM_KEY" in captured.out
    assert "请把密钥写入" not in captured.out
    assert "对话模型已改为 custom/test-model。" in captured.out
    assert "对话模型：custom/test-model" in captured.out
    assert "候补模型：custom/backup" in captured.out
    assert "custom：test-model、backup" in captured.out
    assert key not in captured.out + captured.err + home.config_file.read_text()
    assert home.env_file.read_bytes() == env_before
    config = load_config(home)
    assert config.chat == ModelRef("custom", "test-model")
    assert config.fallback == ModelRef("custom", "backup")
    assert main(["model", "fallback", "--clear"]) == 0
    assert load_config(home).fallback is None


@pytest.mark.parametrize("process_key", [None, "", "test-process-secret"],
                         ids=["missing", "empty", "present"])
def test_model_add_provider_checks_process_key(home, capsys, monkeypatch, process_key):
    monkeypatch.delenv("CUSTOM_KEY", raising=False)
    if process_key is not None:
        monkeypatch.setenv("CUSTOM_KEY", process_key)
    assert main([
        "model", "add-provider", "custom", "--base-url", "http://127.0.0.1:1/v1",
        "--api-key-env", "CUSTOM_KEY",
    ]) == 0
    captured = capsys.readouterr()
    if process_key:
        assert "已找到密钥" in captured.out and "CUSTOM_KEY" in captured.out
        assert "请把密钥写入" not in captured.out
        assert process_key not in captured.out + captured.err + home.config_file.read_text()
    else:
        assert f"请把密钥写入 {home.env_file} 的 CUSTOM_KEY。" in captured.out


@pytest.mark.parametrize(("action", "role"), [
    (["set"], "chat"), (["fallback"], "fallback"), (["use", "image"], "image"),
])
def test_model_selection_registers_model_and_preserves_metadata(home, action, role):
    provider = "custom.example"
    assert main([
        "model", "add-provider", provider, "--base-url", "http://127.0.0.1:1/v1",
        "--api-key-env", "CUSTOM_KEY",
    ]) == 0
    assert main(["model", *action, provider, "new.model"]) == 0
    config = load_config(home)
    assert config.raw["models"][role] == {"provider": provider, "model": "new.model"}
    assert "new.model" in config.providers[provider].models
    providers = config.raw["providers"]
    metadata = {"context_window": 32000, "vision": True}
    providers[provider]["models"]["new.model"] = metadata
    update_config(home, "providers", providers)
    assert main(["model", *action, provider, "new.model"]) == 0
    assert load_config(home).raw["providers"][provider]["models"]["new.model"] == metadata


def test_model_set_unknown_provider_returns_1(home, capsys):
    assert main(["model", "set", "unknown", "test-model"]) == 1
    assert "不存在的服务商：unknown" in capsys.readouterr().err
    assert load_config(home).chat is None


def test_profile_flag_isolates_state(home, capsys):
    profile = resolve_home("a")
    assert main(["--profile", "a", "pairing", "approve", "fake", _request(profile)]) == 0
    capsys.readouterr()
    assert main(["--profile", "a", "pairing", "list"]) == 0
    assert "user-1" in capsys.readouterr().out
    assert main(["pairing", "list"]) == 0
    assert "没有待批准的配对，也没有已批准的用户。" in capsys.readouterr().out


def test_runtime_without_chat_uses_configured_allow_users(home):
    from pion_agent.cli.main import build_runtime

    update_config(home, "channels.pion.allow_users", ["allowed"])
    runtime = build_runtime(home)
    try:
        assert runtime.home == home
        assert runtime.model is None
        assert runtime.agent is None
        assert runtime.identity.role("pion", "allowed") is Role.RESTRICTED
    finally:
        runtime.store.close()


def test_registry_has_memory_skill_search_tools():
    from pion_agent.tools import build_registry

    registry = build_registry()
    expected = {
        "memory": "memory", "skills_list": "skills", "skill_view": "skills",
        "skill_manage": "skills", "session_search": "session_search",
    }
    assert {name: registry.get(name).toolset for name in expected if registry.get(name)} == expected
    assert set(expected.values()) <= set(registry.toolsets())


def test_skills_list_command_empty(home, capsys):
    assert main(["skills", "list"]) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == f"还没有技能。把技能目录放进 {home.skills_dir} 即可。"
    assert captured.err == ""
    assert not home.state_db.exists()


def test_skills_list_command_shows_missing_and_broken(home, capsys, monkeypatch):
    monkeypatch.setenv("PION_TEST_SKILL_PROCESS", "process-secret")
    monkeypatch.delenv("PION_TEST_SKILL_FILE", raising=False)
    monkeypatch.delenv("PION_TEST_SKILL_MISSING", raising=False)
    set_secret(home, "PION_TEST_SKILL_FILE", "file-secret")
    update_config(home, "tools.owner", ["web"])
    skill = home.skills_dir / "weekly-report"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: weekly-report\ndescription: 编写周报\n"
        "required_environment_variables: [PION_TEST_SKILL_PROCESS, "
        "PION_TEST_SKILL_FILE, PION_TEST_SKILL_MISSING]\n"
        "requires_toolsets: [memory]\n---\n"
    )
    broken = home.skills_dir / "broken"
    broken.mkdir()
    (broken / "SKILL.md").write_text("没有 YAML 头")

    assert main(["skills", "list"]) == 0
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert lines[0] == "weekly-report  编写周报"
    assert lines[1].startswith("  缺少：")
    assert "PION_TEST_SKILL_MISSING" in lines[1]
    assert "toolset: memory" in lines[1]
    assert "pion-agent toolsets enable memory" in lines[2]
    assert "无法加载" in lines[3]
    assert "broken" in lines[4] and "frontmatter" in lines[4]
    assert all(word not in captured.out for word in (
        "PION_TEST_SKILL_PROCESS", "PION_TEST_SKILL_FILE",
        "process-secret", "file-secret",
    ))
    assert captured.err == ""


def test_pairing_list_shows_groups(home, capsys):
    identity = Identity(home.pairing_dir)
    code = identity.request_group_code("fake", "g1", "待批准群名")
    assert main(["pairing", "list", "fake"]) == 0
    out = capsys.readouterr().out
    pending = out.split("待批准的群", 1)[1].split("已批准的群", 1)[0]
    assert all(word in pending for word in ("待批准群名", "fake", "g1", code, "60 分钟"))
    assert main(["pairing", "approve", "fake", code]) == 0
    approval = capsys.readouterr().out.splitlines()
    assert approval == ["已批准群 待批准群名（fake）。", "群工具集：web", "技能：全部"]
    assert main(["pairing", "list", "fake"]) == 0
    out = capsys.readouterr().out
    approved = out.split("已批准的群", 1)[1]
    assert all(word in approved for word in ("待批准群名", "fake", "g1"))
    assert code not in out


def test_pairing_revoke_group(home, capsys):
    identity = Identity(home.pairing_dir)
    identity.approve("fake", _request(home, user_id="g1"))
    code = identity.request_group_code("fake", "g1", "测试群")
    identity.approve("fake", code)
    assert main(["pairing", "revoke", "fake", "g1", "--group"]) == 0
    assert capsys.readouterr().out.strip() == "已撤销群 g1（fake）。"
    assert not identity.group_approved("fake", "g1")
    assert identity.role("fake", "g1") is Role.RESTRICTED
    assert main(["pairing", "revoke", "fake", "g1", "--group"]) == 1
    assert "没有找到已批准的群：g1" in capsys.readouterr().err


@pytest.mark.parametrize(("saved", "preferred", "locale", "expected"), [
    ("zh", "en", "C", "还没有配置对话模型，请运行 pion-agent setup"),
    ("en", "zh", "zh_CN.UTF-8", "No chat model is configured."),
    (None, "zh", "C", "还没有配置对话模型，请运行 pion-agent setup"),
    (None, None, "zh_CN.UTF-8", "还没有配置对话模型，请运行 pion-agent setup"),
    (None, None, "fr_FR.UTF-8", "No chat model is configured."),
    (None, "invalid", None, "No chat model is configured."),
])
def test_chat_language_fallback(home, monkeypatch, capsys, saved, preferred, locale, expected):
    for name in ("PION_AGENT_LANG", "LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(name, raising=False)
    if saved:
        update_config(home, "language", saved)
    if preferred:
        monkeypatch.setenv("PION_AGENT_LANG", preferred)
    if locale:
        monkeypatch.setenv("LANG", locale)
    assert main(["chat", "--plain"]) == 1
    assert expected in capsys.readouterr().err
    assert main(["--help"]) == 0
    help_text = capsys.readouterr().out
    assert ("在本机终端对话" if expected.startswith("还") else "Chat in the local terminal") in help_text


def test_english_management_preserves_user_data_and_formats_errors(home, capsys):
    update_config(home, "language", "en")
    code = _request(home, name="测试 {name}")
    assert main(["pairing", "approve", "fake", code, "--owner"]) == 0
    assert "Approved 测试 {name} (fake) and made them an owner." in capsys.readouterr().out
    assert main(["pairing", "approve", "fake", code]) == 1
    assert "The pairing code is invalid or has expired" in capsys.readouterr().err
    assert main(["owner", "--help"]) == 0
    assert "List owners" in capsys.readouterr().out


def test_english_doctor_formats_nested_model_error(home, capsys):
    update_config(home, "language", "en")
    assert main(["doctor"]) == 1
    output = capsys.readouterr().out
    assert "✓ config.yaml parsed successfully" in output
    assert "✗ Chat model configuration: No chat model is configured." in output
