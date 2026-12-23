import multiprocessing
import stat
import time
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import yaml

from pion_agent.errors import UserFacingError
from pion_agent.i18n import localize_error


def _concurrent_cli(home, start, command, name):
    import os

    from pion_agent.cli import main, skill_grants

    module = skill_grants if command in ("add", "remove") else main
    load = module.load_config

    def synchronized_load(home):
        config = load(home)
        module.load_config = load
        start.wait(timeout=15)
        return config

    module.load_config = synchronized_load
    os.environ["PION_AGENT_HOME"] = str(home.root)
    os.environ["PION_AGENT_PROFILE"] = home.profile
    if command == "provider":
        argv = ["model", "add-provider", name, "--base-url", "http://localhost", "--api-key-env", "TEST_KEY"]
    elif command == "toolset":
        argv = ["toolsets", "enable", name]
    else:
        argv = ["skills", "grant", command, "--global", name]
    assert main.main(argv) == 0


@pytest.mark.parametrize("command", ["add", "remove", "provider", "toolset"])
def test_concurrent_cli_config_edits(home, api, command):
    api.update_config(home, "skills.allow", ["keep", "alpha", "beta"] if command == "remove" else ["keep"])
    api.update_config(home, "tools.owner", [])
    names = ("browser", "file") if command == "toolset" else ("alpha", "beta")
    context = multiprocessing.get_context("spawn")
    start = context.Barrier(2)
    _run_config_writers(
        context, _concurrent_cli, [(home, start, command, name) for name in names],
    )
    config = api.load_config(home)
    if command == "provider":
        assert set(config.providers) == {"alpha", "beta"}
    elif command == "toolset":
        assert set(config.owner_toolsets) == set(names)
    else:
        assert config.skills_allow == (("alpha", "beta", "keep") if command == "add" else ("keep",))


def _concurrent_secret(home, start, name):
    from pion_agent import config

    read = config._read_text

    def slow_read(path):
        text = read(path)
        time.sleep(0.2)
        return text

    config._read_text = slow_read
    start.wait(timeout=15)
    config.set_secret(home, name, "test")


def test_concurrent_secret_writes(home, api):
    context = multiprocessing.get_context("spawn")
    start = context.Barrier(2)
    _run_config_writers(context, _concurrent_secret, [(home, start, name) for name in ("ALPHA", "BETA")])
    assert api.load_env_file(home) == {"ALPHA": "test", "BETA": "test"}


def test_setup_api_preserves_settings_added_after_start(home, api):
    from pion_agent.cli.setup_cmd import _setup_api

    runtime = SimpleNamespace(home=home, config=api.load_config(home))
    api.update_config(home, "channels.api.tool_progress", False)
    io = SimpleNamespace(confirm=lambda *a, **kw: True, ask=lambda *a, **kw: "1234", say=lambda *a: None)
    _setup_api(runtime, io, "en")
    assert api.load_config(home).api.tool_progress is False


def test_config_lock_error_localization():
    assert localize_error("en", "无法保存 config.yaml，请检查目录权限和磁盘空间") == (
        "Could not save config.yaml. Check directory permissions and disk space."
    )


def _concurrent_config_writer(home, start, operation):
    from pion_agent import config

    _slow_config_read(config, start)
    if operation == "update":
        config.update_config(home, "language", "en")
    elif operation == "grant":
        config.set_skill_grant(home, "global", None, ["example"])
    else:
        config.select_model(home, "chat", config.ModelRef("local", "new"))


def _compare_and_set_language(home, start, results, value):
    from pion_agent import config

    _slow_config_read(config, start)
    try:
        config.update_config(home, "language", value, expected="en")
    except UserFacingError as error:
        results.put(str(error))
    else:
        results.put(value)


def _slow_config_read(config, start):
    read_config = config._read_config

    def slow_read(home):
        raw = read_config(home)
        time.sleep(0.2)
        return raw

    config._read_config = slow_read
    start.wait(timeout=15)


def _run_config_writers(context, target, args):
    workers = [context.Process(target=target, args=arguments) for arguments in args]
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=20)
            assert worker.exitcode == 0
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=5)
            worker.close()


def test_config_writers_preserve_concurrent_changes(home, api):
    api.update_config(home, "providers.local", {"models": {"old": None}})
    operations = ["update", "grant", "model"]
    context = multiprocessing.get_context("spawn")
    start = context.Barrier(len(operations))
    _run_config_writers(
        context, _concurrent_config_writer, [(home, start, op) for op in operations],
    )
    raw = yaml.safe_load(home.config_file.read_text(encoding="utf-8"))
    assert raw["language"] == "en"
    assert raw["skills"]["allow"] == ["example"]
    assert raw["providers"]["local"]["models"] == {"old": None, "new": None}
    assert raw["models"]["chat"] == {"provider": "local", "model": "new"}


