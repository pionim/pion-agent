import sys

from pion_agent.config import (
    Config,
    _config_transaction,
    _parse_config,
    _section,
    load_env_file,
)
from pion_agent.i18n import Lang, resolve_language, t
from pion_agent.paths import Home
from pion_agent.plugins.discovery import Found, discover
from pion_agent.plugins.manifest import Manifest


def register(commands, *, lang: Lang = "zh") -> None:
    parser = commands.add_parser("plugins", help=t(lang, "cli.plugins"))
    actions = parser.add_subparsers(dest="action", required=True, title=t(lang, 'plugins.actions'))
    actions.add_parser("list", help=t(lang, 'plugins.list'))
    for action, label in (("info", t(lang, 'plugins.info')), ("enable", t(lang, 'plugins.enable')), ("disable", t(lang, 'plugins.disable'))):
        command = actions.add_parser(action, help=t(lang, 'plugins.action_help', action=label))
        command.add_argument("name", metavar=t(lang, 'plugins.name'))


def _display(value: str) -> str:
    return "".join(character if character.isprintable() else repr(character)[1:-1]
                   for character in value)


def _list(found: list[Found], config: Config, out) -> None:
    lang = resolve_language(config.language)
    for item in found:
        if item.problem:
            status = t(lang, 'plugins.problem', problem=_display(item.problem))
        else:
            status = t(lang, 'plugins.enabled') if item.name in config.plugins_enabled else t(lang, 'plugins.disabled')
        version = _display(item.manifest.version) if item.manifest else "—"
        description = _display(item.manifest.description) if item.manifest else "—"
        print(_display(item.name), version, t(lang, f"plugins.{item.source}"), status, description,
              sep="\t", file=out)
    found_names = {item.name for item in found}
    for name in config.plugins_enabled:
        if name not in found_names:
            print(_display(name), t(lang, 'plugins.enabled_missing'), sep="\t", file=out)


def _declarations(manifest: Manifest, out, lang: Lang) -> None:
    for label, names in (
        (t(lang, 'plugins.tools'), manifest.tools),
        (t(lang, 'plugins.commands'), manifest.commands),
        (t(lang, 'plugins.channels'), manifest.channels),
        (t(lang, 'plugins.hooks'), manifest.hooks),
    ):
        print(f"{label}：{'、'.join(names) or t(lang, 'plugins.none')}", file=out)


def _info(item: Found, manifest: Manifest, home: Home, config: Config, out) -> None:
    lang = resolve_language(config.language)
    print(t(lang, 'plugins.identity', name=manifest.name, version=_display(manifest.version)), file=out)
    print(t(lang, 'plugins.description', description=_display(manifest.description), version=manifest.api_version), file=out)
    print(t(lang, 'plugins.location', source=t(lang, f"plugins.{item.source}"), path=_display(item.location)), file=out)
    if manifest.entry:
        print(f"entry：{_display(manifest.entry)}", file=out)
    _declarations(manifest, out, lang)
    print(t(lang, 'plugins.env'), file=out)
    if manifest.env:
        values = load_env_file(home)
        for name in manifest.env:
            print(name, t(lang, 'plugins.set') if values.get(name) else t(lang, 'plugins.unset'), file=out)
    else:
        print(t(lang, 'plugins.none'), file=out)
    print("plugins.config", t(lang, 'plugins.configured') if item.name in config.plugins_config else t(lang, 'plugins.unconfigured'), file=out)


def _change_enabled(home: Home, name: str, *, enable: bool) -> bool:
    with _config_transaction(home) as raw:
        current = _parse_config(home, raw).plugins_enabled
        if (name in current) == enable:
            return False
        names = [*current, name] if enable else [item for item in current if item != name]
        raw["plugins"] = _section(raw, "plugins") | {"enabled": names}
        return True


def run(args, home, config, out=sys.stdout) -> int:
    lang = resolve_language(config.language)
    if args.action == "disable":
        if not _change_enabled(home, args.name, enable=False):
            print(t(lang, 'plugins.not_enabled', name=_display(args.name)), file=out)
            return 0
        print(t(lang, 'plugins.deactivated', name=_display(args.name), restart=t(lang, "plugins.restart")), file=out)
        return 0

    found = discover(home)
    if args.action == "list":
        _list(found, config, out)
        return 0

    item = next((item for item in found if item.name == args.name), None)
    if item is None:
        print(t(lang, 'plugins.missing', name=_display(args.name)), file=out)
        return 1
    if item.problem or item.manifest is None:
        print(t(lang, 'plugins.invalid', name=_display(item.name), detail=_display(item.problem or t(lang, 'plugins.no_manifest'))), file=out)
        if args.action == "info":
            print(t(lang, 'plugins.location', source=t(lang, f"plugins.{item.source}"), path=_display(item.location)), file=out)
        return 1
    if args.action == "info":
        _info(item, item.manifest, home, config, out)
        return 0
    if not _change_enabled(home, item.name, enable=True):
        print(t(lang, 'plugins.already_enabled', name=item.name), file=out)
        return 0

    print(t(lang, 'plugins.activated', name=item.name), file=out)
    _declarations(item.manifest, out, lang)
    print(t(lang, "plugins.warning"), t(lang, "plugins.restart"), sep="\n", file=out)
    return 0
