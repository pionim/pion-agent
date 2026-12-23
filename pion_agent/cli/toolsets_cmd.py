import sys
from dataclasses import replace

from pion_agent.browser.manager import browser_unavailable_reason
from pion_agent.config import (
    Config,
    _config_transaction,
    _parse_config,
    group_toolsets_for,
)
from pion_agent.errors import UserFacingError
from pion_agent.grants import groups_losing_skills, known_group_keys
from pion_agent.i18n import Lang, resolve_language, t
from pion_agent.identity import Identity
from pion_agent.paths import Home
from pion_agent.tools.registry import ToolRegistry, configured_mcp_toolsets


def register(commands, *, lang: Lang = "zh") -> None:
    parser = commands.add_parser("toolsets", help=t(lang, "cli.toolsets"))
    actions = parser.add_subparsers(dest="action", required=True, title=t(lang, 'toolsets.actions'))
    actions.add_parser("list", help=t(lang, 'toolsets.list'))
    for action, label in (("enable", t(lang, 'toolsets.enable')), ("disable", t(lang, 'toolsets.disable'))):
        command = actions.add_parser(action, help=t(lang, 'toolsets.action_help', action=label))
        command.add_argument("name", metavar=t(lang, 'toolsets.name'))
        scope = command.add_mutually_exclusive_group()
        scope.add_argument("--restricted", action="store_true", help=t(lang, 'toolsets.restricted_scope'))
        scope.add_argument("--group-default", action="store_true", help=t(lang, 'toolsets.group_scope'))


def _report_group_default(home: Home, config: Config, names: list[str], out) -> None:
    lang = resolve_language(config.language)
    if config.has_group_defaults:
        return
    group_keys = known_group_keys(config, Identity(home.pairing_dir).approved_groups())
    updated = replace(config, has_group_defaults=True, group_default_toolsets=tuple(names))
    affected = [
        key for key in groups_losing_skills(updated, group_keys)
        if "skills" in group_toolsets_for(config, *key.split(":", 1))
    ]
    if affected:
        print(t(lang, 'toolsets.groups_losing_skills', groups=("、" if lang == "zh" else ", ").join(affected)), file=out)


def run(args, home: Home, config: Config, registry: ToolRegistry, out=sys.stdout) -> int:
    lang = resolve_language(config.language)
    registered = sorted(set(registry.toolsets()) | configured_mcp_toolsets(config))
    owner = registered if config.owner_toolsets is None else config.owner_toolsets
    restricted = config.restricted_toolsets
    group_default = restricted if config.group_default_toolsets is None else config.group_default_toolsets
    if args.action == "list":
        print(t(lang, 'toolsets.columns'), file=out)
        for name in registered:
            reason = browser_unavailable_reason(config) if name == "browser" else None
            detail = (t(lang, 'toolsets.unavailable', reason=reason),) if reason else ()
            print(
                name, t(lang, 'toolsets.on') if name in owner else t(lang, 'toolsets.off'), t(lang, 'toolsets.on') if name in restricted else t(lang, 'toolsets.off'),
                t(lang, 'toolsets.on') if name in group_default else t(lang, 'toolsets.off'),
                *detail, sep="\t", file=out,
            )
        return 0

    name = args.name
    if name == "files" and name not in registered:
        name = "file"
    if name not in registered:
        raise UserFacingError(t(lang, 'toolsets.unknown', name=args.name, toolsets=("、" if lang == "zh" else ", ").join(registered)))

    with _config_transaction(home) as raw:
        latest = _parse_config(home, raw)
        if args.group_default:
            section, key = "group_defaults", "toolsets"
            enabled = latest.group_default_toolsets
            if enabled is None:
                enabled = latest.restricted_toolsets
            role = t(lang, "toolsets.group_default")
        elif args.restricted:
            section, key = "tools", "restricted"
            enabled = latest.restricted_toolsets
            role = t(lang, "toolsets.restricted")
        else:
            section, key = "tools", "owner"
            enabled = latest.owner_toolsets
            if enabled is None:
                enabled = sorted(set(registry.toolsets()) | configured_mcp_toolsets(latest))
            role = t(lang, "toolsets.owner")
        names = list(dict.fromkeys(enabled))
        if args.action == "enable":
            if name not in names:
                names.append(name)
            status = t(lang, "toolsets.enabled")
        else:
            if name in names:
                names.remove(name)
            status = t(lang, "toolsets.disabled")
        changed = (name in names) != (name in enabled)
        if changed:
            raw[section] = {**(raw.get(section) or {}), key: names}
    if args.group_default and changed:
        _report_group_default(home, latest, names, out)
    print(t(lang, 'toolsets.changed', status=status, role=role, name=name), file=out)
    return 0
