import asyncio
import sys
from dataclasses import replace
from urllib.parse import urlsplit, urlunsplit

from pion_agent.agent import TurnContext
from pion_agent.config import _read_config, update_config
from pion_agent.console import BackendError
from pion_agent.console.transport import SocketBackend
from pion_agent.errors import UserFacingError
from pion_agent.identity import Role
from pion_agent.mcp.config import parse_mcp_servers
from pion_agent.mcp.manager import probe
from pion_agent.tools.registry import ToolContext
from pion_agent.tools.terminal import filtered_environment

WRITE_ACTIONS = frozenset({"add", "remove", "enable", "disable"})
_STATES = {"connected": "已连接", "connecting": "连接中", "failed": "失败", "disabled": "已停用"}


def register(commands) -> None:
    parser = commands.add_parser("mcp", help="管理 MCP 服务器")
    actions = parser.add_subparsers(dest="action", required=True, title="子命令")
    actions.add_parser("list", help="列出 MCP 服务器")
    add = actions.add_parser("add", help="添加 MCP 服务器")
    add.add_argument("name", metavar="名字")
    add.add_argument("--command", dest="executable", metavar="程序")
    add.add_argument("--arg", action="append", default=[], metavar="参数")
    add.add_argument("--env", action="append", default=[], metavar="名=值")
    add.add_argument("--url", metavar="地址")
    add.add_argument("--transport", choices=("http", "sse"))
    add.add_argument("--header", action="append", default=[], metavar="名=值")
    for action, help_text in (
        ("remove", "移除"), ("enable", "启用"), ("disable", "停用"), ("test", "检查连通性"),
    ):
        actions.add_parser(action, help=help_text).add_argument("name", metavar="名字")


def child_environment(home, config, secrets, services=None) -> dict[str, str]:
    turn = TurnContext("local:dm:local", "local", "local", Role.OWNER, "主人")
    return filtered_environment(ToolContext(
        turn, 0, home, config, secrets, asyncio.Event(), services or {},
    ))


def _pairs(items, option):
    parsed = {}
    for item in items:
        name, separator, value = item.partition("=")
        if not separator or not name or any(ch.isspace() for ch in name):
            raise UserFacingError(f"{option} 需要使用 名=值 的格式")
        parsed[name] = value
    return parsed


def _add(args):
    if (args.executable is None) == (args.url is None):
        raise UserFacingError("请指定 --command 或 --url，两者只能选一个")
    if args.executable is not None:
        if args.transport or args.header:
            raise UserFacingError("--transport 和 --header 只能与 --url 一起使用")
        entry = {"command": args.executable}
        if args.arg:
            entry["args"] = args.arg
        if args.env:
            entry["env"] = _pairs(args.env, "--env")
        return entry
    if args.arg or args.env:
        raise UserFacingError("--arg 和 --env 只能与 --command 一起使用")
    entry = {"url": args.url}
    if args.transport:
        entry["transport"] = args.transport
    if args.header:
        entry["headers"] = _pairs(args.header, "--header")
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
    if not config.mcp_servers:
        print("没有配置 MCP 服务器", file=out)
    for name, server in sorted(config.mcp_servers.items()):
        fields = [name, server.transport, "已启用" if server.enabled else "已停用",
                  server.command if server.url is None else _display_url(server.url)]
        fields.extend(f"{label}={','.join(sorted(values))}" for label, values in
                      (("env", server.env), ("headers", server.headers)) if values)
        print("\t".join(" ".join(field.splitlines()) for field in fields), file=out)
    if live is None:
        print("网关未运行，用 mcp test 检查连通性", file=out)
        return
    print("\n网关 MCP 状态", file=out)
    for item in live:
        state = _STATES[item["state"]]
        detail = " ".join(item["detail"].splitlines())
        suffix = f"（{detail}）" if item["state"] == "failed" and detail else ""
        print(f'{item["name"]}\t{state}{suffix}\t{item["tools"]} 个工具', file=out)


def _write(args, home, out):
    original = _read_config(home).get("mcp_servers")
    servers = dict(original or {})
    name = args.name
    if args.action == "add":
        if name in servers:
            raise UserFacingError("同名 MCP 服务器已存在")
        servers[name] = _add(args)
    else:
        if name not in servers:
            raise UserFacingError("找不到指定的 MCP 服务器")
        if args.action == "remove":
            del servers[name]
        else:
            servers[name] = {**servers[name], "enabled": args.action == "enable"}

    parsed = parse_mcp_servers(servers)
    update_config(home, "mcp_servers", servers, expected=original)
    if args.action == "add":
        entry = parsed[name]
        if any(len(value) >= 20 and "${" not in value
               for value in (*entry.env.values(), *entry.headers.values())):
            print("建议把密钥放进 .env，并在这里写 ${变量名}。", file=out)
    verbs = {"add": "添加", "remove": "移除", "enable": "启用", "disable": "停用"}
    print(f"已{verbs[args.action]} MCP 服务器 {name}。", file=out)
    return 0


def run(args, home, config, secrets, out=sys.stdout) -> int:
    try:
        if args.action in WRITE_ACTIONS:
            return _write(args, home, out)
        if args.action == "list":
            live = asyncio.run(_live_status(home)) if home.console_socket.is_socket() else None
            _print_list(config, live, out)
            return 0
        server = config.mcp_servers.get(args.name)
        if server is None:
            raise UserFacingError("找不到指定的 MCP 服务器")
        status = asyncio.run(probe(
            replace(server, enabled=True), secrets=secrets,
            child_env=lambda: child_environment(home, config, secrets), home=home,
            enabled_servers=(name for name, entry in config.mcp_servers.items() if entry.enabled),
        ))
        state = _STATES[status.state]
        detail = " ".join(status.detail.splitlines())
        print(f"{server.name}\t{state}" + (f"：{detail}" if detail != state else ""), file=out)
        for tool in status.tool_details:
            fields = (tool.original_name, tool.registered_name, tool.description)
            print(*("".join(ch if ch.isprintable() else " " for ch in field)
                    for field in fields), sep="\t", file=out)
        return 0 if status.state == "connected" else 1
    except UserFacingError as error:
        print(" ".join(str(error).splitlines()), file=out)
        return 1