def test_config_rejects_concurrent_stale_update(home, api):
    api.update_config(home, "language", "en")
    values = ["zh", "other"]
    context = multiprocessing.get_context("spawn")
    start = context.Barrier(len(values))
    with context.Manager() as manager:
        results = manager.Queue()
        _run_config_writers(
            context, _compare_and_set_language, [(home, start, results, value) for value in values],
        )
        outcomes = {results.get(timeout=5) for _ in values}
    saved = yaml.safe_load(home.config_file.read_text(encoding="utf-8"))["language"]
    assert saved in values
    assert outcomes == {saved, "language 已被其他操作修改"}


def test_config_no_op_preserves_file(home, api):
    original = """# Keep this comment.
language: en
skills: &grant {allow: [example]}
extra: *grant
providers: {local: {models: {old: null}}}
models: {chat: {model: old, provider: local}}
"""
    home.config_file.write_text(original, encoding="utf-8")
    before = home.config_file.stat()
    api.update_config(home, "language", "en", expected="en")
    api.update_config(home, "skills.allow", ["example"])
    api.set_skill_grant(home, "global", None, ["example"])
    api.select_model(home, "chat", api.ModelRef("local", "old"))
    with pytest.raises(UserFacingError, match="已被其他操作修改"):
        api.update_config(home, "language", "en", expected="zh")
    after = home.config_file.stat()
    assert home.config_file.read_text(encoding="utf-8") == original
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_group_defaults_and_grants_are_parsed(home, api):
    api.update_config(home, "skills", {"allow": ["a"], "subagent": []})
    api.update_config(home, "group_defaults", {"toolsets": ["web", "skills"], "skills": ["*"]})
    api.update_config(home, "groups", {"fake:g1": {"skills": ["b"]}})
    api.update_config(home, "dms", {"fake:d1": {"skills": []}})
    config = api.load_config(home)
    assert (config.skills_allow, config.skills_subagent) == (("a",), ())
    assert (config.has_group_defaults, config.group_default_skills) == (True, ("*",))
    assert (config.group_skills, config.dm_skills) == ({"fake:g1": ("b",)}, {"fake:d1": ()})
    assert api.unknown_config_warnings(config) == ()


@pytest.mark.parametrize("path", [
    "skills.allow", "skills.subagent", "group_defaults.skills", "group_defaults.toolsets",
    "groups.fake:g1.skills", "dms.fake:d1.skills",
])
def test_grant_lists_must_be_string_lists(home, api, path):
    api.update_config(home, path, "a")
    with pytest.raises(UserFacingError, match=path):
        api.load_config(home)


@pytest.mark.parametrize("value", ["{}", ""])
def test_empty_group_defaults_section_counts_as_present(home, api, value):
    assert api.load_config(home).has_group_defaults is False
    home.config_file.write_text(f"group_defaults: {value}\n", encoding="utf-8")
    assert api.load_config(home).has_group_defaults is True


def test_group_toolsets_for_fallback(api):
    base = api.Config({}, None, None, group_toolsets={"c:own": ("todo",)})
    assert api.group_toolsets_for(base, "c", "x") == ("web",)
    config = replace(base, has_group_defaults=True, group_default_toolsets=("web", "skills"))
    assert api.group_toolsets_for(config, "c", "x") == ("web", "skills")
    assert api.group_toolsets_for(config, "c", "own") == ("todo",)
    assert api.group_toolsets_for(replace(config, group_default_toolsets=()), "c", "x") == ()
    assert config.restricted_toolsets == ("web",)


@pytest.fixture
def api():
    from pion_agent import config

    return config


@pytest.mark.parametrize("language", ["en", "zh"])
def test_config_language(api, home, language):
    assert api.load_config(home).language is None
    home.config_file.write_text(f"language: {language}\n", encoding="utf-8")
    config = api.load_config(home)
    assert config.language == language
    assert "language" not in config.unknown_keys


@pytest.mark.parametrize("value", ["fr", "true", "[]", "null"])
def test_config_rejects_invalid_language(api, home, value):
    home.config_file.write_text(f"language: {value}\n", encoding="utf-8")
    with pytest.raises(UserFacingError, match="language"):
        api.load_config(home)


