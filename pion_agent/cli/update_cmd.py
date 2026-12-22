import importlib
import pkgutil
import sys
from pathlib import Path

import pion_agent
from pion_agent import REPO_URL, selfupdate, service
from pion_agent.cli import prompts
from pion_agent.config import load_config, profile_language
from pion_agent.errors import UserFacingError
from pion_agent.i18n import Lang, localize_error, t
from pion_agent.paths import Home
from pion_agent.profiles import list_profiles
from pion_agent.tools import build_registry


def register(commands, *, lang: Lang = "zh") -> None:
    parser = commands.add_parser("update", help=t(lang, "cli.update"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help=t(lang, 'update.check'))
    mode.add_argument("--rollback", action="store_true", help=t(lang, 'update.rollback'))
    parser.add_argument("--yes", action="store_true", help=t(lang, 'update.yes'))
    commands.add_parser("selfcheck")
    commands.metavar = "{" + ",".join(name for name in commands.choices if name != "selfcheck") + "}"


def _root() -> Path:
    root = selfupdate.install_root()
    if root is None:
        raise selfupdate.UpdateBlocked(selfupdate._UNSUPPORTED)
    return root


def _confirm(lang: Lang = "zh") -> bool:
    try:
        return prompts.confirm(t(lang, 'update.confirm'), False, read=input, lang=lang)
    except (EOFError, KeyboardInterrupt):
        return False


def _restart_notice(home: Home) -> None:
    lang = profile_language(home)
    print(t(lang, 'update.restart'))
    env = {"PION_AGENT_HOME": str(home.base_root)}
    try:
        profiles = list_profiles(env)
    except UserFacingError as error:
        print(t(lang, 'update.profile_error', error=localize_error(lang, error)), file=sys.stderr)
        return
    running = [profile.name for profile in profiles if profile.running_pid is not None]
    if running:
        print(t(lang, 'update.active_profiles', profiles=("、" if lang == "zh" else ", ").join(running)))
    for profile in profiles:
        if service.is_installed(profile.name, env=env):
            print(t(lang, 'update.service_restart', profile=profile.name))


def run(args, home: Home) -> int:
    lang = profile_language(home)
    root = _root()
    state_file = home.base_root / "update.json"
    with selfupdate._operation(home):
        if args.rollback:
            commit = selfupdate.rollback(root, state_file=state_file)
            print(t(lang, 'update.rolled_back', commit=commit[:7]))
            _restart_notice(home)
            return 0
        preview = (
            selfupdate.check(root, REPO_URL) if args.check
            else selfupdate._preview_update(root, REPO_URL)
        )

    if preview.current == preview.latest:
        print(t(lang, 'update.current'))
        return 0
    for commit in preview.commits:
        print(commit)
    if args.check:
        if not preview.commits:
            print(t(lang, 'update.diverged'))
        return 0
    if preview.commits and not args.yes and not _confirm(lang):
        print(t(lang, 'update.cancelled'))
        return 0

    with selfupdate._operation(home, preview):
        status, success = selfupdate.update(root, REPO_URL, state_file=state_file)
    if not success:
        state = selfupdate._read_state(state_file)
        print(t(lang, 'update.failed', error=localize_error(lang, state['failure']), commit=status.current[:7]), file=sys.stderr)
        return 1
    if status.current == status.latest:
        print(t(lang, 'update.current'))
    else:
        print(t(lang, 'update.updated', commit=status.latest[:7]))
        _restart_notice(home)
    return 0


def selfcheck(home: Home) -> int:
    lang = profile_language(home)
    try:
        for module in pkgutil.walk_packages(
            pion_agent.__path__, prefix=f"{pion_agent.__name__}.",
        ):
            importlib.import_module(module.name)
        build_registry()
    except Exception as error:  # noqa: BLE001
        raise UserFacingError(t(lang, 'update.selfcheck_failed', type=type(error).__name__)) from None
    load_config(home)
    return 0


def doctor_line(home: Home) -> str:
    lang = profile_language(home)
    try:
        with selfupdate._operation(home):
            status = selfupdate.check(_root(), REPO_URL)
    except UserFacingError as error:
        return t(lang, 'update.check_failed', error=localize_error(lang, error))
    if status.current == status.latest:
        return t(lang, 'update.current')
    count = len(status.commits)
    if not count:
        return t(lang, 'update.local_commits')
    return t(lang, 'update.available', count=count)
