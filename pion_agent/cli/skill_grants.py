"""查看和修改技能授权清单。"""

import os
import shlex
import sys
from collections.abc import Collection

import yaml

from pion_agent.config import (
    Config,
    group_toolsets_for,
    load_config,
    load_secrets,
    set_skill_grant,
)
from pion_agent.errors import UserFacingError
from pion_agent.grants import chat_grant, known_group_keys, unenforceable
from pion_agent.identity import Identity, Role
from pion_agent.paths import DEFAULT_PROFILE, Home
from pion_agent.skills import SkillLibrary
from pion_agent.tools import build_registry
from pion_agent.tools.registry import configured_mcp_toolsets

WRITE_ACTIONS = frozenset({"add", "remove", "set", "unset"})
_SOURCE_LABELS = {
    "global": "全局清单",
    "group": "群专属清单",
    "group_defaults": "群默认清单",
    "group_defaults_empty": "群默认配置下的空清单",
    "dm": "私聊专属清单",
    "subagent": "子 agent 清单",
    "unset": "默认不限",
}


def toolset_enable_hint(
    home: Home, config: Config, toolset: str, *, flag: str = "", group_key: str | None = None,
) -> str:
    if group_key is not None:
        if group_key not in config.group_toolsets:
            inherited = group_toolsets_for(config, *group_key.split(":", 1))
            names = list(dict.fromkeys((*inherited, toolset)))
            value = yaml.safe_dump(names, default_flow_style=True, allow_unicode=True).strip()
            return f"请配置 groups.{group_key}.toolsets: {value}。"
        return f"请在 groups.{group_key}.toolsets 中启用 {toolset}。"
    command = ["pion-agent"]
    if home.profile != DEFAULT_PROFILE:
        command.extend(("--profile", home.profile))
    command.extend(("toolsets", "enable", toolset))
    if flag:
        command.append(flag)
    return f"可运行 {shlex.join(command)}。"


def register(subcommands) -> None:
    parser = subcommands.add_parser("grant", help="查看和管理技能授权")
    actions = parser.add_subparsers(dest="grant_action", title="操作", required=True)
    actions.add_parser("list", help="列出已设置的授权范围")
    for action, label in (
        ("show", "查看生效清单"), ("add", "添加技能"), ("remove", "移除技能"),
        ("set", "设置清单"), ("unset", "删除清单设置"),
    ):
        command = actions.add_parser(action, help=label)
        scope = command.add_mutually_exclusive_group(required=True)
        for name in ("global", "group-default", "subagent"):
            scope.add_argument(f"--{name}", dest="scope", action="store_const", const=name)
        scope.add_argument("--group", metavar="渠道:chat_id")
        scope.add_argument("--dm", metavar="渠道:chat_id")
        if action in ("add", "remove", "set"):
            command.add_argument("names", nargs="*" if action == "set" else "+", metavar="技能名")


def _summary(names: Collection[str] | None) -> str:
    if names is None or "*" in names:
        return "全部"
    return "、".join(sorted(names)) or "空清单"


def _list(config: Config, out) -> None:
    entries = [
        ("--global", config.skills_allow),
        ("--group-default", config.group_default_skills),
        ("--subagent", config.skills_subagent),
        *((f"--group {key}", names) for key, names in sorted(config.group_skills.items())),
        *((f"--dm {key}", names) for key, names in sorted(config.dm_skills.items())),
    ]
    configured = [(scope, names) for scope, names in entries if names is not None]
    for scope, names in configured:
        print(f"{scope}：{_summary(names)}", file=out)
    if not configured:
        print("尚未设置技能授权清单。", file=out)


def _target(args) -> tuple[str, str | None, str, str]:
    if args.scope is not None:
        return args.scope, None, "", ""
    scope, key = ("group", args.group) if args.group is not None else ("dm", args.dm)
    channel, _, chat_id = key.partition(":")
    if not channel or not chat_id or any(char.isspace() for char in key):
        raise UserFacingError("会话必须使用 渠道:chat_id 格式")
    return scope, key, channel, chat_id


def _role_for_dm(identity: Identity, channel: str, chat_id: str) -> Role:
    if (channel, chat_id) == ("local", "local") or any(
        (record.channel, record.chat_id or record.user_id) == (channel, chat_id)
        for record in identity.owners()
    ):
        return Role.OWNER
    return Role.RESTRICTED


