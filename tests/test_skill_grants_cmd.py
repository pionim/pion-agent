from importlib import import_module

import pytest
from test_skills import make_skill

from pion_agent.cli.main import main
from pion_agent.config import load_config, update_config
from pion_agent.errors import UserFacingError
from pion_agent.identity import Identity
from pion_agent.lock import GatewayLock
from pion_agent.paths import resolve_home


@pytest.fixture
def cli(home, monkeypatch):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    monkeypatch.setenv("PION_AGENT_PROFILE", home.profile)
    return home


def grant(*argv):
    return main(["skills", "grant", *argv])


def test_add_and_remove_copy_inherited_list(cli):
    assert grant("set", "--group-default", "a", "c") == 0
    assert grant("add", "--group", "fake:g1", "b") == 0
    assert load_config(cli).group_skills["fake:g1"] == ("a", "b", "c")
    assert grant("remove", "--group", "fake:g2", "a") == 0
    assert load_config(cli).group_skills["fake:g2"] == ("c",)
    assert load_config(cli).group_default_skills == ("a", "c")


def test_add_and_remove_refuse_unrestricted_layer(cli, capsys):
    for action in ("add", "remove"):
        assert grant(action, "--dm", "fake:u", "a") == 1
        assert "set" in capsys.readouterr().err
    assert load_config(cli).dm_skills == {}


def test_unset_removes_empty_group_defaults_section(cli):
    assert grant("set", "--group-default", "a") == 0
    assert grant("unset", "--group-default") == 0
    config = load_config(cli)
    assert not config.has_group_defaults and "group_defaults" not in config.raw


def test_unset_preserves_group_default_toolsets(cli):
    update_config(cli, "group_defaults", {"toolsets": ["skills"], "skills": ["a"]})
    assert grant("unset", "--group-default") == 0
    assert load_config(cli).raw["group_defaults"] == {"toolsets": ["skills"]}


@pytest.mark.parametrize(("toolsets", "global_grant", "expected"), [
    (None, None, "全部"),
    (["web", "skills"], None, "空清单"),
    (None, ["fallback"], "fallback"),
    (None, ["a"], None),
])
def test_unset_reports_changed_group_grants(cli, capsys, toolsets, global_grant, expected):
    defaults = {"skills": ["a"]}
    if toolsets is not None:
        defaults["toolsets"] = toolsets
    update_config(cli, "group_defaults", defaults)
    if global_grant is not None:
        update_config(cli, "skills.allow", global_grant)
    update_config(cli, "groups", {
        "fake:inherits": {"toolsets": ["skills"]},
        "fake:overrides": {"skills": ["b"]},
    })
    identity = Identity(cli.pairing_dir)
    code = identity.request_group_code("fake", "approved", "已批准群")
    identity.approve("fake", code)

    assert grant("unset", "--group-default") == 0
    out = capsys.readouterr().out
    if expected is None:
        assert "fake:inherits" not in out and "fake:approved" not in out
    else:
        assert f"群 fake:inherits：{expected}" in out
        assert f"群 fake:approved：{expected}" in out
    assert "fake:overrides" not in out


def test_set_without_names_and_dotted_chat_id(cli):
    assert grant("set", "--group", "fake:room.1") == 0
    assert load_config(cli).group_skills == {"fake:room.1": ()}
    assert grant("unset", "--group", "fake:room.1") == 0
    assert load_config(cli).group_skills == {}


def test_bad_scope_and_unknown_names(cli, capsys):
    assert grant("set", "--group", "oc_x", "a") == 1
    assert "渠道:chat_id" in capsys.readouterr().err
    assert grant("set", "--group", "fake:new", "ghost") == 0
    out = capsys.readouterr().out
    assert "尚未批准" in out and "没有安装：ghost" in out


def test_subagent_keeps_skill_sources(cli):
    assert main(["skills", "sources", "add", "o/r", "--name", "team"]) == 0
    assert grant("set", "--subagent", "a") == 0
    config = load_config(cli)
    assert "team" in [source.name for source in config.skill_sources]
    assert config.skills_subagent == ("a",)


@pytest.mark.parametrize("rejected", [False, True])
def test_reload_failure_is_reported(cli, capsys, monkeypatch, rejected):
    dispatcher = import_module("pion_agent.cli.main")
    notified = []

    async def reload(home):
        notified.append(home)
        if rejected:
            raise UserFacingError("网关拒绝热加载")
        return False

    monkeypatch.setattr(dispatcher, "notify_reload", reload)
    lock = GatewayLock(cli.lock_file)
    lock.acquire()
    try:
        assert grant("set", "--global") == 0
    finally:
        lock.release()
    assert "尚未生效" in capsys.readouterr().out
    assert notified == [cli]
    assert load_config(cli).skills_allow == ()


