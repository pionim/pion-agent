import os
import sys
from typing import TYPE_CHECKING

from pion_agent.channels.local import LocalChannel
from pion_agent.errors import UserFacingError

if TYPE_CHECKING:
    from pion_agent.cli.main import Runtime


def register(commands) -> None:
    parser = commands.add_parser("chat", help="在本机终端对话")
    parser.add_argument("--plain", action="store_true", help="使用逐行模式")


def use_tui(args) -> bool:
    return (
        not args.plain and sys.stdin.isatty() and sys.stdout.isatty()
        and os.environ.get("TERM") != "dumb"
    )


def run_fullscreen(runtime_factory, home) -> int:
    from pion_agent.tui.app import run_tui

    return run_tui(runtime_factory, home)


async def run(args, runtime: "Runtime") -> int:
    if runtime.model is None or runtime.agent is None:
        raise UserFacingError("还没有配置对话模型，请运行 pion-agent setup")
    channel = LocalChannel(
        sys.stdin, sys.stdout, cwd=os.getcwd(),
        secrets=runtime.console_secrets,
    )
    gateway = runtime.build_gateway([channel])
    try:
        await runtime.start_services()
        await gateway.start()
        await channel.run(wait_idle=gateway.wait_idle)
    finally:
        try:
            await gateway.stop()
        finally:
            await runtime.aclose()
    return 0