def _effective(
    config: Config, scope: str, channel: str, chat_id: str, role: Role,
) -> tuple[frozenset[str] | None, str]:
    if scope in ("group-default", "group", "dm"):
        kind = "dm" if scope == "dm" else "group"
        return chat_grant(config, kind, channel, chat_id, role)
    names, source = (
        (config.skills_subagent, "subagent") if scope == "subagent" else (config.skills_allow, "global")
    )
    if names is None:
        return None, "unset"
    return (None if "*" in names else frozenset(names)), source


def _show(
    home: Home, config: Config, scope: str, channel: str, chat_id: str, role: Role, out,
) -> None:
    names, source = _effective(config, scope, channel, chat_id, role)
    builtin = set(build_registry().toolsets())
    registered = builtin | configured_mcp_toolsets(config)
    if scope in ("group", "group-default"):
        toolsets = group_toolsets_for(config, channel, chat_id)
    elif role is Role.OWNER:
        toolsets = registered if config.owner_toolsets is None else config.owner_toolsets
    else:
        toolsets = config.restricted_toolsets
    print(f"生效清单：{_summary(names)}", file=out)
    print(f"来源：{_SOURCE_LABELS[source]}", file=out)
    print(f"工具集：{_summary(toolsets)}", file=out)
    if names is not None and (unsafe := unenforceable(toolsets, builtin)):
        print(f"这些工具集无法强制执行技能授权：{'、'.join(unsafe)}", file=out)
    if names and "skills" not in toolsets:
        print("未启用 skills 工具集，清单不会生效。", file=out)
    library = SkillLibrary(home.skills_dir, env=os.environ | load_secrets(home),
                           toolsets=registered.intersection(toolsets))
    skills, _ = library.with_allowed(names).scan()
    if names is not None:
        _warn_missing(names - {skill.name for skill in skills}, out)
    for skill in skills:
        if skill.missing:
            print(f"{skill.name} 缺少：{'、'.join(skill.missing)}", file=out)
        for item in skill.missing:
            if item.startswith("toolset: "):
                toolset = item.removeprefix("toolset: ")
                if toolset not in registered:
                    continue
                flag = (
                    "--group-default" if scope == "group-default"
                    else "--restricted" if role is Role.RESTRICTED
                    else ""
                )
                group_key = f"{channel}:{chat_id}" if scope == "group" else None
                hint = toolset_enable_hint(home, config, toolset, flag=flag, group_key=group_key)
                print(f"  {hint}", file=out)


def _warn_missing(names: Collection[str], out) -> None:
    if names:
        print(f"没有安装：{'、'.join(sorted(names))}", file=out)


def _report_changed_group_grants(before: Config, after: Config, groups: Collection[str], out) -> None:
    for key in sorted(groups):
        channel, _, chat_id = key.partition(":")
        if not channel or not chat_id:
            continue
        old, _ = chat_grant(before, "group", channel, chat_id, Role.RESTRICTED)
        new, _ = chat_grant(after, "group", channel, chat_id, Role.RESTRICTED)
        if old != new:
            print(f"群 {key}：{_summary(new)}", file=out)


def run(args, home: Home, out=sys.stdout) -> int:
    from pion_agent.cli.main import _build_identity

    config = load_config(home)
    action = args.grant_action
    if action == "list":
        _list(config, out)
        return 0
    scope, key, channel, chat_id = _target(args)
    identity = _build_identity(home, config)
    role = Role.OWNER if scope == "subagent" else Role.RESTRICTED
    if scope == "dm":
        role = _role_for_dm(identity, channel, chat_id)
    if action == "show":
        _show(home, config, scope, channel, chat_id, role, out)
        return 0

    if action == "unset":
        names = None
    elif action == "set":
        names = list(dict.fromkeys(args.names))
    else:
        current, _ = _effective(config, scope, channel, chat_id, role)
        if current is None:
            raise UserFacingError("当前清单是全部，请用 skills grant set 设置明确的清单")
        names = sorted(current.union(args.names) if action == "add" else current.difference(args.names))

    groups = (
        known_group_keys(config, identity.approved_groups())
        if action == "unset" and scope == "group-default" and config.has_group_defaults
        else set()
    )
    installed, _ = SkillLibrary(home.skills_dir, env={}, toolsets=()).scan() if names else ([], [])
    set_skill_grant(home, scope, key, names)
    if scope == "group" and not identity.group_approved(channel, chat_id):
        print(f"群 {key} 尚未批准。", file=out)
    if names is None:
        print("已删除此层设置，恢复继承。", file=out)
        if groups:
            _report_changed_group_grants(config, load_config(home), groups, out)
    else:
        print(f"已设置技能授权：{_summary(names)}", file=out)
        _warn_missing(set(names) - {"*"} - {skill.name for skill in installed}, out)
    return 0
