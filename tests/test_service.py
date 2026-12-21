import os
import plistlib
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from pion_agent import service
from pion_agent.errors import UserFacingError
from pion_agent.lock import GatewayLock
from pion_agent.paths import Home


class Recorder:
    def __init__(self, replies=None):
        self.calls = []
        self.replies = replies or {}

    def __call__(self, args):
        command = tuple(args)
        self.calls.append(command)
        code, stdout, stderr = self.replies.get(command, (0, "", ""))
        return subprocess.CompletedProcess(args, code, stdout, stderr)


@pytest.fixture
def configured(home):
    home.config_file.write_text(
        "providers:\n  demo:\n    base_url: http://127.0.0.1:1/v1\n"
        "    api_key_env: SERVICE_TEST_KEY\nmodels:\n  chat: {provider: demo, model: test}\n"
    )
    home.env_file.write_text("SERVICE_TEST_KEY=service-test-secret\n")
    return home


@pytest.mark.parametrize("profile", ["default", "work"])
def test_spec_paths_and_labels(tmp_path, profile):
    home = Home(tmp_path / "agent", profile)
    for platform, relative, kind in (
        ("darwin", f"Library/LaunchAgents/com.pion-agent.{profile}.plist", "launchd"),
        ("linux", f".config/systemd/user/pion-agent-{profile}.service", "systemd"),
    ):
        spec = service.service_spec(home, platform=platform, user_home=tmp_path)
        assert (spec.profile, spec.label, spec.unit_path, spec.kind) == (
            profile, f"com.pion-agent.{profile}", tmp_path / relative, kind,
        )


def test_unsupported_platform(home):
    with pytest.raises(UserFacingError, match="这个系统不支持安装后台服务"):
        service.service_spec(home, platform="win32")


def test_launchd_plist_fields(home, tmp_path):
    spec = service.service_spec(home, platform="darwin", user_home=tmp_path)
    assert plistlib.loads(service.render_launchd(
        home, spec, python="/some venv/bin/python", env={"PATH": "/bin"},
    )) == {
        "Label": "com.pion-agent.default",
        "ProgramArguments": ["/some venv/bin/python", "-m", "pion_agent",
                             "--profile", "default", "run"],
        "EnvironmentVariables": {"PATH": "/bin", "PYTHONUNBUFFERED": "1"},
        "WorkingDirectory": str(home.root),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 30,
        "ProcessType": "Background",
        "StandardOutPath": str(home.logs_dir / "service.log"),
        "StandardErrorPath": str(home.logs_dir / "service.log"),
    }


def test_systemd_unit_fields(home, tmp_path):
    spec = service.service_spec(home, platform="linux", user_home=tmp_path)
    unit = service.render_systemd(
        home, spec, python="/some venv/bin/python", env={"PATH": "/bin"},
    )
    sections = {}
    for line in unit.splitlines():
        if line.startswith("["):
            sections[line] = fields = []
        elif line:
            fields.append(line)
    assert 'ExecStart="/some venv/bin/python" -m pion_agent --profile default run' in (
        sections["[Service]"]
    )
    assert {"Restart=on-failure", "RestartSec=10", 'Environment="PATH=/bin"',
            'Environment="PYTHONUNBUFFERED=1"', "StandardOutput=journal",
            "StandardError=journal"} <= set(sections["[Service]"])
    assert {"StartLimitIntervalSec=300", "StartLimitBurst=5"} <= set(sections["[Unit]"])
    assert "WantedBy=default.target" in sections["[Install]"]


def test_systemd_unit_escapes_paths(home, tmp_path):
    spec = service.service_spec(home, platform="linux", user_home=tmp_path)
    unit = service.render_systemd(
        home, spec, python='/venv %n ${project} "test"/bin/python',
        env={"PATH": "/opt/%n:\\bin\n/bin"},
    )
    assert (
        r'ExecStart=":/venv %%n ${project} \"test\"/bin/python"'
        ' -m pion_agent --profile default run'
    ) in unit.splitlines()
    assert r'Environment="PATH=/opt/%%n:\\bin\n/bin"' in unit.splitlines()


