import sys

from pion_agent.browser.manager import browser_unavailable_reason
from pion_agent.config import Config, update_config
from pion_agent.errors import UserFacingError
from pion_agent.paths import Home
from pion_agent.tools.registry import ToolRegistry, configured_mcp_toolsets


def register(commands) -> None:
    parser = commands.add_parser("toolsets", help="查看或启停工具集")
    actions = parser.add_subparsers(dest="action", required=True, title="操作")
    actions.add_parser("list", help="列出工具集")
    for action, label in (("enable", "启用"), ("disable", "停用")):
        command = actions.add_parser(action, help=f"{label}工具集")
        command.add_argument("name", metavar="名字")
        command.add_argument("--restricted", action="store_true", help="用于受限用户")


def run(args, home: Home, config: Config, registry: ToolRegistry, out=sys.stdout) -> int:
    registered = sorted(set(registry.toolsets()) | configured_mcp_toolsets(config))
    owner = registered if config.owner_toolsets is None else config.owner_toolsets
    restricted = config.restricted_toolsets
    if args.action == "list":
        print("工具集\t主人\t受限用户", file=out)
        for name in registered:
            reason = browser_unavailable_reason(config) if name == "browser" else None
            detail = (f"不可用：{reason}",) if reason else ()
            print(
                name, "开" if name in owner else "关", "开" if name in restricted else "关",
                *detail, sep="\t", file=out,
            )
        return 0

    name = args.name
    if name == "files" and name not in registered:
        name = "file"
    if name not in registered:
        raise UserFacingError(f"未知工具集：{args.name}。可用工具集：{'、'.join(registered)}")

    key, enabled, role = (
        ("restricted", restricted, "受限用户") if args.restricted else ("owner", owner, "主人")
    )
    names = list(dict.fromkeys(enabled))
    if args.action == "enable":
        if name not in names:
            names.append(name)
            update_config(home, f"tools.{key}", names)
        status = "已启用"
    else:
        if name in names:
            names.remove(name)
            update_config(home, f"tools.{key}", names)
        status = "已停用"
    print(f"{status}{role}的 {name} 工具集。", file=out)
    return 0