@pytest.fixture
def full_file(home):
    home.config_file.write_text(
        """\
providers:
  primary:
    base_url: http://127.0.0.1:9001/v1
    api_key_env: PRIMARY_KEY
    models:
      vision-chat: {context_window: 32000, vision: true}
      default-chat: {}
  backup:
    base_url: http://127.0.0.1:9002/v1
    api_key_env: BACKUP_KEY
models:
  chat: {provider: primary, model: vision-chat}
  fallback: {provider: backup, model: backup-chat}
agent:
  max_iterations: 12
  show_reasoning: true
channels:
  pion:
    enabled: true
    mode: webhook
    webhook: {host: 127.0.0.1, port: 9003, path: /events}
    allow_users: ["42", "43"]
home_chat: {channel: pion, chat_id: "007"}
extension: {keep: [one, two]}
""",
        encoding="utf-8",
    )


def test_missing_file_gives_defaults(home, api):
    config = api.load_config(home)
    assert config.providers == {}
    assert config.chat is config.fallback is config.home_chat is None
    assert config.max_iterations == 90
    assert config.show_reasoning is False
    assert config.pion.enabled is False
    assert config.pion.mode == "poll"
    assert config.pion.webhook_host == "127.0.0.1"
    assert config.pion.webhook_port == 8644
    assert config.pion.webhook_path == "/pion/webhook"
    assert config.pion.allow_users == ()
    assert config.raw == {}


def test_full_file_round_trip(home, api, full_file):
    config = api.load_config(home)
    assert config.providers == {
        "primary": api.ProviderConfig(
            "primary",
            "http://127.0.0.1:9001/v1",
            "PRIMARY_KEY",
            {"vision-chat": api.ModelInfo(32000, True), "default-chat": api.ModelInfo()},
        ),
        "backup": api.ProviderConfig("backup", "http://127.0.0.1:9002/v1", "BACKUP_KEY", {}),
    }
    assert config.providers["primary"].models["default-chat"].context_window == 128000
    assert config.providers["primary"].models["default-chat"].vision is False
    assert config.chat == api.ModelRef("primary", "vision-chat")
    assert config.fallback == api.ModelRef("backup", "backup-chat")
    assert config.max_iterations == 12
    assert config.show_reasoning is True
    assert config.pion == api.PionChannelConfig(True, "webhook", "127.0.0.1", 9003, "/events", ("42", "43"))
    assert config.home_chat == ("pion", "007")
    assert config.raw == yaml.safe_load(home.config_file.read_text(encoding="utf-8"))


def test_yaml_syntax_error_names_the_line(home, api):
    home.config_file.write_text("agent:\n  show_reasoning: @secret-value\n", encoding="utf-8")
    with pytest.raises(UserFacingError, match="config.yaml 格式有误（第 2 行）") as error:
        api.load_config(home)
    assert "secret-value" not in str(error.value)
    assert "\n" not in str(error.value)


@pytest.mark.parametrize("contents, key", [
    ("- invalid\n", "config.yaml"),
    ("models: {chat: {provider: primary}}\n", "models.chat.model"),
    ("agent: {show_reasoning: 'false'}\n", "agent.show_reasoning"),
    ("channels: {pion: {mode: unknown}}\n", "channels.pion.mode"),
])
def test_invalid_config_types_name_the_key(home, api, contents, key):
    home.config_file.write_text(contents, encoding="utf-8")
    with pytest.raises(UserFacingError) as error:
        api.load_config(home)
    assert key in str(error.value)


@pytest.mark.parametrize("role", ["chat", "fallback"])
def test_unknown_provider_is_reported(home, api, full_file, role):
    api.update_config(home, f"models.{role}.provider", "missing")
    with pytest.raises(UserFacingError, match=rf"models\.{role} 引用了不存在的服务商：missing"):
        api.resolve_chat_models(api.load_config(home), {"PRIMARY_KEY": "test-key"})


def test_missing_api_key_names_env_var(home, api, full_file):
    config = api.load_config(home)
    with pytest.raises(UserFacingError, match="服务商 primary 的密钥没有设置（环境变量 PRIMARY_KEY）"):
        api.resolve_chat_models(config, {})


def test_chat_model_not_configured(home, api):
    with pytest.raises(UserFacingError, match="还没有配置对话模型，请运行 pion-agent setup"):
        api.resolve_chat_models(api.load_config(home), {})