def test_no_secrets_in_unit(configured, tmp_path):
    env = {"PATH": "/bin", "PION_AGENT_HOME": str(configured.root),
           "SERVICE_TEST_KEY": "secret-from-environment"}
    mac = service.service_spec(configured, platform="darwin", user_home=tmp_path)
    linux = service.service_spec(configured, platform="linux", user_home=tmp_path)
    plist = service.render_launchd(configured, mac, env=env)
    unit = service.render_systemd(configured, linux, env=env)
    for output in (plist.decode(), unit):
        assert "SERVICE_TEST_KEY" not in output
        assert "secret-from-environment" not in output
        assert "service-test-secret" not in output
    assert plistlib.loads(plist)["EnvironmentVariables"]["PION_AGENT_HOME"] == str(
        configured.root
    )
    assert f'Environment="PION_AGENT_HOME={configured.root}"' in unit


@pytest.mark.parametrize("loaded", [False, True])
def test_install_launchd_calls(configured, tmp_path, loaded):
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/com.pion-agent.default"
    probe = ("launchctl", "print", target)
    runner = Recorder({probe: (0, "", "") if loaded else (113, "", "not loaded")})
    result = service.install(configured, runner=runner, platform="darwin", user_home=tmp_path)
    path = tmp_path / "Library/LaunchAgents/com.pion-agent.default.plist"
    assert result.unit_path == path and path.is_file()
    assert stat.S_IMODE((configured.logs_dir / "service.log").stat().st_mode) == 0o600
    assert runner.calls == [
        probe, *([("launchctl", "bootout", target)] if loaded else []),
        ("launchctl", "bootstrap", domain, str(path)),
    ]


def test_install_systemd_calls(configured, tmp_path):
    calls = []
    path = tmp_path / ".config/systemd/user/pion-agent-default.service"

    def runner(args):
        assert path.is_file()
        calls.append(tuple(args))
        return subprocess.CompletedProcess(args, 0, "", "")

    result = service.install(configured, runner=runner, platform="linux", user_home=tmp_path)
    assert result.unit_path == path
    assert calls == [
        ("systemctl", "--user", "daemon-reload"),
        ("systemctl", "--user", "enable", "--now", "pion-agent-default.service"),
    ]


def test_install_failure_removes_unit(configured, tmp_path):
    enable = ("systemctl", "--user", "enable", "--now", "pion-agent-default.service")
    reload = ("systemctl", "--user", "daemon-reload")
    disable = ("systemctl", "--user", "disable", "--now", "pion-agent-default.service")
    runner = Recorder({
        enable: (1, "", "first diagnostic\nlast diagnostic service-test-secret\n\n"),
    })
    with pytest.raises(UserFacingError, match="last diagnostic") as caught:
        service.install(configured, runner=runner, platform="linux", user_home=tmp_path)
    assert "first diagnostic" not in str(caught.value)
    assert "service-test-secret" not in str(caught.value)
    assert runner.calls == [reload, enable, disable, reload]
    assert not (tmp_path / ".config/systemd/user/pion-agent-default.service").exists()


def test_install_requires_configured_model(home, tmp_path):
    runner = Recorder()
    with pytest.raises(UserFacingError, match="setup"):
        service.install(home, runner=runner, platform="linux", user_home=tmp_path)
    assert runner.calls == []
    assert not (tmp_path / ".config").exists()


def test_install_refuses_foreground_gateway(configured, tmp_path):
    lock = GatewayLock(configured.lock_file)
    lock.acquire()
    try:
        with pytest.raises(UserFacingError, match="先停止"):
            service.install(configured, runner=Recorder(), platform="linux", user_home=tmp_path)
    finally:
        lock.release()
    assert not (tmp_path / ".config/systemd").exists()


def test_install_allows_gateway_owned_by_service(configured, tmp_path):
    probe = ("systemctl", "--user", "show", "--property=MainPID", "pion-agent-default.service")
    runner = Recorder({probe: (0, f"MainPID={os.getpid()}\n", "")})
    lock = GatewayLock(configured.lock_file)
    lock.acquire()
    try:
        spec = service.install(configured, runner=runner, platform="linux", user_home=tmp_path)
        assert spec.unit_path.is_file()
        assert runner.calls[0] == probe
        assert runner.calls[-1] == ("systemctl", "--user", "restart", "pion-agent-default.service")
    finally:
        lock.release()


_UNIT = "pion-agent-default.service"
_PROBE = ("systemctl", "--user", "show", "--property=MainPID", _UNIT)
_RELOAD = ("systemctl", "--user", "daemon-reload")
_ENABLE = ("systemctl", "--user", "enable", "--now", _UNIT)
_RESTART = ("systemctl", "--user", "restart", _UNIT)


