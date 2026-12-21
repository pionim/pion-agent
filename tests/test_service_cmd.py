import asyncio
import os
import signal
import subprocess
import sys

import pytest

from pion_agent.cli.main import main
from pion_agent.config import set_secret, update_config
from pion_agent.errors import UserFacingError
from pion_agent.lock import GatewayLock
from pion_agent.paths import resolve_home


def test_service_subcommands(tmp_path, monkeypatch, capsys):
    from pion_agent.cli import service_cmd

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PION_AGENT_HOME", str(tmp_path / "agent"))
    monkeypatch.setattr(service_cmd, "platform", "linux")
    home = resolve_home("work")
    configure_model(home)
    unit = "pion-agent-work.service"
    path = tmp_path / ".config/systemd/user" / unit
    calls = []

    def runner(args, *, timeout=30):
        calls.append(tuple(args))
        if args[0] == "loginctl":
            return subprocess.CompletedProcess(args, 0, "Linger=no\n", "")
        stdout = "MainPID=42\n" if args[2] == "show" else ""
        return subprocess.CompletedProcess(args, 0, stdout, "")

    monkeypatch.setattr(service_cmd, "_run_command", runner)
    monkeypatch.setattr(service_cmd.getpass, "getuser", lambda: "test-user")

    def run(action):
        assert main(["--profile", "work", "service", action]) == 0
        result = capsys.readouterr()
        assert not result.err
        return result.out

    assert "尚未安装" in run("status")
    output = run("install")
    assert "已安装" in output
    assert f"日志：journalctl --user-unit {unit}\n" in output
    assert "pion-agent --profile work service status" in output
    assert "loginctl enable-linger test-user" in output
    assert path.is_file()
    assert "运行中（进程号 42）" in run("status")
    assert "启动" in run("start")
    assert "停止" in run("stop")
    assert "重启" in run("restart")
    assert "已卸载" in run("uninstall")
    assert not path.exists()
    assert "尚未安装" in run("uninstall")
    assert calls == [
        ("systemctl", "--user", "daemon-reload"),
        ("systemctl", "--user", "enable", "--now", unit),
        ("loginctl", "show-user", "test-user", "-p", "Linger"),
        ("systemctl", "--user", "show", "--property=MainPID", unit),
        ("systemctl", "--user", "start", unit),
        ("systemctl", "--user", "stop", unit),
        ("systemctl", "--user", "restart", unit),
        ("systemctl", "--user", "disable", "--now", unit),
        ("systemctl", "--user", "daemon-reload"),
    ]


@pytest.mark.parametrize(("linger", "show_hint"), [("yes", False), ("no", True), (None, True)])
def test_install_linger_hint(tmp_path, monkeypatch, capsys, linger, show_hint):
    from pion_agent.cli import service_cmd

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PION_AGENT_HOME", str(tmp_path / "agent"))
    monkeypatch.setenv("SERVICE_TEST_KEY", "service-test-secret")
    monkeypatch.setattr(service_cmd, "platform", "linux")
    monkeypatch.setattr(service_cmd.getpass, "getuser", lambda: "test-user")
    configure_model(resolve_home("default"))
    probes = []

    def runner(args, *, timeout, env, **kwargs):
        assert "SERVICE_TEST_KEY" not in env
        if args[0] == "systemctl":
            return subprocess.CompletedProcess(args, 0, "", "")
        assert args == ["loginctl", "show-user", "test-user", "-p", "Linger"]
        assert 0 < timeout <= 5
        probes.append(args)
        if linger is None:
            raise subprocess.TimeoutExpired(args, timeout)
        return subprocess.CompletedProcess(args, 0, f"Linger={linger}\n", "")

    with monkeypatch.context() as patch:
        patch.setattr(service_cmd.subprocess, "run", runner)
        assert main(["service", "install"]) == 0

    result = capsys.readouterr()
    assert not result.err
    assert ("loginctl enable-linger test-user" in result.out) is show_hint
    assert len(probes) == 1


def configure_model(home):
    update_config(home, "providers.test", {
        "base_url": "http://127.0.0.1:1/v1", "api_key_env": "SERVICE_TEST_KEY",
    })
    update_config(home, "models.chat", {"provider": "test", "model": "test"})
    set_secret(home, "SERVICE_TEST_KEY", "service-test-secret")


async def test_run_exits_zero_on_sigterm(home, tmp_path):
    configure_model(home)
    # run 要求有已配置的渠道。该插件只为满足启动条件，不开放额外入口。
    plugin = home.plugins_dir / "console_test"
    plugin.mkdir(mode=0o700)
    (plugin / "plugin.yaml").write_text(
        "name: console_test\nversion: '1'\ndescription: 本地测试\napi_version: 1\n"
        "provides:\n  channels: [console_test]\n"
    )
    (plugin / "plugin.py").write_text(
        "from pion_agent.console.channel import ConsoleChannel\n"
        "class TestChannel(ConsoleChannel):\n"
        "    name = 'console_test'\n"
        "def register(ctx):\n"
        "    ctx.register_channel('console_test', lambda *args: TestChannel(()))\n"
    )
    update_config(home, "plugins.enabled", ["console_test"])
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "pion_agent", "--profile", "default", "run",
        env=os.environ | {"HOME": str(tmp_path), "PION_AGENT_HOME": str(home.root),
                          "TMPDIR": str(tmp_path)},
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        output = ""
        async with asyncio.timeout(5):
            while "网关已启动：console_test" not in output:
                line = await process.stdout.readline()
                assert line, output
                output += line.decode()
        assert home.lock_file.read_text().strip() == str(process.pid)
        lock = GatewayLock(home.lock_file)
        try:
            with pytest.raises(UserFacingError, match="网关已经在运行"):
                lock.acquire()
        finally:
            lock.release()
        process.send_signal(signal.SIGTERM)
        assert await asyncio.wait_for(process.wait(), 5) == 0
        lock.acquire()
        lock.release()
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()


def test_install_notes_launchd(tmp_path, monkeypatch):
    from pion_agent import service
    from pion_agent.cli import service_cmd

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PION_AGENT_HOME", str(tmp_path / "agent"))
    home = resolve_home("work")
    spec = service.service_spec(home, platform="darwin", user_home=tmp_path)
    notes = "\n".join(service_cmd.install_notes(home, spec))
    assert "service.log" in notes
    assert "pion-agent --profile work service status" in notes
    assert "loginctl" not in notes


def test_install_notes_systemd_mentions_journalctl(tmp_path, monkeypatch):
    from pion_agent import service
    from pion_agent.cli import service_cmd

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PION_AGENT_HOME", str(tmp_path / "agent"))
    monkeypatch.setattr(service_cmd.getpass, "getuser", lambda: "test-user")
    monkeypatch.setattr(service_cmd, "_run_command", lambda args, *, timeout=30: subprocess.CompletedProcess(
        args, 0, "Linger=no\n", ""))
    home = resolve_home("work")
    spec = service.service_spec(home, platform="linux", user_home=tmp_path)
    notes = service_cmd.install_notes(home, spec)
    assert notes[0] == f"日志：journalctl --user-unit {spec.unit_path.name}"
    assert "loginctl enable-linger test-user" in notes[1]
    assert notes[-1].endswith("service status")