def test_fallback_is_second(home, api, full_file):
    config = api.load_config(home)
    primary, backup = api.resolve_chat_models(config, {
        "PRIMARY_KEY": "primary-test-key",
        "BACKUP_KEY": "backup-test-key",
    })
    assert (primary.provider.name, primary.model, primary.info, primary.api_key) == (
        "primary", "vision-chat", api.ModelInfo(32000, True), "primary-test-key",
    )
    assert (backup.provider.name, backup.model, backup.info, backup.api_key) == (
        "backup", "backup-chat", api.ModelInfo(), "backup-test-key",
    )
    assert "primary-test-key" not in repr(primary)
    assert "backup-test-key" not in repr(backup)


def test_undeclared_model_uses_default_info(home, api, full_file):
    api.update_config(home, "models.chat.model", "unlisted")
    api.update_config(home, "models.fallback", None)
    model, = api.resolve_chat_models(api.load_config(home), {"PRIMARY_KEY": "test-key"})
    assert model.model == "unlisted"
    assert model.info.context_window == 128000
    assert model.info.vision is False


def test_set_secret_creates_0600_file_and_replaces(home, api):
    api.set_secret(home, "PRIMARY_KEY", "old")
    assert home.env_file.read_text(encoding="utf-8") == "PRIMARY_KEY=old\n"
    assert stat.S_IMODE(home.env_file.stat().st_mode) == 0o600
    home.env_file.chmod(0o644)
    api.set_secret(home, "PRIMARY_KEY", "new=key")
    assert home.env_file.read_text(encoding="utf-8") == "PRIMARY_KEY=new=key\n"
    assert stat.S_IMODE(home.env_file.stat().st_mode) == 0o600
    assert not home.config_file.exists()


def test_process_env_beats_dotenv(home, api, monkeypatch):
    home.env_file.write_text(
        "# comment=ignored\n\nPRIMARY_KEY=file\nBACKUP_KEY=file=value#part\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PRIMARY_KEY", "process")
    monkeypatch.delenv("BACKUP_KEY", raising=False)
    monkeypatch.setenv("ENV_ONLY_KEY", "env-only")
    secrets = api.load_secrets(home)
    assert secrets["PRIMARY_KEY"] == "process"
    assert secrets["BACKUP_KEY"] == "file=value#part"
    assert secrets["ENV_ONLY_KEY"] == "env-only"
    assert "# comment" not in secrets


def test_set_secret_preserves_other_lines(home, api):
    home.env_file.write_text("# keep\nPRIMARY_KEY=old\n\nBACKUP_KEY=keep\nPRIMARY_KEY=duplicate\n")
    api.set_secret(home, "PRIMARY_KEY", "new")
    assert home.env_file.read_text() == "# keep\nPRIMARY_KEY=new\n\nBACKUP_KEY=keep\n"
    with pytest.raises(UserFacingError) as error:
        api.set_secret(home, "PRIMARY_KEY", "private-key\nINJECTED=entry")
    assert "private-key" not in str(error.value)
    assert home.env_file.read_text() == "# keep\nPRIMARY_KEY=new\n\nBACKUP_KEY=keep\n"


def test_update_config_keeps_other_keys(home, api, full_file):
    expected = yaml.safe_load(home.config_file.read_text(encoding="utf-8"))
    expected["channels"]["pion"]["webhook"]["port"] = 9100
    api.update_config(home, "channels.pion.webhook.port", 9100)
    assert api.load_config(home).pion.webhook_port == 9100
    assert api.load_config(home).raw == expected


def test_update_config_creates_missing_parents(home, api):
    api.update_config(home, "channels.pion.enabled", True)
    assert api.load_config(home).raw == {"channels": {"pion": {"enabled": True}}}
    assert api.load_config(home).pion.enabled is True


def test_update_config_keeps_other_keys_sharing_yaml_alias(home, api):
    home.config_file.write_text(
        "agent: &settings {max_iterations: 20}\nextension: *settings\n", encoding="utf-8",
    )
    api.update_config(home, "agent.max_iterations", 30)
    assert api.load_config(home).raw == {
        "agent": {"max_iterations": 30},
        "extension": {"max_iterations": 20},
    }


def test_secret_replacement_preserves_values_with_unicode_separator(home, api, monkeypatch):
    monkeypatch.delenv("PRIMARY_KEY", raising=False)
    api.set_secret(home, "PRIMARY_KEY", "before\u2028after")
    assert api.load_secrets(home)["PRIMARY_KEY"] == "before\u2028after"
    api.set_secret(home, "PRIMARY_KEY", "new")
    assert home.env_file.read_text(encoding="utf-8") == "PRIMARY_KEY=new\n"