def test_show_reports_source_missing_and_unenforceable(cli, capsys):
    make_skill(cli.skills_dir, "a", "name: a\ndescription: sample\nrequires_toolsets: [file]")
    update_config(cli, "group_defaults", {"toolsets": ["web", "skills", "terminal"], "skills": ["a"]})
    assert grant("show", "--group", "fake:g1") == 0
    out = capsys.readouterr().out
    assert "来源：群默认清单" in out and "toolset: file" in out and "无法强制" in out
    assert "groups.fake:g1.toolsets: [web, skills, terminal, file]" in out


def test_show_group_defaults_suggests_toolsets_command(cli, capsys):
    make_skill(cli.skills_dir, "a", "name: a\ndescription: sample\nrequires_toolsets: [file]")
    update_config(cli, "group_defaults", {"toolsets": ["skills"], "skills": ["a"]})
    assert grant("show", "--group-default") == 0
    assert "pion-agent toolsets enable file --group-default" in capsys.readouterr().out


def test_show_toolset_hint_uses_selected_profile(cli, capsys):
    work = resolve_home("work")
    make_skill(work.skills_dir, "a", "name: a\ndescription: sample\nrequires_toolsets: [file]")
    update_config(work, "group_defaults", {"toolsets": ["skills"], "skills": ["a"]})
    assert main(["--profile", "work", "skills", "grant", "show", "--group-default"]) == 0
    assert "pion-agent --profile work toolsets enable file --group-default" in capsys.readouterr().out


def test_list_shows_every_configured_scope(cli, capsys):
    for scope in (("--global",), ("--subagent",), ("--group-default",),
                  ("--group", "fake:g1"), ("--dm", "fake:d1")):
        assert grant("set", *scope, "a") == 0
    capsys.readouterr()
    assert grant("list") == 0
    output = capsys.readouterr().out
    for key in ("--global", "--subagent", "--group-default", "--group fake:g1", "--dm fake:d1"):
        assert key in output


def test_show_dm_uses_owner_chat_id(cli, capsys):
    identity = Identity(cli.pairing_dir)
    code = identity.request_code("fake", "sender", "主人", "owner.chat")
    identity.approve("fake", code, owner=True)
    update_config(cli, "skills.allow", ["a"])
    assert grant("show", "--dm", "fake:owner.chat") == 0
    assert "来源：默认不限" in capsys.readouterr().out
    assert grant("show", "--dm", "fake:sender") == 0
    assert "来源：全局清单" in capsys.readouterr().out


def test_show_dm_uses_owner_added_without_pairing(cli, capsys):
    update_config(cli, "channels.pion.allow_users", ["owner-id"])
    update_config(cli, "skills.allow", ["a"])
    assert main(["owner", "add", "pion", "owner-id"]) == 0
    capsys.readouterr()
    assert grant("show", "--dm", "pion:owner-id") == 0
    output = capsys.readouterr().out
    assert "生效清单：全部" in output and "来源：默认不限" in output


@pytest.mark.parametrize("skills", [None, ["*"]])
def test_show_unrestricted_skips_enforcement_warnings(cli, capsys, skills):
    update_config(cli, "tools.restricted", ["terminal"])
    if skills is not None:
        update_config(cli, "group_defaults", {"skills": skills})
    assert grant("show", "--group", "fake:g1") == 0
    output = capsys.readouterr().out
    assert "生效清单：全部" in output
    assert "无法强制执行" not in output
    assert "清单不会生效" not in output


def test_selected_profile_receives_write_and_reload(cli, monkeypatch, capsys):
    dispatcher = import_module("pion_agent.cli.main")
    notified = []

    async def reload(home):
        notified.append(home)
        return True

    monkeypatch.setattr(dispatcher, "notify_reload", reload)
    assert main(["--profile", "work", "skills", "grant", "set", "--global", "a"]) == 0
    assert "已通知运行中的网关" in capsys.readouterr().out
    work = resolve_home("work")
    assert load_config(work).skills_allow == ("a",)
    assert load_config(cli).skills_allow is None
    assert grant("list") == 0
    assert notified == [work]
