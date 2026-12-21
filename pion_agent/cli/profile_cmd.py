import sys

from pion_agent import service
from pion_agent.config import load_config
from pion_agent.errors import UserFacingError
from pion_agent.profiles import (
    _BUILT_IN_CHANNELS,
    _existing_home,
    clone_profile,
    create_profile,
    delete_profile,
    list_profiles,
)
from pion_agent.skills import SkillLibrary


def register(commands) -> None:
    parser = commands.add_parser("profile", help="管理独立的 profile")
    subcommands = parser.add_subparsers(dest="profile_command", title="子命令", required=True)
    subcommands.add_parser("list", help="列出 profile")
    create = subcommands.add_parser("create", help="创建空白 profile")
    create.add_argument("name", metavar="名字")
    clone = subcommands.add_parser("clone", help="克隆 profile 的设置")
    clone.add_argument("source", metavar="源")
    clone.add_argument("target", metavar="新名")
    clone.add_argument("--with-memory", action="store_true", help="同时复制记忆")
    delete = subcommands.add_parser("delete", help="永久删除 profile")
    delete.add_argument("name", metavar="名字")
    delete.add_argument("--yes", action="store_true", help="确认永久删除")
    show = subcommands.add_parser("show", help="查看 profile 详情")
    show.add_argument("name", metavar="名字")


def _confirm_delete(name: str) -> None:
    if not sys.stdin.isatty():
        raise UserFacingError("非交互终端需要用 --yes 确认永久删除")
    print(f"将删除 profile {name} 的配置、密钥、记忆与会话，此操作不可恢复。")
    try:
        reply = input("请输入完整的 profile 名确认：")
    except (EOFError, KeyboardInterrupt):
        raise UserFacingError("已取消删除") from None
    if reply != name:
        raise UserFacingError("名字不匹配，已取消删除")


def _show(name: str) -> None:
    home = _existing_home(name)
    config = load_config(home)
    chat = f"{config.chat.provider}/{config.chat.model}" if config.chat else "未配置"
    channels = [channel for channel in _BUILT_IN_CHANNELS if getattr(config, channel).enabled]
    channels.extend(
        channel for channel, settings in config.raw.get("channels", {}).items()
        if channel not in _BUILT_IN_CHANNELS
        and isinstance(settings, dict) and settings.get("enabled") is True
    )
    skills, _ = SkillLibrary(home.skills_dir, env={}, toolsets=()).scan()
    try:
        size = home.state_db.stat().st_size
    except FileNotFoundError:
        size = 0
    except OSError:
        raise UserFacingError("无法读取会话库大小，请检查主目录权限") from None
    print(f"路径：{home.root}")
    print(f"对话模型：{chat}")
    print(f"启用的渠道：{'、'.join(channels) or '无'}")
    print(f"技能数：{len(skills)}")
    print(f"会话库大小：{size} 字节")


def run(args) -> int:
    if args.profile_command == "list":
        for profile in list_profiles():
            configured = "已配置" if profile.configured else "未配置"
            pid = profile.running_pid
            status = f"运行中（进程号 {pid or '未知'}）" if pid is not None else "未运行"
            print(f"{profile.name}  {profile.home.root}  {configured}  {status}")
    elif args.profile_command == "create":
        home = create_profile(args.name)
        print(f"已创建 profile {home.profile}：{home.root}")
        print(f"请运行 pion-agent --profile {home.profile} setup")
    elif args.profile_command == "clone":
        home, hints = clone_profile(args.source, args.target, with_memory=args.with_memory)
        print(f"已克隆到 profile {home.profile}：{home.root}")
        for hint in hints:
            print(hint)
    elif args.profile_command == "delete":
        if not args.yes:
            _confirm_delete(args.name)
        delete_profile(args.name, service_installed=service.is_installed)
        print(f"已删除 profile {args.name}")
    else:
        _show(args.name)
    return 0