def test_tool_approval_keys_have_defaults(home, api):
    expected = {
        "owner_toolsets": None,
        "restricted_toolsets": ("web",),
        "approvals_mode": "on",
        "approvals_timeout": 300,
        "approvals_always_allow": (),
        "terminal_cwd": None,
        "terminal_timeout": 180,
        "terminal_max_timeout": 600,
        "web_search": None,
        "web_allow_private_hosts": False,
        "media_max_inbound_bytes": 20 * 1024 * 1024,
        "auxiliary": None,
    }
    for config in (api.load_config(home), api.Config({}, None, None)):
        assert {key: getattr(config, key) for key in expected} == expected


def test_tool_approval_keys_round_trip(home, api, full_file):
    values = {
        "tools": {"owner": [], "restricted": ["web", "todo"]},
        "approvals": {"mode": "off", "timeout_seconds": 45, "always_allow": ["pattern"]},
        "terminal": {"cwd": "/work", "timeout": 30, "max_timeout": 90},
        "web": {
            "search": {
                "provider": "brave",
                "base_url": "http://127.0.0.1:9004",
                "api_key_env": "SEARCH_KEY",
            },
            "allow_private_hosts": True,
        },
        "media": {"max_inbound_bytes": 1234},
        "models.auxiliary": {"provider": "primary", "model": "vision-chat"},
    }
    for path, value in values.items():
        api.update_config(home, path, value)
    config = api.load_config(home)
    assert (config.owner_toolsets, config.restricted_toolsets) == ((), ("web", "todo"))
    assert (config.approvals_mode, config.approvals_timeout, config.approvals_always_allow) == (
        "off", 45, ("pattern",),
    )
    assert (config.terminal_cwd, config.terminal_timeout, config.terminal_max_timeout) == (
        "/work", 30, 90,
    )
    assert config.web_search == api.WebSearchConfig(
        "brave", "http://127.0.0.1:9004", "SEARCH_KEY",
    )
    assert config.web_allow_private_hosts is True
    assert config.media_max_inbound_bytes == 1234
    assert config.auxiliary == api.ModelRef("primary", "vision-chat")
    auxiliary = api.resolve_model(config, {"PRIMARY_KEY": "private-aux-key"}, config.auxiliary)
    assert (auxiliary.provider, auxiliary.model, auxiliary.info, auxiliary.api_key) == (
        config.providers["primary"], "vision-chat", api.ModelInfo(32000, True), "private-aux-key",
    )
    assert "private-aux-key" not in repr(auxiliary)
    for key in ("tools", "approvals", "terminal", "web", "media"):
        assert config.raw[key] == values[key]


def test_old_config_file_still_loads(home, api, full_file):
    original = home.config_file.read_text()
    config = api.load_config(home)
    primary, fallback = api.resolve_chat_models(config, {
        "PRIMARY_KEY": "test-primary", "BACKUP_KEY": "test-fallback",
    })
    assert (primary.model, fallback.model) == ("vision-chat", "backup-chat")
    assert config.home_chat == ("pion", "007")
    assert config.restricted_toolsets == ("web",)
    assert config.auxiliary is None
    assert home.config_file.read_text() == original


def test_approvals_mode_accepts_yaml_booleans(api, home):
    for value, expected in (("off", "off"), ("false", "off"), ("on", "on"), ("true", "on")):
        home.config_file.write_text(f"approvals: {{mode: {value}}}\n")
        assert api.load_config(home).approvals_mode == expected


def test_config_memory_compression_defaults(home, api):
    home.config_file.write_text("", encoding="utf-8")
    for config in (api.load_config(home), api.Config({}, None, None)):
        assert config.memory_char_limit == 2200
        assert config.user_char_limit == 1375
        assert config.compression_enabled is True
        assert config.compression_threshold == 0.75
        assert config.compression_tail_ratio == 0.2
        assert config.compression_prepare is False


def test_config_enables_prepared_compression(home, api):
    home.config_file.write_text("compression: {prepare: true}\n", encoding="utf-8")
    assert api.load_config(home).compression_prepare is True


@pytest.mark.parametrize("threshold, tail_ratio", [(0.3, 0.5), (0.95, 0.05)])
def test_config_memory_compression_overrides(home, api, threshold, tail_ratio):
    home.config_file.write_text(
        "memory: {memory_char_limit: 1000, user_char_limit: 500}\n"
        f"compression: {{enabled: false, threshold: {threshold}, tail_ratio: {tail_ratio}}}\n",
        encoding="utf-8",
    )
    config = api.load_config(home)
    assert config.memory_char_limit == 1000
    assert config.user_char_limit == 500
    assert config.compression_enabled is False
    assert config.compression_threshold == threshold
    assert config.compression_tail_ratio == tail_ratio


