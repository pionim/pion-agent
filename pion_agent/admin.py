from collections.abc import Sequence
from io import StringIO

from pion_agent.cli.main import _ParserExit, _run_admin_command, build_parser
from pion_agent.cli.mcp_cmd import WRITE_ACTIONS
from pion_agent.config import profile_language
from pion_agent.errors import UserFacingError
from pion_agent.i18n import localize_error, t
from pion_agent.paths import Home

ADMIN_COMMANDS = ("pairing", "owner", "model", "toolsets", "cron", "plugins", "mcp")


def run_admin(home: Home, argv: Sequence[str]) -> tuple[int, str]:
    lang = profile_language(home)
    if not argv or argv[0] not in ADMIN_COMMANDS:
        return 2, t(lang, "tui.invalid_admin")

    out = StringIO()
    try:
        args = build_parser(out=out, lang=lang).parse_args(argv)
        code = _run_admin_command(args, home, out)
    except _ParserExit as error:
        code = error.status
    except UserFacingError as error:
        print(" ".join(localize_error(lang, error).splitlines()), file=out)
        code = 1
    return code, out.getvalue()


def changes_config(argv) -> bool:
    actions = {
        "model": {"set", "fallback", "add-provider"},
        "toolsets": {"enable", "disable"},
        "mcp": WRITE_ACTIONS,
    }
    if not argv or argv[0] not in actions:
        return False
    try:
        args = build_parser(out=StringIO()).parse_args(argv)
    except _ParserExit:
        return False
    return args.action in actions[args.command]
