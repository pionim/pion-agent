import asyncio
import sys
from dataclasses import replace
from urllib.parse import urlsplit, urlunsplit

from pion_agent.agent import TurnContext
from pion_agent.config import _config_transaction
from pion_agent.console import BackendError
from pion_agent.console.transport import SocketBackend
from pion_agent.errors import UserFacingError
from pion_agent.i18n import Lang, localize_error, resolve_language, t
from pion_agent.identity import Role
from pion_agent.mcp.config import parse_mcp_servers
from pion_agent.mcp.manager import probe
from pion_agent.tools.registry import ToolContext
from pion_agent.tools.terminal import filtered_environment

WRITE_ACTIONS = frozenset({"add", "remove", "enable", "disable"})


def register(commands, *, lang: Lang = "zh") -> None:
    parser = commands.add_parser("mcp", help=t(lang, "cli.mcp"))
    actions = parser.add_subparsers(dest="action", required=True, title=t(lang, 'mcp.subcommands'))
    actions.add_parser("list", help=t(lang, 'mcp.list'))
    add = actions.add_parser("add", help=t(lang, 'mcp.add'))
    add.add_argument("name", metavar=t(lang, 'mcp.name'))
    add.add_argument("--command", dest="executable", metavar=t(lang, 'mcp.executable'))
    add.add_argument("--arg", action="append", default=[], metavar=t(lang, 'mcp.arg'))
    add.add_argument("--env", action="append", default=[], metavar=t(lang, 'mcp.pair'))
    add.add_argument("--url", metavar=t(lang, 'mcp.url'))
    add.add_argument("--transport", choices=("http", "sse"))
    add.add_argument("--header", action="append", default=[], metavar=t(lang, 'mcp.pair'))
    for action, help_text in (
        ("remove", t(lang, 'mcp.remove')), ("enable", t(lang, 'mcp.enable')), ("disable", t(lang, 'mcp.disable')), ("test", t(lang, 'mcp.test')),
    ):
        actions.add_parser(action, help=help_text).add_argument("name", metavar=t(lang, 'mcp.name'))


def child_environment(home, config, secrets, services=None) -> dict[str, str]:
    turn = TurnContext("local:dm:local", "local", "local", Role.OWNER, "主人")
    return filtered_environment(ToolContext(
        turn, 0, home, config, secrets, asyncio.Event(), services or {},
    ))


def _pairs(items, option, lang: Lang):
    parsed = {}
    for item in items:
        name, separator, value = item.partition("=")
        if not separator or not name or any(ch.isspace() for ch in name):
            raise UserFacingError(t(lang, 'mcp.bad_pair', option=option))
        parsed[name] = value
    return parsed


def _add(args, lang: Lang):
    if (args.executable is None) == (args.url is None):
        raise UserFacingError(t(lang, 'mcp.connection_required'))
    if args.executable is not None:
        if args.transport or args.header:
            raise UserFacingError(t(lang, 'mcp.url_options'))
        entry = {"command": args.executable}
        if args.arg:
            entry["args"] = args.arg
        if args.env:
            entry["env"] = _pairs(args.env, "--env", lang)
        return entry
    if args.arg or args.env:
        raise UserFacingError(t(lang, 'mcp.command_options'))
    entry = {"url": args.url}
    if args.transport:
        entry["transport"] = args.transport
    if args.header:
        entry["headers"] = _pairs(args.header, "--header", lang)
    return entry


async def _live_status(home):
    if not home.console_socket.is_socket():
        return None

    async def ignore_event(event):
        pass

    backend = SocketBackend(home.console_socket)
    try:
        async with asyncio.timeout(0.5):
            await backend._open(ignore_event)
        async with asyncio.timeout(5):
            status = await backend.request("status")
        return status.get("mcp", [])
    except (BackendError, TimeoutError):
        return None
    finally:
        await backend.close()


def _display_url(url):
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, "", ""))


def _print_list(config, live, out) -> None:
    lang = resolve_language(config.language)
    if not config.mcp_servers:
        print(t(lang, 'mcp.empty'), file=out)
    for name, server in sorted(config.mcp_servers.items()):
        fields = [name, server.transport, t(lang, 'mcp.enabled') if server.enabled else t(lang, 'mcp.disabled'),
                  server.command if server.url is None else _display_url(server.url)]
        fields.extend(f"{label}={','.join(sorted(values))}" for label, values in
                      (("env", server.env), ("headers", server.headers)) if values)
        print("\t".join(" ".join(field.splitlines()) for field in fields), file=out)
    if live is None:
        print(t(lang, 'mcp.gateway_unavailable'), file=out)
        return
    print(t(lang, 'mcp.gateway_status'), file=out)
    for item in live:
        state = t(lang, f'mcp.{item["state"]}')
        detail = " ".join(localize_error(lang, item["detail"]).splitlines())
        suffix = f"（{detail}）" if item["state"] == "failed" and detail else ""
        print(t(lang, 'mcp.server_row', name=item["name"], state=state, detail=suffix, count=item["tools"]), file=out)


def _write(args, home, out, lang: Lang):
    with _config_transaction(home) as raw:
        servers = dict(raw.get("mcp_servers") or {})
        name = args.name
        if args.action == "add":
            if name in servers:
                raise UserFacingError(t(lang, 'mcp.duplicate'))
            servers[name] = _add(args, lang)
        else:
            if name not in servers:
                raise UserFacingError(t(lang, 'mcp.missing'))
            if args.action == "remove":
                del servers[name]
            else:
                servers[name] = {**servers[name], "enabled": args.action == "enable"}

        parsed = parse_mcp_servers(servers)
        raw["mcp_servers"] = servers
    if args.action == "add":
        entry = parsed[name]
        if any(len(value) >= 20 and "${" not in value
               for value in (*entry.env.values(), *entry.headers.values())):
            print(t(lang, "mcp.secret_hint"), file=out)
    print(t(lang, f"mcp.changed_{args.action}", name=name), file=out)
    return 0


def run(args, home, config, secrets, out=sys.stdout) -> int:
    lang = resolve_language(config.language)
    try:
        if args.action in WRITE_ACTIONS:
            return _write(args, home, out, lang)
        if args.action == "list":
            live = asyncio.run(_live_status(home)) if home.console_socket.is_socket() else None
            _print_list(config, live, out)
            return 0
        server = config.mcp_servers.get(args.name)
        if server is None:
            raise UserFacingError(t(lang, 'mcp.missing'))
        status = asyncio.run(probe(
            replace(server, enabled=True), secrets=secrets,
            child_env=lambda: child_environment(home, config, secrets), home=home,
            enabled_servers=(name for name, entry in config.mcp_servers.items() if entry.enabled),
        ))
        state = t(lang, f"mcp.{status.state}")
        detail = " ".join(localize_error(lang, status.detail).splitlines())
        print(f"{server.name}\t{state}" + (f"：{detail}" if detail != state else ""), file=out)
        for tool in status.tool_details:
            fields = (tool.original_name, tool.registered_name, tool.description)
            print(*("".join(ch if ch.isprintable() else " " for ch in field)
                    for field in fields), sep="\t", file=out)
        return 0 if status.state == "connected" else 1
    except UserFacingError as error:
        print(" ".join(localize_error(lang, error).splitlines()), file=out)
        return 1
