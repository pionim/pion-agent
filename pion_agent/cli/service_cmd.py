import getpass
import os
import subprocess
from collections.abc import Sequence
from sys import platform

from pion_agent import service
from pion_agent.i18n import Lang, t
from pion_agent.paths import Home

_ACTIONS = {
    "install": "安装后台服务",
    "uninstall": "卸载后台服务",
    "status": "查看后台服务状态",
    "start": "启动后台服务",
    "stop": "停止后台服务",
    "restart": "重启后台服务",
}


def register(commands) -> None:
    parser = commands.add_parser("service", help="管理后台服务")
    actions = parser.add_subparsers(dest="action", required=True, title="操作")
    for action, help_text in _ACTIONS.items():
        actions.add_parser(action, help=help_text)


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
    action = args.action
    command = f"pion-agent --profile {home.profile} service"
    if action == "install":
        spec = service.install(home, runner=_run_command, platform=platform)
        print(f"已安装后台服务：{spec.unit_path}")
        for line in install_notes(home, spec):
            print(line)
    elif action == "uninstall":
        removed = service.uninstall(home, runner=_run_command, platform=platform)
        print("已卸载后台服务。" if removed else "尚未安装后台服务。")
    elif action == "status":
        current = service.status(home, runner=_run_command, platform=platform)
        if not current["installed"]:
            print("尚未安装后台服务。")
        elif current["running"]:
            print(f"后台服务运行中（进程号 {current['pid']}）。")
        else:
            print("后台服务已安装，当前未运行。")
        if current["stale"]:
            print(f"后台服务的 Python 路径已失效，请运行 {command} install")
    else:
        service.control(home, action, runner=_run_command, platform=platform)
        print(f"已请求{_ACTIONS[action]}。")
    return 0
