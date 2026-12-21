from pion_agent.admin import changes_config, run_admin
from pion_agent.cli.main import main
from pion_agent.identity import Identity


def test_run_admin_pairing_approve_returns_output(home, capsys):
    identity = Identity(home.pairing_dir)
    code = identity.request_code("pion", "u1", "小明", "c1")
    result, output = run_admin(home, ["pairing", "approve", "pion", code, "--owner"])
    assert result == 0
    assert "小明" in output
    assert [record.user_id for record in identity.owners()] == ["u1"]
    assert capsys.readouterr() == ("", "")


def test_run_admin_rejects_other_commands(home, capsys):
    before = set(home.root.rglob("*"))
    for argv in (["run"], ["setup"], ["api-keys", "create", "x"], []):
        assert run_admin(home, argv) == (2, "界面里不能执行这个命令")
        assert set(home.root.rglob("*")) == before
    assert capsys.readouterr() == ("", "")


def test_run_admin_bad_arguments_do_not_exit(home, capsys):
    code, output = run_admin(home, ["pairing", "approve"])
    assert code == 2
    assert "用法" in output and "配对码" in output
    assert capsys.readouterr() == ("", "")


def test_cli_output_unchanged(home, monkeypatch, capsys):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    monkeypatch.delenv("PION_AGENT_PROFILE", raising=False)
    assert main(["pairing", "list"]) == 0
    assert capsys.readouterr().out == "没有待批准的配对，也没有已批准的用户。\n"


def test_run_admin_captures_help_without_executing(home, capsys):
    code, output = run_admin(home, ["toolsets", "enable", "--help"])
    assert code == 0
    assert "用法" in output and "--restricted" in output
    assert not home.config_file.exists()
    assert capsys.readouterr() == ("", "")


def test_changes_config_identifies_model_and_toolsets_writes():
    for argv in (
        ["model", "set", "p", "m"], ["model", "fallback", "--clear"],
        ["model", "add-provider", "p", "--base-url", "http://127.0.0.1", "--api-key-env", "KEY"],
        ["toolsets", "enable", "web"], ["toolsets", "disable", "web", "--restricted"],
    ):
        assert changes_config(argv)
    for argv in (
        [], ["model"], ["model", "--help"], ["toolsets", "list"],
        ["toolsets", "enable", "--help"], ["owner", "add", "pion", "user"],
    ):
        assert not changes_config(argv)


def test_run_admin_cron(home):
    from pion_agent.config import update_config

    assert run_admin(home, ["cron", "list"])[0] == 0
    update_config(home, "channels.pion.enabled", True)
    argv = ["cron", "add", "--schedule", "30m", "--prompt", "查日志",
            "--deliver", "pion:dm:room"]
    assert run_admin(home, argv)[0] == 0
    code, output = run_admin(home, ["cron", "list"])
    assert code == 0 and "查日志" in output and "30m" in output


def test_run_admin_mcp_and_changes_config(home):
    code, output = run_admin(home, ["mcp", "list"])
    assert code == 0 and "网关未运行" in output
    assert changes_config(["mcp", "add", "fake", "--command", "program"])
    for action in ("remove", "enable", "disable"):
        assert changes_config(["mcp", action, "fake"])
    assert not changes_config(["mcp", "test", "fake"])
    assert not changes_config(["mcp", "list"])
