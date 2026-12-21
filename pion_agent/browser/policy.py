"""每个浏览器上下文独立缓存地址检查结果。"""

import asyncio
import ipaddress
import re
from collections import defaultdict

import httpx

from pion_agent.tools.web import UnsafeURL, checked_address


class RequestPolicy:
    def __init__(self, allow_private: bool, resolver=None):
        self.allow_private = allow_private
        self._resolver = resolver
        self._addresses = {}
        self._locks = defaultdict(asyncio.Lock)

    async def allows(self, url: str) -> bool:
        scheme = url.partition(":")[0].lower()
        if scheme in {"data", "blob", "about"}:
            return True
        return await self.address(url) is not None

    async def address(self, url: str):
        try:
            target = httpx.URL(url)
        except (httpx.InvalidURL, ValueError):
            return None
        if target.scheme not in {"http", "https", "ws", "wss"} or not target.host or target.userinfo:
            return None
        if target.scheme in {"ws", "wss"}:
            target = target.copy_with(scheme={"ws": "http", "wss": "https"}[target.scheme])

        host = target.raw_host
        async with self._locks[host]:
            if host not in self._addresses:
                try:
                    async with asyncio.timeout(10):
                        address = await checked_address(target, self.allow_private, self._resolver)
                except (UnsafeURL, ValueError, OSError):
                    address = None
                self._addresses[host] = address
            return self._addresses[host]


class RestrictedProxy:
    """在 Chromium 路由之外检查重定向，并连接到已检查的 IP。"""

    def __init__(self, policy: RequestPolicy):
        self._policy = policy
        self._tasks: dict[asyncio.Task, asyncio.StreamWriter] = {}
        self._server: asyncio.Server | None = None

    async def start(self) -> dict[str, str]:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        return {"server": f"socks5://127.0.0.1:{port}", "bypass": "<-loopback>"}

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
        tasks = tuple(self._tasks.items())
        for task, writer in tasks:
            writer.close()
            task.cancel()
        await asyncio.gather(*(task for task, _ in tasks), return_exceptions=True)
        if self._server is not None:
            await self._server.wait_closed()

    def _accept(self, reader, writer) -> None:
        task = asyncio.create_task(self._connect(reader, writer))
        self._tasks[task] = writer
        task.add_done_callback(self._tasks.pop)

    async def _connect(self, reader, writer) -> None:
        remote_writer = None
        try:
            async with asyncio.timeout(10):
                host, port = await self._destination(reader, writer)
                address = await self._policy.address(f"http://{host}:{port}")
                if address is None:
                    await self._reply(writer, 2)
                    return
                try:
                    remote_reader, remote_writer = await asyncio.open_connection(str(address), port)
                except OSError:
                    await self._reply(writer, 4)
                    return
                await self._reply(writer, 0)

            relays = [
                asyncio.create_task(self._relay(reader, remote_writer, half_close=True)),
                asyncio.create_task(self._relay(remote_reader, writer)),
            ]
            try:
                await asyncio.wait(relays, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for relay in relays:
                    relay.cancel()
                await asyncio.gather(*relays, return_exceptions=True)
        except (OSError, EOFError, ValueError):
            pass
        finally:
            writer.close()
            if remote_writer is not None:
                remote_writer.close()

    @staticmethod
    async def _destination(reader, writer) -> tuple[str, int]:
        version, count = await reader.readexactly(2)
        methods = await reader.readexactly(count)
        if version != 5 or 0 not in methods:
            raise ValueError("无效的代理协商")
        writer.write(b"\x05\x00")
        await writer.drain()
        version, command, reserved, kind = await reader.readexactly(4)
        if (version, command, reserved) != (5, 1, 0):
            raise ValueError("无效的代理连接请求")
        if kind == 1:
            host = str(ipaddress.IPv4Address(await reader.readexactly(4)))
        elif kind == 4:
            host = f"[{ipaddress.IPv6Address(await reader.readexactly(16))}]"
        elif kind == 3:
            size = (await reader.readexactly(1))[0]
            host = (await reader.readexactly(size)).decode("ascii")
            if not re.fullmatch(r"[a-zA-Z0-9._-]+", host):
                raise ValueError("无效的代理主机名")
        else:
            raise ValueError("无效的代理地址类型")
        port = int.from_bytes(await reader.readexactly(2))
        return host, port

    @staticmethod
    async def _reply(writer, code: int) -> None:
        writer.write(bytes((5, code, 0, 1, 0, 0, 0, 0, 0, 0)))
        await writer.drain()

    @staticmethod
    async def _relay(reader, writer, *, half_close: bool = False) -> None:
        while data := await reader.read(64 * 1024):
            writer.write(data)
            await writer.drain()
        if half_close and writer.can_write_eof():
            writer.write_eof()
            await writer.drain()
            # 另一端仍可在收到 EOF 后发送余下的响应。
            await asyncio.Future()
