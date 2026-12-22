import sys

from pion_agent import service
from pion_agent.config import load_config
from pion_agent.errors import UserFacingError
from pion_agent.i18n import Lang, localize_error, resolve_language, t
from pion_agent.profiles import (
    _BUILT_IN_CHANNELS,
    _existing_home,
    clone_profile,
    create_profile,
    delete_profile,
    list_profiles,
)
from pion_agent.skills import SkillLibrary


def register(commands, *, lang: Lang = "zh") -> None:
    parser = commands.add_parser("profile", help=t(lang, "cli.profile"))
    subcommands = parser.add_subparsers(dest="profile_command", title=t(lang, 'profile.subcommands'), required=True)
    subcommands.add_parser("list", help=t(lang, 'profile.list'))
    create = subcommands.add_parser("create", help=t(lang, 'profile.create'))
    create.add_argument("name", metavar=t(lang, 'profile.name'))
    clone = subcommands.add_parser("clone", help=t(lang, 'profile.clone'))
    clone.add_argument("source", metavar=t(lang, 'profile.source'))
    clone.add_argument("target", metavar=t(lang, 'profile.target'))
    clone.add_argument("--with-memory", action="store_true", help=t(lang, 'profile.copy_memory'))
    delete = subcommands.add_parser("delete", help=t(lang, 'profile.delete'))
    delete.add_argument("name", metavar=t(lang, 'profile.name'))
    delete.add_argument("--yes", action="store_true", help=t(lang, 'profile.confirm'))
    show = subcommands.add_parser("show", help=t(lang, 'profile.show'))
    show.add_argument("name", metavar=t(lang, 'profile.name'))


def _confirm_delete(name: str, lang: Lang) -> None:
    if not sys.stdin.isatty():
        raise UserFacingError(t(lang, 'profile.require_yes'))
    print(t(lang, 'profile.delete_warning', name=name))
    try:
        reply = input(t(lang, 'profile.delete_prompt'))
    except (EOFError, KeyboardInterrupt):
        raise UserFacingError(t(lang, 'profile.cancelled')) from None
    if reply != name:
        raise UserFacingError(t(lang, 'profile.mismatch'))


def _show(name: str) -> None:
    home = _existing_home(name)
    config = load_config(home)
    lang = resolve_language(config.language)
    chat = f"{config.chat.provider}/{config.chat.model}" if config.chat else t(lang, 'profile.unconfigured')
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
        raise UserFacingError(t(lang, 'profile.state_size_error')) from None
    print(t(lang, 'profile.path', path=home.root))
    print(t(lang, 'profile.chat', model=chat))
    print(t(lang, 'profile.channels', channels=("、" if lang == "zh" else ", ").join(channels) or t(lang, 'profile.none')))
    print(t(lang, 'profile.skills', count=len(skills)))
    print(t(lang, 'profile.state_size', size=size))


def run(args, *, lang: Lang) -> int:
    if args.profile_command == "list":
        for profile in list_profiles():
            configured = t(lang, 'profile.configured') if profile.configured else t(lang, 'profile.unconfigured')
            pid = profile.running_pid
            status = t(lang, 'profile.running', pid=pid or t(lang, 'profile.unknown')) if pid is not None else t(lang, 'profile.stopped')
            print(f"{profile.name}  {profile.home.root}  {configured}  {status}")
    elif args.profile_command == "create":
        home = create_profile(args.name)
        print(t(lang, 'profile.created', profile=home.profile, path=home.root))
        print(t(lang, 'profile.setup', profile=home.profile))
    elif args.profile_command == "clone":
        home, hints = clone_profile(args.source, args.target, with_memory=args.with_memory)
        print(t(lang, 'profile.cloned', profile=home.profile, path=home.root))
        for hint in hints:
            print(localize_error(lang, hint))
    elif args.profile_command == "delete":
        if not args.yes:
            _confirm_delete(args.name, lang)
        delete_profile(args.name, service_installed=service.is_installed)
        print(t(lang, 'profile.removed', profile=args.name))
    else:
        _show(args.name)
    return 0