def _existing_unit(tmp_path):
    path = tmp_path / ".config/systemd/user" / _UNIT
    path.parent.mkdir(parents=True)
    path.write_text("[Service]\nExecStart=/old/python -m pion_agent run\n")
    return path


def test_reinstall_systemd_restarts_running_service(configured, tmp_path):
    path = _existing_unit(tmp_path)
    runner = Recorder({_PROBE: (0, "MainPID=4321\n", "")})
    service.install(configured, runner=runner, platform="linux", user_home=tmp_path)
    assert runner.calls == [_PROBE, _RELOAD, _ENABLE, _RESTART]
    assert "/old/python" not in path.read_text()


def test_reinstall_systemd_stopped_service_is_not_restarted(configured, tmp_path):
    _existing_unit(tmp_path)
    runner = Recorder({_PROBE: (0, "MainPID=0\n", "")})
    service.install(configured, runner=runner, platform="linux", user_home=tmp_path)
    assert runner.calls == [_PROBE, _RELOAD, _ENABLE]


def test_reinstall_systemd_restart_failure_is_reported(configured, tmp_path):
    _existing_unit(tmp_path)
    runner = Recorder({
        _PROBE: (0, "MainPID=4321\n", ""),
        _RESTART: (1, "", "Job for pion-agent-default.service failed\n"),
    })
    path = tmp_path / ".config/systemd/user" / _UNIT
    with pytest.raises(UserFacingError, match="Job for") as caught:
        service.install(configured, runner=runner, platform="linux", user_home=tmp_path)
    message = str(caught.value)
    assert "重启" in message
    assert "pion-agent --profile default service restart" in message
    assert f"journalctl --user-unit {_UNIT}" in message
    # 新单元已写入并启用，重启失败不应把它清掉。
    assert runner.calls == [_PROBE, _RELOAD, _ENABLE, _RESTART]
    assert "/old/python" not in path.read_text()


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_uninstall_when_absent_returns_false(home, tmp_path, platform):
    runner = Recorder()
    assert service.uninstall(home, runner=runner, platform=platform, user_home=tmp_path) is False
    assert runner.calls == []


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_status_stale_python(home, tmp_path, platform):
    spec = service.service_spec(home, platform=platform, user_home=tmp_path)
    spec.unit_path.parent.mkdir(parents=True)
    render = service.render_launchd if platform == "darwin" else service.render_systemd
    for python, stale in ((sys.executable, False), (str(tmp_path / "missing"), True),
                          (str(tmp_path / "other python"), True)):
        if python.endswith("other python"):
            Path(python).touch()
        content = render(home, spec, python=python, env={})
        spec.unit_path.write_bytes(content.encode() if isinstance(content, str) else content)
        assert service.status(home, runner=Recorder(), platform=platform, user_home=tmp_path) == {
            "installed": True, "running": False, "pid": None, "stale": stale,
        }
    spec.unit_path.write_text('<?xml version="1.0"?><plist><dict>')
    assert service.status(home, runner=Recorder(), platform=platform, user_home=tmp_path) == {
        "installed": True, "running": False, "pid": None, "stale": True,
    }


def test_is_installed(home, tmp_path):
    for platform, relative in (
        ("darwin", "Library/LaunchAgents/com.pion-agent.work.plist"),
        ("linux", ".config/systemd/user/pion-agent-work.service"),
    ):
        assert not service.is_installed("work", platform=platform, env={"HOME": str(tmp_path)})
        path = tmp_path / relative
        path.parent.mkdir(parents=True)
        path.touch()
        assert service.is_installed("work", platform=platform, user_home=tmp_path)
        assert service.is_installed("work", platform=platform, env={"HOME": str(tmp_path)})
        assert not service.is_installed("default", platform=platform, user_home=tmp_path)
    assert not service.is_installed("work", platform="win32", user_home=tmp_path)


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_unit_file_mode_0644(configured, tmp_path, platform):
    spec = service.install(configured, runner=Recorder(), platform=platform, user_home=tmp_path)
    assert stat.S_IMODE(spec.unit_path.stat().st_mode) == 0o644


def test_python_dash_m_entry():
    commands = ([sys.executable, "-m", "pion_agent"],
                [str(Path(sys.executable).with_name("pion-agent"))])
    module, script = [
        subprocess.run([*command, "--help"], check=False, capture_output=True, text=True, timeout=5)
        for command in commands
    ]
    assert module.returncode == script.returncode == 0, module.stderr or script.stderr
    assert module.stdout == script.stdout
    assert "用法：pion-agent" in module.stdout