@pytest.mark.parametrize(("key", "value"), [
    ("threshold", "1.5"),
    ("tail_ratio", "0"),
    ("threshold", ".nan"),
    ("tail_ratio", "true"),
])
def test_compression_threshold_out_of_range_rejected(home, api, key, value):
    home.config_file.write_text(f"compression: {{{key}: {value}}}\n", encoding="utf-8")
    with pytest.raises(UserFacingError, match=rf"compression\.{key}"):
        api.load_config(home)


@pytest.mark.parametrize(("value", "enabled"), [
    ("off", False),
    ("false", False),
    ("'off'", False),
    ("on", True),
    ("true", True),
    ("'on'", True),
])
def test_compression_enabled_accepts_yaml_bool_and_words(home, api, value, enabled):
    home.config_file.write_text(f"compression: {{enabled: {value}}}\n", encoding="utf-8")
    assert api.load_config(home).compression_enabled is enabled


def test_chat_context_window(home, api, full_file):
    assert api.chat_context_window(api.load_config(home)) == 32000
    for model in ("default-chat", "unlisted"):
        api.update_config(home, "models.chat.model", model)
        assert api.chat_context_window(api.load_config(home)) == 128000
    api.update_config(home, "models.chat", None)
    assert api.chat_context_window(api.load_config(home)) == 128000


def test_telegram_config_defaults_and_overrides(home, api):
    defaults = api.load_config(home).telegram
    assert defaults.enabled is False
    assert defaults.mode == "poll"
    assert defaults.api_base == "https://api.telegram.org"
    assert (defaults.webhook_host, defaults.webhook_port, defaults.webhook_path) == (
        "127.0.0.1", 8645, "/telegram/webhook",
    )
    assert defaults.webhook_url is None
    assert defaults.allow_users == defaults.allow_groups == ()

    home.config_file.write_text(
        """\
channels:
  telegram:
    enabled: true
    mode: webhook
    api_base: http://127.0.0.1:9000
    webhook: {host: 127.0.0.2, port: 9001, path: /events, public_url: https://example.test/events}
    allow_users: ["123"]
    allow_groups: ["-456"]
""",
        encoding="utf-8",
    )
    assert api.load_config(home).telegram == api.TelegramChannelConfig(
        True, "webhook", "http://127.0.0.1:9000", "127.0.0.2", 9001, "/events",
        "https://example.test/events", ("123",), ("-456",),
    )


@pytest.mark.parametrize("webhook", ["{}", "{public_url: null}", "{public_url: ' '}"])
def test_telegram_webhook_requires_public_url(home, api, webhook):
    home.config_file.write_text(
        f"channels:\n  telegram: {{mode: webhook, webhook: {webhook}}}\n",
        encoding="utf-8",
    )
    with pytest.raises(UserFacingError, match=r"channels\.telegram\.webhook\.public_url"):
        api.load_config(home)


def test_feishu_config_defaults_and_domain_base_url(home, api):
    defaults = api.load_config(home).feishu
    assert defaults.enabled is False
    assert defaults.domain == "feishu"
    assert defaults.mode == "ws"
    assert defaults.api_base is None
    assert defaults.base_url == "https://open.feishu.cn"
    assert (defaults.webhook_host, defaults.webhook_port, defaults.webhook_path) == (
        "127.0.0.1", 8646, "/feishu/webhook",
    )
    assert defaults.allow_users == defaults.allow_groups == ()

    home.config_file.write_text(
        """\
channels:
  feishu:
    enabled: true
    domain: lark
    mode: webhook
    webhook: {host: 127.0.0.2, port: 9002, path: /events}
    allow_users: [ou_123]
    allow_groups: [oc_456]
""",
        encoding="utf-8",
    )
    config = api.load_config(home).feishu
    assert config == api.FeishuChannelConfig(
        True, "lark", "webhook", None, "127.0.0.2", 9002, "/events", ("ou_123",), ("oc_456",),
    )
    assert config.base_url == "https://open.larksuite.com"


@pytest.mark.parametrize("domain", ["feishu", "lark"])
def test_feishu_api_base_override(home, api, domain):
    address = "http://127.0.0.1:9000"
    home.config_file.write_text(
        f"channels:\n  feishu: {{domain: {domain}, api_base: {address}}}\n",
        encoding="utf-8",
    )
    config = api.load_config(home).feishu
    assert config.api_base == config.base_url == address


