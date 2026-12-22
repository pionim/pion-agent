import asyncio
import signal
import sys
from typing import TYPE_CHECKING

from pion_agent.channels.base import ChannelFatal
from pion_agent.channels.pion.client import BotAPIError
from pion_agent.channels.registry import build_channels
from pion_agent.config import unknown_config_warnings
from pion_agent.console.channel import ConsoleChannel
from pion_agent.console.service import ConsoleService
from pion_agent.console.transport import ConsoleServer
from pion_agent.errors import UserFacingError
from pion_agent.i18n import Lang, t
from pion_agent.kanban.notifier import Notifier
from pion_agent.lock import GatewayLock

if TYPE_CHECKING:
    from pion_agent.cli.main import Runtime


class RuntimeConsoleService(ConsoleService):
    async def _admin(self, argv: list[str]) -> dict:
        if len(argv) >= 2 and argv[0] == "mcp" and argv[1] in {"list", "test"}:
            from pion_agent.admin import run_admin

            # 查询控制台或探测服务器时，网关的事件循环继续处理请求。
            code, output = await asyncio.to_thread(run_admin, self._runtime.home, argv)
            return {"code": code, "output": self._channel.redact(output)}
        return await super()._admin(argv)


def owner_hint(channel: str, *, lang: Lang = "zh") -> str:
    label = {
        "pion": "Pion IM", "telegram": "Telegram", "feishu": "飞书/Lark" if lang == "zh" else "Feishu/Lark",
    }.get(channel, channel)
    return t(lang, "setup.owner_hint", channel=label, channel_id=channel)


def register(commands) -> None:
    commands.add_parser("run", help="启动网关")


async def _wait_for_stop(channels, stop: asyncio.Event) -> None:
    tasks = [asyncio.create_task(stop.wait())]
    for channel in channels:
        wait_closed = getattr(channel, "wait_closed", None)
        if wait_closed is not None:
            tasks.append(asyncio.create_task(wait_closed()))
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run_gateway(runtime: "Runtime", *, stop: asyncio.Event) -> int:
    if runtime.model is None or runtime.agent is None:
        raise UserFacingError("还没有配置对话模型，请运行 pion-agent setup")

    lock = GatewayLock(runtime.home.lock_file)
    try:
        lock.acquire()
        channels = build_channels(runtime.home, runtime.config, runtime.secrets)
        if not channels:
            raise UserFacingError(
                "没有启用任何渠道。请运行 pion-agent setup 连接渠道，或用 pion-agent chat 在本机对话。"
            )
        console = ConsoleChannel(runtime.console_secrets)
        gateway = runtime.build_gateway([*channels, console])
        service = RuntimeConsoleService(runtime, gateway, console, mode="gateway")
        server = ConsoleServer(service, runtime.home.console_socket)
        scheduler = None
        dispatcher = None
        dispatcher_started = False
        notifier = Notifier(runtime.home, lambda: runtime.config, gateway, runtime.identity,
                            is_dispatcher=lambda: dispatcher_started)
        try:
            await runtime.start_services()
            await gateway.start(tolerate_channel_failures=True)
            channels = [channel for channel in channels if gateway.channel(channel.name) is channel]
            if gateway.channel_start_failures:
                failures = "；".join(
                    f"渠道 {'Pion IM' if name == 'pion' else name} 启动失败"
                    f"（{' '.join(console.redact(reason).splitlines())}）"
                    for name, reason in gateway.channel_start_failures.items()
                )
                print(f"{failures}。", flush=True)
            if not channels:
                print("错误：没有渠道启动成功，请运行 pion-agent doctor 排查。", flush=True)
                return 1
            await server.start()
            scheduler = runtime.build_scheduler(gateway)
            if scheduler is not None:
                await scheduler.start()
            if runtime.config.kanban_dispatch:
                dispatcher = runtime.build_kanban_dispatcher()
                dispatcher_started = await dispatcher.start()
                if not dispatcher_started:
                    print("另一个网关正在调度看板，本网关不调度", flush=True)
            await notifier.start()
            names = "、".join("Pion IM" if channel.name == "pion" else channel.name for channel in channels)
            print(f"网关已启动：{names}。按 Ctrl+C 停止。", flush=True)
            if runtime.config.mcp_servers:
                print(f"MCP：{len(runtime.config.mcp_servers)} 个服务器", flush=True)
            if not runtime.identity.owners():
                for channel in channels:
                    if channel.name != "api":
                        print(owner_hint(channel.name), flush=True)
            await _wait_for_stop(channels, stop)
        finally:
            try:
                try:
                    await notifier.stop()
                finally:
                    if dispatcher is not None:
                        await dispatcher.stop()
            finally:
                try:
                    if scheduler is not None:
                        await scheduler.stop()
                finally:
                    try:
                        await server.stop()
                    finally:
                        await gateway.stop()
    except ChannelFatal as error:
        print(str(error), flush=True)
        return 1
    except BotAPIError as error:
        raise UserFacingError(f"Pion IM渠道启动失败（{error.code}）") from None
    except OSError:
        raise UserFacingError("网关无法启动或写入状态，请检查监听地址和主目录权限") from None
    finally:
        try:
            await runtime.aclose()
        finally:
            lock.release()
    return 0


async def run(runtime: "Runtime") -> int:
    for warning in unknown_config_warnings(runtime.config):
        print(warning, file=sys.stderr)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    previous = {}
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            handler = signal.getsignal(sig)
            loop.add_signal_handler(sig, stop.set)
            previous[sig] = handler
        return await run_gateway(runtime, stop=stop)
    finally:
        for sig, handler in previous.items():
            loop.remove_signal_handler(sig)
            signal.signal(sig, handler)
