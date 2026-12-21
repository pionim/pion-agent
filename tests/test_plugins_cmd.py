import yaml

from tests.test_plugin_discovery import directory_plugin


def test_list_states(home):
    from pion_agent.admin import run_admin

    directory_plugin(home, "disabled")
    directory_plugin(home, "enabled")
    directory_plugin(home, "broken", api_version=2)
    home.config_file.write_text("plugins: {enabled: [enabled, missing]}\n")
    code, output = run_admin(home, ["plugins", "list"])
    assert code == 0
    lines = {line.split()[0]: line for line in output.splitlines() if line.strip()}
    for name, status in (("disabled", "未启用"), ("enabled", "已启用")):
        assert lines[name].split() == [name, "1", "目录", status, "目录示例"]
    assert "有问题" in lines["broken"] and "api_version" in lines["broken"]
    assert "已启用但未找到" in lines["missing"]


def test_info_shows_declarations_and_env_names_only(home, monkeypatch):
    from pion_agent.admin import run_admin

    plugin = directory_plugin(
        home, "hello",
        provides={"tools": ["greet"], "commands": ["hi"], "channels": ["echo"], "hooks": ["turn_end"]},
        requires={"env": ["HELLO_TOKEN", "MISSING_TOKEN"]},
    )
    home.env_file.write_text("HELLO_TOKEN=secret-value\n")
    monkeypatch.setenv("MISSING_TOKEN", "environment-value")
    home.config_file.write_text("plugins: {config: {hello: {private: config-value}}}\n")
    code, output = run_admin(home, ["plugins", "info", "hello"])
    assert code == 0
    for text in ("hello", "目录示例", "api_version", "plugin.py", str(plugin), "greet",
                 "hi", "echo", "turn_end", "HELLO_TOKEN 已设置", "MISSING_TOKEN 未设置",
                 "plugins.config 已配置"):
        assert text in output
    for value in ("secret-value", "environment-value", "config-value"):
        assert value not in output


def test_enable_writes_config_and_warns(home):
    from pion_agent.admin import run_admin
    from pion_agent.config import load_config

    directory_plugin(home, "hello", provides={"tools": ["greet"]})
    home.config_file.write_text("plugins: {enabled: [existing], config: {hello: {key: value}}}\n")
    code, output = run_admin(home, ["plugins", "enable", "hello"])
    assert code == 0
    assert "greet" in output
    assert "插件在 Agent 进程内运行，拥有这台主机上 Agent 的全部权限。只启用你信任的代码。" in output
    assert output.endswith("重启网关后生效。\n")
    assert load_config(home).plugins_enabled == ("existing", "hello")
    assert yaml.safe_load(home.config_file.read_text())["plugins"]["config"] == {"hello": {"key": "value"}}
    before = home.config_file.stat()
    assert run_admin(home, ["plugins", "enable", "hello"])[0] == 0
    after = home.config_file.stat()
    assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)


def test_enable_refuses_broken_or_missing(home):
    from pion_agent.admin import run_admin

    directory_plugin(home, "broken", api_version=2)
    before = b"plugins: {enabled: [existing]}\n"
    home.config_file.write_bytes(before)
    for name, problem in (("broken", "api_version"), ("missing", "未找到")):
        code, output = run_admin(home, ["plugins", "enable", name])
        assert code == 1
        assert problem in output
        assert home.config_file.read_bytes() == before


def test_disable(home):
    from pion_agent.admin import run_admin
    from pion_agent.config import load_config

    home.config_file.write_text("plugins: {enabled: [missing, keep]}\n")
    code, output = run_admin(home, ["plugins", "disable", "missing"])
    assert code == 0
    assert "已停用" in output and "重启网关后生效。" in output
    assert load_config(home).plugins_enabled == ("keep",)
    before = home.config_file.stat()
    code, output = run_admin(home, ["plugins", "disable", "missing"])
    assert code == 0 and "未启用" in output
    after = home.config_file.stat()
    assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)


def test_run_admin_plugins(home):
    from pion_agent.admin import run_admin

    directory_plugin(home, "hello")
    code, output = run_admin(home, ["plugins", "list"])
    assert code == 0 and "hello" in output