def test_runtime_uses_each_channels_allow_lists(home):
    from pion_agent.cli.main import build_runtime
    from pion_agent.identity import Role

    home.config_file.write_text(
        """\
channels:
  pion: {allow_users: [pion-user], allow_groups: [pion-group]}
  telegram: {allow_users: [telegram-user], allow_groups: [telegram-group]}
  feishu: {allow_users: [feishu-user], allow_groups: [feishu-group]}
""",
        encoding="utf-8",
    )
    runtime = build_runtime(home, with_model=False)
    try:
        for channel in ("pion", "telegram", "feishu"):
            assert runtime.identity.role(channel, f"{channel}-user") == Role.RESTRICTED
            assert runtime.identity.role(channel, "foreign-user") == Role.UNKNOWN
            assert runtime.identity.group_approved(channel, f"{channel}-group")
            assert not runtime.identity.group_approved(channel, "foreign-group")
    finally:
        runtime.store.close()


def test_api_channel_defaults_and_validation(home, api):
    defaults = api.load_config(home).api
    assert (defaults.enabled, defaults.host, defaults.port) == (False, "127.0.0.1", 8642)
    assert (defaults.model_name, defaults.tool_progress) == ("pion-agent", True)

    home.config_file.write_text(
        "channels: {api: {enabled: true, host: '0.0.0.0', port: 0, "
        "model_name: 自定义, tool_progress: false}}\n",
    )
    assert api.load_config(home).api == api.ApiChannelConfig(True, "0.0.0.0", 0, "自定义", False)

    for field, value in (
        ("port", "-1"), ("port", "65536"), ("port", "true"),
        ("host", "''"), ("model_name", "' '"), ("enabled", "'true'"), ("tool_progress", "1"),
    ):
        home.config_file.write_text(f"channels: {{api: {{{field}: {value}}}}}\n")
        with pytest.raises(UserFacingError, match=rf"channels\.api\.{field}"):
            api.load_config(home)


def test_cron_stagger_config(home, api):
    assert api.load_config(home).cron_stagger_seconds == 0
    api.update_config(home, "cron.stagger_seconds", 45)
    assert api.load_config(home).cron_stagger_seconds == 45
    api.update_config(home, "cron.stagger_seconds", 0)
    assert api.load_config(home).cron_stagger_seconds == 0
    for language, message in (("zh", "必须是非负整数"), ("en", "must be a non-negative integer")):
        for invalid in (-1, 1.5, False):
            home.config_file.write_text(yaml.safe_dump({
                "language": language, "cron": {"stagger_seconds": invalid},
            }))
            with pytest.raises(UserFacingError, match=rf"cron\.stagger_seconds {message}"):
                api.load_config(home)


def test_cron_delegation_code_defaults_and_validation(home, api, monkeypatch):
    limits = (
        ("cron", "tick_seconds", "cron_tick_seconds", 30, 1),
        ("cron", "max_parallel", "cron_max_parallel", 3, 4),
        ("cron", "max_jobs", "cron_max_jobs", 200, 10),
        ("delegation", "max_concurrent", "delegation_max_concurrent", 3, 4),
        ("delegation", "max_iterations", "delegation_max_iterations", 50, 7),
        ("delegation", "timeout", "delegation_timeout", 900, 25),
        ("code_execution", "timeout", "code_timeout", 300, 45),
        ("code_execution", "max_tool_calls", "code_max_tool_calls", 50, 3),
        ("code_execution", "max_output_chars", "code_max_output_chars", 50000, 1999),
    )
    config = api.load_config(home)
    assert config.timezone is None
    assert config.cron_enabled is True
    for _, _, field, default, _ in limits:
        assert getattr(config, field) == default
    monkeypatch.setenv("TZ", "America/New_York")
    local = api.resolve_timezone(config)
    assert datetime(2026, 1, 1, tzinfo=local).utcoffset() == timedelta(hours=-5)
    assert datetime(2026, 7, 1, tzinfo=local).utcoffset() == timedelta(hours=-4)

    for timezone in ("Mars/Phobos", "/etc/localtime", 123):
        home.config_file.write_text(yaml.safe_dump({"timezone": timezone}), encoding="utf-8")
        with pytest.raises(UserFacingError, match=r"\btimezone\b"):
            api.load_config(home)
    home.config_file.write_text("cron: {enabled: 'false'}\n", encoding="utf-8")
    with pytest.raises(UserFacingError, match=r"cron\.enabled"):
        api.load_config(home)

    raw = {"timezone": "Asia/Shanghai", "cron": {"enabled": False}}
    for section, key, _, _, valid in limits:
        raw.setdefault(section, {})[key] = valid
        for invalid in (0, -1, 0.5, True):
            home.config_file.write_text(
                yaml.safe_dump({section: {key: invalid}}), encoding="utf-8",
            )
            with pytest.raises(UserFacingError, match=rf"{section}\.{key}\b"):
                api.load_config(home)

    home.config_file.write_text(yaml.safe_dump(raw), encoding="utf-8")
    config = api.load_config(home)
    assert config.timezone == "Asia/Shanghai"
    assert config.cron_enabled is False
    for _, _, field, _, valid in limits:
        assert getattr(config, field) == valid
    assert datetime(2026, 12, 13, tzinfo=api.resolve_timezone(config)).utcoffset() == timedelta(
        hours=8,
    )


