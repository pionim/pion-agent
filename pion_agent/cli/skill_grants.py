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
    profile_language,
    set_skill_grant,
)
from pion_agent.errors import UserFacingError
from pion_agent.grants import chat_grant, known_group_keys, unenforceable
from pion_agent.i18n import Lang, resolve_language, t
from pion_agent.identity import Identity, Role
from pion_agent.paths import DEFAULT_PROFILE, Home
from pion_agent.skills import SkillLibrary
from pion_agent.tools import build_registry
from pion_agent.tools.registry import configured_mcp_toolsets

WRITE_ACTIONS = frozenset({"add", "remove", "set", "unset"})



def toolset_enable_hint(
    home: Home, config: Config, toolset: str, *, flag: str = "", group_key: str | None = None,
) -> str:
    lang = resolve_language(config.language)
    if group_key is not None:
        if group_key not in config.group_toolsets:
            inherited = group_toolsets_for(config, *group_key.split(":", 1))
            names = list(dict.fromkeys((*inherited, toolset)))
            value = yaml.safe_dump(names, default_flow_style=True, allow_unicode=True).strip()
            return t(lang, 'skill_grants.group_default_hint', group=group_key, value=value)
        return t(lang, 'skill_grants.group_toolset_hint', group=group_key, toolset=toolset)
    command = ["pion-agent"]
    if home.profile != DEFAULT_PROFILE:
        command.extend(("--profile", home.profile))
    command.extend(("toolsets", "enable", toolset))
    if flag:
        command.append(flag)
    return t(lang, 'skill_grants.enable_hint', command=shlex.join(command))


def register(subcommands, *, lang: Lang = "zh") -> None:
    parser = subcommands.add_parser("grant", help=t(lang, 'skill_grants.manage'))
    actions = parser.add_subparsers(dest="grant_action", title=t(lang, 'skill_grants.actions'), required=True)
    actions.add_parser("list", help=t(lang, 'skill_grants.list'))
    for action, label in (
        ("show", t(lang, 'skill_grants.show')), ("add", t(lang, 'skill_grants.add')), ("remove", t(lang, 'skill_grants.remove')),
        ("set", t(lang, 'skill_grants.set')), ("unset", t(lang, 'skill_grants.unset')),
    ):
        command = actions.add_parser(action, help=label)
        scope = command.add_mutually_exclusive_group(required=True)
        for name in ("global", "group-default", "subagent"):
            scope.add_argument(f"--{name}", dest="scope", action="store_const", const=name)
        scope.add_argument("--group", metavar=t(lang, 'skill_grants.scope'))
        scope.add_argument("--dm", metavar=t(lang, 'skill_grants.scope'))
        if action in ("add", "remove", "set"):
            command.add_argument("names", nargs="*" if action == "set" else "+", metavar=t(lang, 'skill_grants.skill_name'))


def _summary(names: Collection[str] | None, lang: Lang) -> str:
    if names is None or "*" in names:
        return t(lang, 'skill_grants.all')
    return "、".join(sorted(names)) or t(lang, 'skill_grants.empty')


def _list(config: Config, out) -> None:
    lang = resolve_language(config.language)
    entries = [
        ("--global", config.skills_allow),
        ("--group-default", config.group_default_skills),
        ("--subagent", config.skills_subagent),
        *((f"--group {key}", names) for key, names in sorted(config.group_skills.items())),
        *((f"--dm {key}", names) for key, names in sorted(config.dm_skills.items())),
    ]
    configured = [(scope, names) for scope, names in entries if names is not None]
    for scope, names in configured:
        print(f"{scope}：{_summary(names, lang)}", file=out)
    if not configured:
        print(t(lang, 'skill_grants.no_lists'), file=out)


