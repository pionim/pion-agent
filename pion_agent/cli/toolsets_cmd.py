import sys
from dataclasses import replace

from pion_agent.browser.manager import browser_unavailable_reason
from pion_agent.config import Config, group_toolsets_for, update_config
from pion_agent.errors import UserFacingError
from pion_agent.grants import groups_losing_skills, known_group_keys
from pion_agent.identity import Identity
from pion_agent.paths import Home
from pion_agent.tools.registry import ToolRegistry, configured_mcp_toolsets


def register(commands) -> None:
    parser = commands.add_parser("toolsets", help="查看或启停工具集")
    actions = parser.add_subparsers(dest="action", required=True, title="操作")
    actions.add_parser("list", help="列出工具集")
    for action, label in (("enable", "启用"), ("disable", "停用")):
        command = actions.add_parser(action, help=f"{label}工具集")
        command.add_argument("name", metavar="名字")
        scope = command.add_mutually_exclusive_group()
        scope.add_argument("--restricted", action="store_true", help="用于受限用户")
        scope.add_argument("--group-default", action="store_true", help="用于群默认工具集")


def _write_group_default(home: Home, config: Config, names: list[str], out) -> None:
    previous = config.raw.get("group_defaults")
    update_config(home, "group_defaults", {**(previous or {}), "toolsets": names}, expected=previous)
    if config.has_group_defaults:
        return
    group_keys = known_group_keys(config, Identity(home.pairing_dir).approved_groups())
    updated = replace(config, has_group_defaults=True, group_default_toolsets=tuple(names))
    affected = [
        key for key in groups_losing_skills(updated, group_keys)
        if "skills" in group_toolsets_for(config, *key.split(":", 1))
    ]
    if affected:
        print(f"首次设置群默认值后，这些群将没有授权技能：{'、'.join(affected)}", file=out)


def run(args, home: Home, config: Config, registry: ToolRegistry, out=sys.stdout) -> int:
    registered = sorted(set(registry.toolsets()) | configured_mcp_toolsets(config))
    owner = registered if config.owner_toolsets is None else config.owner_toolsets
    restricted = config.restricted_toolsets
    group_default = restricted if config.group_default_toolsets is None else config.group_default_toolsets
    if args.action == "list":
        print("工具集\t主人\t受限用户\t群默认", file=out)
        for name in registered:
            reason = browser_unavailable_reason(config) if name == "browser" else None
            detail = (f"不可用：{reason}",) if reason else ()
            print(
                name, "开" if name in owner else "关", "开" if name in restricted else "关",
                "开" if name in group_default else "关",
                *detail, sep="\t", file=out,
            )
        return 0

    name = args.name
    if name == "files" and name not in registered:
        name = "file"
    if name not in registered:
        raise UserFacingError(f"未知工具集：{args.name}。可用工具集：{'、'.join(registered)}")

    if args.group_default:
        key, enabled, role = "group-default", group_default, "群默认"
    elif args.restricted:
        key, enabled, role = "restricted", restricted, "受限用户"
    else:
        key, enabled, role = "owner", owner, "主人"
    names = list(dict.fromkeys(enabled))
    if args.action == "enable":
        if name not in names:
            names.append(name)
        status = "已启用"
    else:
        if name in names:
            names.remove(name)
        status = "已停用"
    if (name in names) != (name in enabled):
        if args.group_default:
            _write_group_default(home, config, names, out)
        else:
            update_config(home, f"tools.{key}", names)
    print(f"{status}{role}的 {name} 工具集。", file=out)
    return 0