def test_plugins_config_parsing(api, home):
    defaults = api.load_config(home)
    assert defaults.plugins_enabled == ()
    assert defaults.plugins_config == {}
    home.config_file.write_text(
        "plugins: {enabled: [hello, other], config: {hello: {nested: {1: true}}}}\n"
    )
    config = api.load_config(home)
    assert config.plugins_enabled == ("hello", "other")
    assert config.plugins_config == {"hello": {"nested": {1: True}}}
    for plugins, path in (
        ({"enabled": "hello"}, "plugins.enabled"),
        ({"enabled": [123]}, "plugins.enabled"),
        ({"enabled": ["hello", "hello"]}, "plugins.enabled"),
        ({"config": []}, "plugins.config"),
        ({"config": {1: {}}}, "plugins.config"),
        ({"config": {"hello": "invalid"}}, "plugins.config.hello"),
    ):
        home.config_file.write_text(yaml.safe_dump({"plugins": plugins}))
        with pytest.raises(UserFacingError, match=path):
            api.load_config(home)


def test_load_reports_unknown_paths_without_applying_them(home, api):
    home.config_file.write_text("""unexpected: {ignored: true}
channels:
  pion:
    webhook_port: 9999
    webhook: {unexpected: 1}
providers:
  my.provider:
    base_url: http://127.0.0.1:9001/v1
    api_key_env: TEST_KEY
    extra: ignored
    models:
      my.model: {unexpected: true}
groups:
  "pion:123": {toolsets: [todo], unexpected: true}
plugins:
  config:
    my-plugin: {anything: {nested: true}}
mcp_servers:
  my-server: {command: helper, env: {CUSTOM: value}}
skills:
  sources:
    - {name: local, repo: https://github.com/example/skills.git, unexpected: true}
""")
    config = api.load_config(home)
    assert config.unknown_keys == (
        "channels.pion.webhook.unexpected",
        "channels.pion.webhook_port",
        "groups.pion:123.unexpected",
        "providers.my.provider.extra",
        "providers.my.provider.models.my.model.unexpected",
        "skills.sources.unexpected",
        "unexpected",
    )
    assert config.pion.webhook_port == 8644
    assert config.plugins_config["my-plugin"]["anything"] == {"nested": True}
    assert config.mcp_servers["my-server"].env == {"CUSTOM": "value"}


@pytest.mark.parametrize("entry", ["command: helper, extra: true", "command: helper, tools: {extra: true}"])
def test_load_preserves_mcp_unknown_key_errors(home, api, entry):
    home.config_file.write_text(f"mcp_servers:\n  my-server: {{{entry}}}\n")
    with pytest.raises(UserFacingError, match=r"mcp_servers\.my-server\.(tools\.)?extra"):
        api.load_config(home)


@pytest.mark.parametrize("overrides, expected", [({}, 900), ({"read_timeout": 1200}, 1200)])
async def test_provider_read_timeout_reaches_chat_client(home, api, full_file, overrides, expected):
    from pion_agent.llm import ChatModel

    raw = yaml.safe_load(home.config_file.read_text())
    raw["providers"]["primary"].update(overrides)
    home.config_file.write_text(yaml.safe_dump(raw))
    provider = api.load_config(home).providers["primary"]
    model = api.ResolvedModel(provider, "vision-chat", provider.models["vision-chat"], "fake-key")
    chat = ChatModel([model])
    try:
        assert provider.read_timeout == expected
        timeout = chat._clients[0][1].timeout
        assert timeout.read == expected
        assert timeout.connect == 5
    finally:
        await chat.aclose()


@pytest.mark.parametrize("value", [0, -1, True, "900", 1.5, None, float("inf")])
def test_invalid_provider_read_timeout_names_field(home, api, full_file, value):
    raw = yaml.safe_load(home.config_file.read_text())
    raw["providers"]["primary"]["read_timeout"] = value
    home.config_file.write_text(yaml.safe_dump(raw))
    with pytest.raises(UserFacingError, match=r"providers\.primary\.read_timeout 必须是正整数"):
        api.load_config(home)