def _target(args, lang: Lang) -> tuple[str, str | None, str, str]:
    if args.scope is not None:
        return args.scope, None, "", ""
    scope, key = ("group", args.group) if args.group is not None else ("dm", args.dm)
    channel, _, chat_id = key.partition(":")
    if not channel or not chat_id or any(char.isspace() for char in key):
        raise UserFacingError(t(lang, 'skill_grants.invalid_scope'))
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
    lang = resolve_language(config.language)
    names, source = _effective(config, scope, channel, chat_id, role)
    builtin = set(build_registry().toolsets())
    registered = builtin | configured_mcp_toolsets(config)
    if scope in ("group", "group-default"):
        toolsets = group_toolsets_for(config, channel, chat_id)
    elif role is Role.OWNER:
        toolsets = registered if config.owner_toolsets is None else config.owner_toolsets
    else:
        toolsets = config.restricted_toolsets
    print(t(lang, 'skill_grants.effective', skills=_summary(names, lang)), file=out)
    print(t(lang, 'skill_grants.source', scope=t(lang, f"skill_grants.scope_{source}")), file=out)
    print(t(lang, 'skill_grants.toolsets', toolsets=_summary(toolsets, lang)), file=out)
    if names is not None and (unsafe := unenforceable(toolsets, builtin)):
        print(t(lang, 'skill_grants.unsafe', toolsets=("、" if lang == "zh" else ", ").join(unsafe)), file=out)
    if names and "skills" not in toolsets:
        print(t(lang, 'skill_grants.inactive'), file=out)
    library = SkillLibrary(home.skills_dir, env=os.environ | load_secrets(home),
                           toolsets=registered.intersection(toolsets))
    skills, _ = library.with_allowed(names).scan()
    if names is not None:
        _warn_missing(names - {skill.name for skill in skills}, out, lang)
    for skill in skills:
        if skill.missing:
            print(t(lang, 'skill_grants.missing', name=skill.name, requirements=("、" if lang == "zh" else ", ").join(skill.missing)), file=out)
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


def _warn_missing(names: Collection[str], out, lang: Lang) -> None:
    if names:
        print(t(lang, 'skill_grants.not_installed', skills=("、" if lang == "zh" else ", ").join(sorted(names))), file=out)


def _report_changed_group_grants(before: Config, after: Config, groups: Collection[str], out) -> None:
    lang = resolve_language(before.language)
    for key in sorted(groups):
        channel, _, chat_id = key.partition(":")
        if not channel or not chat_id:
            continue
        old, _ = chat_grant(before, "group", channel, chat_id, Role.RESTRICTED)
        new, _ = chat_grant(after, "group", channel, chat_id, Role.RESTRICTED)
        if old != new:
            print(t(lang, 'skill_grants.group', id=key, skills=_summary(new, lang)), file=out)


def run(args, home: Home, out=sys.stdout) -> int:
    lang = profile_language(home)
    from pion_agent.cli.main import _build_identity

    config = load_config(home)
    action = args.grant_action
    if action == "list":
        _list(config, out)
        return 0
    scope, key, channel, chat_id = _target(args, lang)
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
        def edit_grant(latest):
            current, _ = _effective(latest, scope, channel, chat_id, role)
            if current is None:
                raise UserFacingError(t(lang, "skill_grants.require_explicit"))
            return sorted(current.union(args.names) if action == "add" else current.difference(args.names))

        names = edit_grant

    groups = (
        known_group_keys(config, identity.approved_groups())
        if action == "unset" and scope == "group-default" and config.has_group_defaults
        else set()
    )
    names = set_skill_grant(home, scope, key, names)
    installed, _ = SkillLibrary(home.skills_dir, env={}, toolsets=()).scan() if names else ([], [])
    if scope == "group" and not identity.group_approved(channel, chat_id):
        print(t(lang, 'skill_grants.group_unapproved', id=key), file=out)
    if names is None:
        print(t(lang, 'skill_grants.restored'), file=out)
        if groups:
            _report_changed_group_grants(config, load_config(home), groups, out)
    else:
        print(t(lang, 'skill_grants.set_result', skills=_summary(names, lang)), file=out)
        _warn_missing(set(names) - {"*"} - {skill.name for skill in installed}, out, lang)
    return 0
