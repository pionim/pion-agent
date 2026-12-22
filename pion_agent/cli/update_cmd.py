import importlib
import pkgutil
import sys
from pathlib import Path

import pion_agent
from pion_agent import REPO_URL, selfupdate, service
from pion_agent.cli import prompts
from pion_agent.config import load_config
from pion_agent.errors import UserFacingError
from pion_agent.paths import Home
from pion_agent.profiles import list_profiles
from pion_agent.tools import build_registry


def register(commands) -> None:
    parser = commands.add_parser("update", help="检查、应用或回退程序更新")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="只检查更新")
    mode.add_argument("--rollback", action="store_true", help="退回到上次更新前的提交")
    parser.add_argument("--yes", action="store_true", help="直接应用更新")
    commands.add_parser("selfcheck")
    commands.metavar = "{" + ",".join(name for name in commands.choices if name != "selfcheck") + "}"


def _root() -> Path:
    root = selfupdate.install_root()
    if root is None:
        raise selfupdate.UpdateBlocked(selfupdate._UNSUPPORTED)
    return root


def _confirm() -> bool:
    try:
        return prompts.confirm("应用这些更新？", False, read=input)
    except (EOFError, KeyboardInterrupt):
        return False


def _restart_notice(home: Home) -> None:
    print("请重启正在运行的网关")
    env = {"PION_AGENT_HOME": str(home.base_root)}
    try:
        profiles = list_profiles(env)
    except UserFacingError as error:
        print(f"无法列出运行中的 profile：{error}", file=sys.stderr)
        return
    running = [profile.name for profile in profiles if profile.running_pid is not None]
    if running:
        print(f"正在运行网关的 profile：{'、'.join(running)}")
    for profile in profiles:
        if service.is_installed(profile.name, env=env):
            print(f"请运行 pion-agent --profile {profile.name} service restart")


def run(args, home: Home) -> int:
    root = _root()
    state_file = home.base_root / "update.json"
    with selfupdate._operation(home):
        if args.rollback:
            commit = selfupdate.rollback(root, state_file=state_file)
            print(f"已退回到 {commit[:7]}")
            _restart_notice(home)
            return 0
        preview = (
            selfupdate.check(root, REPO_URL) if args.check
            else selfupdate._preview_update(root, REPO_URL)
        )

    if preview.current == preview.latest:
        print("已是最新")
        return 0
    for commit in preview.commits:
        print(commit)
    if args.check:
        if not preview.commits:
            print("没有可应用的新提交，本地有额外的提交")
        return 0
    if preview.commits and not args.yes and not _confirm():
        print("已取消更新")
        return 0

    with selfupdate._operation(home, preview):
        status, success = selfupdate.update(root, REPO_URL, state_file=state_file)
    if not success:
        state = selfupdate._read_state(state_file)
        print(f"{state['failure']}\n已退回到 {status.current[:7]}", file=sys.stderr)
        return 1
    if status.current == status.latest:
        print("已是最新")
    else:
        print(f"已更新到 {status.latest[:7]}")
        _restart_notice(home)
    return 0


def selfcheck(home: Home) -> int:
    try:
        for module in pkgutil.walk_packages(
            pion_agent.__path__, prefix=f"{pion_agent.__name__}.",
        ):
            importlib.import_module(module.name)
        build_registry()
    except Exception as error:  # noqa: BLE001
        raise UserFacingError(f"自检无法导入模块或构建工具注册表（{type(error).__name__}）") from None
    load_config(home)
    return 0


def doctor_line(home: Home) -> str:
    try:
        with selfupdate._operation(home):
            status = selfupdate.check(_root(), REPO_URL)
    except UserFacingError as error:
        return f"检查更新失败：{error}"
    if status.current == status.latest:
        return "已是最新"
    count = len(status.commits)
    if not count:
        return "本地有额外的提交"
    return f"有 {count} 个新提交，运行 pion-agent update"
