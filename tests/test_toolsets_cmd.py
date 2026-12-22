from types import SimpleNamespace

import pytest

from pion_agent.admin import run_admin
from pion_agent.browser import BrowserManager
from pion_agent.browser import manager as browser_manager
from pion_agent.config import load_config, update_config
from pion_agent.identity import Identity
from pion_agent.tools import build_registry


def test_list_shows_owner_and_restricted_state(home, monkeypatch):
    monkeypatch.setattr(BrowserManager, "installed", staticmethod(lambda: True))
    chromium = home.root / "chromium"
    chromium.touch()
    chromium.chmod(0o700)
    update_config(home, "browser.executable_path", str(chromium))
    code, output = run_admin(home, ["toolsets", "list"])
    assert code == 0
    header, *rows = output.splitlines()
    assert header.split() == ["工具集", "主人", "受限用户", "群默认"]
    assert sorted(tuple(row.split()) for row in rows) == sorted(
        (name, "开", "开" if name == "web" else "关", "开" if name == "web" else "关")
        for name in build_registry().toolsets()
    )
    chromium.unlink()
    code, output = run_admin(home, ["toolsets", "list"])
    assert code == 0
    reason = "Chromium 可执行文件不存在，请检查 browser.executable_path"
    assert f"browser\t开\t关\t关\t不可用：{reason}" in output.splitlines()


@pytest.mark.parametrize(("headless", "directory", "paths"), [
    (False, "chromium", (
        "chrome-linux/chrome", "chrome-win/chrome.exe",
        "chrome-mac/Chromium.app/Contents/MacOS/Chromium",
    )),
    (True, "chromium_headless_shell", (
        "chrome-headless-shell-linux64/chrome-headless-shell",
        "chrome-headless-shell-linux-arm64/chrome-headless-shell",
        "chrome-headless-shell-mac-x64/chrome-headless-shell",
        "chrome-headless-shell-mac-arm64/chrome-headless-shell",
        "chrome-headless-shell-win64/chrome-headless-shell.exe",
    )),
])
def test_list_checks_playwright_cache_for_matching_revision(
    home, monkeypatch, headless, directory, paths,
):
    package = home.root / "playwright"
    manifest = package / "driver" / "package" / "browsers.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        '{"browsers": [{"name": "chromium", "revision": "1234"},'
        '{"name": "chromium-headless-shell", "revision": "1234"}]}'
    )
    update_config(home, "browser.headless", headless)
    monkeypatch.setattr(BrowserManager, "installed", staticmethod(lambda: True))
    monkeypatch.setattr(browser_manager, "find_spec", lambda _: SimpleNamespace(
        origin=str(package / "__init__.py"),
    ))
    cache = home.root / "cache"
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(cache))
    def install(revision):
        for relative in paths:
            executable = cache / f"{directory}-{revision}" / relative
            executable.parent.mkdir(parents=True, exist_ok=True)
            executable.touch()
            executable.chmod(0o700)

    install("1233")
    code, output = run_admin(home, ["toolsets", "list"])
    assert code == 0
    reason = "Chromium 可执行文件不存在，请运行 playwright install chromium"
    assert f"browser\t开\t关\t关\t不可用：{reason}" in output.splitlines()
    install("1234")
    code, output = run_admin(home, ["toolsets", "list"])
    assert code == 0
    assert "browser\t开\t关\t关" in output.splitlines()


def test_disable_for_owner_writes_explicit_list(home):
    assert run_admin(home, ["toolsets", "disable", "terminal"])[0] == 0
    config = load_config(home)
    assert set(config.owner_toolsets) == set(build_registry().toolsets()) - {"terminal"}
    assert config.restricted_toolsets == ("web",)


def test_enable_restricted(home):
    assert run_admin(home, ["toolsets", "enable", "files", "--restricted"])[0] == 0
    config = load_config(home)
    assert set(config.restricted_toolsets) == {"file", "web"}
    assert config.owner_toolsets is None


def test_group_default_starts_from_restricted_and_warns(home):
    update_config(home, "groups", {
        "fake:configured": {"toolsets": ["skills"]},
        "fake:covered": {"toolsets": ["skills"], "skills": ["a"]},
        "fake:without-tools": {"toolsets": ["web"]},
    })
    update_config(home, "channels.pion.allow_groups", ["allowlisted"])
    identity = Identity(home.pairing_dir)
    code = identity.request_group_code("fake", "approved", "已批准")
    identity.approve("fake", code)

    status, output = run_admin(home, ["toolsets", "enable", "skills", "--group-default"])
    assert status == 0
    config = load_config(home)
    assert config.group_default_toolsets == ("web", "skills")
    assert config.restricted_toolsets == ("web",)
    assert "fake:configured" in output
    assert "fake:approved" not in output and "pion:allowlisted" not in output
    assert "fake:covered" not in output and "fake:without-tools" not in output

    status, output = run_admin(home, ["toolsets", "enable", "file", "--group-default"])
    assert status == 0
    assert "fake:configured" not in output
    assert load_config(home).group_default_toolsets == ("web", "skills", "file")


def test_group_default_warns_about_approved_groups_that_already_had_skills(home):
    update_config(home, "tools.restricted", ["skills"])
    update_config(home, "channels.pion.allow_groups", ["allowlisted"])
    identity = Identity(home.pairing_dir)
    code = identity.request_group_code("fake", "approved", "已批准")
    identity.approve("fake", code)
    status, output = run_admin(home, ["toolsets", "enable", "file", "--group-default"])
    assert status == 0
    assert "fake:approved" in output and "pion:allowlisted" in output


def test_disable_group_default_from_restricted_and_preserve_existing_skills(home):
    update_config(home, "group_defaults.skills", ["a"])
    assert run_admin(home, ["toolsets", "disable", "web", "--group-default"])[0] == 0
    config = load_config(home)
    assert config.group_default_toolsets == ()
    assert config.group_default_skills == ("a",)
    assert config.restricted_toolsets == ("web",)


def test_group_default_and_restricted_are_mutually_exclusive(home):
    assert run_admin(home, ["toolsets", "enable", "skills", "--group-default", "--restricted"])[0] != 0


def test_unknown_toolset_is_refused(home):
    home.config_file.write_text("# 工具集采用缺省配置\n", encoding="utf-8")
    before = home.config_file.read_bytes()
    code, output = run_admin(home, ["toolsets", "enable", "nope"])
    assert code == 1
    assert "nope" in output
    assert set(output.split("可用工具集：")[1].strip().split("、")) == set(
        build_registry().toolsets()
    )
    assert home.config_file.read_bytes() == before


def test_enable_configured_mcp_toolset_offline(home):
    from pion_agent.config import update_config

    update_config(home, "mcp_servers", {"demo": {"url": "http://offline.invalid/mcp"}})
    update_config(home, "tools.owner", ["skills"])
    assert run_admin(home, ["toolsets", "enable", "mcp:demo"])[0] == 0
    assert load_config(home).owner_toolsets == ("skills", "mcp:demo")
