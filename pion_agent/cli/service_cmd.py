import getpass
import os
import subprocess
from collections.abc import Sequence
from sys import platform

from pion_agent import service
from pion_agent.config import profile_language
from pion_agent.i18n import Lang, t
from pion_agent.paths import Home

_ACTIONS = ("install", "uninstall", "status", "start", "stop", "restart")


def register(commands, *, lang: Lang = "zh") -> None:
    parser = commands.add_parser("service", help=t(lang, "service.help"))
    actions = parser.add_subparsers(dest="action", required=True, title=t(lang, "cli.actions"))
    for action in _ACTIONS:
        actions.add_parser(action, help=t(lang, f"service.{action}"))


def _run_command(args: Sequence[str], *, timeout: float = 30) -> subprocess.CompletedProcess:
    env = {key: os.environ[key] for key in (
        "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL",
        "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR",
    ) if key in os.environ}
    try:
        return subprocess.run(args, check=False, capture_output=True, text=True, errors="replace",
                              timeout=timeout, env=env)
    except FileNotFoundError:
        return subprocess.CompletedProcess(args, 127, "", f"找不到 {args[0]} 命令")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", f"等待 {args[0]} 返回超时")
    except OSError:
        return subprocess.CompletedProcess(args, 1, "", f"无法启动 {args[0]} 命令")


def install_notes(home: Home, spec: service.ServiceSpec, *, lang: Lang = "zh") -> list[str]:
    if spec.kind == "launchd":
        notes = [t(lang, "setup.service_log", target=home.logs_dir.absolute() / "service.log")]
    else:
        notes = [t(lang, "setup.service_log", target=f"journalctl --user-unit {spec.unit_path.name}")]
        user = getpass.getuser()
        linger = _run_command(["loginctl", "show-user", user, "-p", "Linger"], timeout=2)
        if linger.returncode or linger.stdout.strip() != "Linger=yes":
            notes.append(t(lang, "setup.service_linger", user=user))
    notes.append(t(lang, "setup.service_status", command=f"pion-agent --profile {home.profile} service status"))
    return notes


def run(args, home: Home) -> int:
    lang = profile_language(home)
    action = args.action
    command = f"pion-agent --profile {home.profile} service"
    if action == "install":
        spec = service.install(home, runner=_run_command, platform=platform)
        print(t(lang, "service.installed_path", path=spec.unit_path))
        for line in install_notes(home, spec, lang=lang):
            print(line)
    elif action == "uninstall":
        removed = service.uninstall(home, runner=_run_command, platform=platform)
        print(t(lang, "service.uninstalled") if removed else t(lang, "service.absent"))
    elif action == "status":
        current = service.status(home, runner=_run_command, platform=platform)
        if not current["installed"]:
            print(t(lang, "service.absent"))
        elif current["running"]:
            print(t(lang, "service.running", pid=current["pid"]))
        else:
            print(t(lang, "service.inactive"))
        if current["stale"]:
            print(t(lang, "service.stale", command=command))
    else:
        service.control(home, action, runner=_run_command, platform=platform)
        print(t(lang, "service.requested", action=t(lang, f"service.{action}")))
    return 0
