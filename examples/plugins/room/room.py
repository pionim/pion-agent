import asyncio
import hmac
import time
from collections import defaultdict
from itertools import count

from aiohttp import web

from pion_agent.plugins.api import Channel, InboundMessage, Sender, StreamHandle


class RoomStream:
    def __init__(self, channel, chat_id):
        self.channel = channel
        self.chat_id = chat_id
        self.parts = []

    async def append(self, delta: str) -> None:
        self.parts.append(delta)

    async def finish(self, *, note: str | None = None) -> None:
        text = "".join(self.parts)
        if note:
            text += note
        if text:
            await self.channel.send_text(self.chat_id, text)


class RoomChannel(Channel):
    name = "room"
    host = "127.0.0.1"
    poll_timeout = 25.0

    def __init__(self, port: int, token: str):
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("room.port 必须是 1 到 65535 的整数")
        self.port = port
        self._authorization = f"Bearer {token}".encode()
        # 网关跨重启保留去重记录，用微秒时间作为入站序号起点。
        self._inbound = count(time.time_ns() // 1000)
        self._outbound = count(1)
        self._messages = defaultdict(list)
        self._messages_changed = asyncio.Condition()
        self._runner = None
        self._stopping = False

    @web.middleware
    async def _authenticate(self, request, handler):
        headers = [value for name, value in request.raw_headers if name.lower() == b"authorization"]
        if len(headers) != 1 or not hmac.compare_digest(headers[0], self._authorization):
            raise web.HTTPUnauthorized()
        return await handler(request)

    async def start(self, handler) -> None:
        self._handler = handler
        self._stopping = False
        app = web.Application(middlewares=[self._authenticate])
        app.router.add_post("/messages", self._post)
        app.router.add_get("/messages", self._get)
        self._runner = web.AppRunner(app, handler_cancellation=True)
        await self._runner.setup()
        await web.TCPSite(self._runner, self.host, self.port).start()

    async def stop(self) -> None:
        async with self._messages_changed:
            self._stopping = True
            self._messages_changed.notify_all()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _post(self, request):
        try:
            body = await request.json()
            user, name, text = (body[key] for key in ("user", "name", "text"))
        except (KeyError, TypeError, ValueError):
            raise web.HTTPBadRequest(text="需要包含 user、name、text 的 JSON 对象") from None
        if not all(isinstance(value, str) and value.strip() for value in (user, name, text)):
            raise web.HTTPBadRequest(text="user、name、text 必须是非空字符串")
        number = next(self._inbound)
        # 渠道只负责收发，配对、身份和命令由网关处理。
        await self._handler.on_message(
            InboundMessage(self.name, str(number), user, "dm", Sender(user, name), text),
        )
        return web.json_response({"id": number}, status=202)

    async def _get(self, request):
        user = request.query.get("user", "")
        try:
            after = int(request.query.get("after", "0"))
        except ValueError:
            raise web.HTTPBadRequest(text="after 必须是非负整数") from None
        if not user.strip() or after < 0:
            raise web.HTTPBadRequest(text="需要非空 user 和非负 after")

        def ready():
            messages = self._messages.get(user)
            return self._stopping or (messages and messages[-1]["id"] > after)

        async with self._messages_changed:
            try:
                async with asyncio.timeout(self.poll_timeout):
                    await self._messages_changed.wait_for(ready)
            except TimeoutError:
                pass
            messages = [item for item in self._messages.get(user, ()) if item["id"] > after]
        return web.json_response({"messages": messages})

    async def send_text(self, chat_id: str, text: str) -> None:
        async with self._messages_changed:
            self._messages[chat_id].append({"id": next(self._outbound), "text": text})
            self._messages_changed.notify_all()

    async def start_stream(self, chat_id: str) -> StreamHandle:
        return RoomStream(self, chat_id)

    async def check(self) -> str:
        return f"本机房间监听地址为 {self.host}:{self.port}"
