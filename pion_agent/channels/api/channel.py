import asyncio
import logging
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from ipaddress import ip_address
from pathlib import Path
from uuid import uuid4

from aiohttp import web

from pion_agent.apikeys import ApiKey, ApiKeyStore
from pion_agent.channels.api.server import create_app
from pion_agent.channels.base import (
    Attachment,
    Channel,
    ChannelFatal,
    InboundMessage,
    MessageHandler,
    Sender,
    StreamHandle,
    slash_command_name,
)
from pion_agent.config import ApiChannelConfig
from pion_agent.errors import UserFacingError
from pion_agent.i18n import t
from pion_agent.identity import Role
from pion_agent.llm import usage_reporter

_logger = logging.getLogger(__name__)


@dataclass(eq=False)
class _Turn:
    message: InboundMessage
    key: ApiKey
    images: dict[str, bytes]
    streaming: bool
    tool_progress: bool
    deltas: asyncio.Queue[str | None] = field(default_factory=asyncio.Queue)
    done: asyncio.Event = field(default_factory=asyncio.Event)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    text: list[str] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=lambda: {
        "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
    })
    note: str | None = None
    claimed: bool = False
    disconnected: bool = False
    has_text: bool = False

    async def append(self, delta: str) -> None:
        if self.done.is_set() or self.disconnected or not delta:
            return
        self.has_text = True
        if self.streaming:
            self.deltas.put_nowait(delta)
        else:
            self.text.append(delta)

    def record_usage(self, usage: dict) -> None:
        if self.done.is_set() or self.disconnected:
            return
        for key in self.usage:
            count = usage.get(key)
            if type(count) is int and count >= 0:
                self.usage[key] += count

    async def on_tool_start(self, call_id: str, name: str, arguments: str) -> None:
        if self.tool_progress and not self.done.is_set() and not self.disconnected:
            self.deltas.put_nowait(f"`▸ {name}`\n")

    async def finish(self, *, note: str | None = None) -> None:
        if self.done.is_set():
            return
        self.note = note
        if self.streaming and not self.disconnected:
            if note:
                self.deltas.put_nowait(("\n\n" if self.has_text else "") + note)
            self.deltas.put_nowait(None)
        self.done.set()
        self.changed.set()


class _DiscardStream:
    async def append(self, delta: str) -> None:
        pass

    async def finish(self, *, note: str | None = None) -> None:
        pass


@dataclass
class _Session:
    queue: deque[_Turn] = field(default_factory=deque)
    worker: asyncio.Task[None] | None = None


def _role(key: ApiKey) -> Role:
    return Role.OWNER if key.owner else Role.RESTRICTED


def _is_loopback(host: str) -> bool:
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


class ApiChannel(Channel):
    name = "api"
    supports_buttons = False
    can_prompt = False

    def __init__(self, config: ApiChannelConfig, keys: ApiKeyStore, *, max_image_bytes: int):
        self._config = config
        self._keys = keys
        self._max_image_bytes = max_image_bytes
        self.port = config.port
        self._runner: web.AppRunner | None = None
        self._handler: MessageHandler | None = None
        self._sessions: dict[str, _Session] = {}
        self._images: dict[str, bytes] = {}
        self._pending = 0
        self._dispatch_key: ContextVar[ApiKey | None] = ContextVar("api_dispatch_key", default=None)

    def role_of(self, user_id: str) -> Role:
        dispatch_key = self._dispatch_key.get()
        if dispatch_key is not None and user_id == f"key:{dispatch_key.id}":
            return _role(dispatch_key)
        try:
            for key in self._keys.list():
                if user_id == f"key:{key.id}":
                    return _role(key)
        except UserFacingError:
            pass
        return Role.UNKNOWN

    async def start(self, handler: MessageHandler) -> None:
        if self._runner is not None:
            return
        host = self._config.host
        runner = web.AppRunner(
            create_app(self, self._config, self._keys, self._max_image_bytes),
            access_log=None, handler_cancellation=True, shutdown_timeout=1,
        )
        await runner.setup()
        self._handler = handler
        try:
            await web.TCPSite(runner, host, self._config.port).start()
        except BaseException as error:
            self._handler = None
            await runner.cleanup()
            if isinstance(error, OSError):
                raise ChannelFatal("无法启动 OpenAI 兼容入口，请检查监听地址和端口。") from None
            raise
        self._runner = runner
        self.port = runner.addresses[0][1]
        if not _is_loopback(host):
            _logger.warning("OpenAI 兼容入口监听非回环地址 %s。", host)

    async def stop(self) -> None:
        if self._runner is None:
            return
        try:
            await self._runner.cleanup()
        finally:
            workers = [session.worker for session in self._sessions.values() if session.worker]
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            self._runner = None
            self._handler = None

    async def check(self) -> str:
        return t(self.language, "api.listening", host=self._config.host, port=self.port)

    def submit(
        self, key: ApiKey, session_id: str, text: str, pictures: list[tuple[str, bytes]],
        *, streaming: bool,
    ) -> _Turn | None:
        chat_id = f"{key.id}:{session_id}"
        session = self._sessions.get(chat_id)
        if self._pending >= 64 or (session is not None and len(session.queue) >= 8):
            return None
        attachments = []
        images = {}
        for mime, data in pictures:
            file_id = uuid4().hex
            attachments.append(Attachment(
                "image", file_id, f"图片.{mime.split('/')[1]}", mime, len(data),
            ))
            images[file_id] = data
        message = InboundMessage(
            self.name, uuid4().hex, chat_id, "dm", Sender(f"key:{key.id}", key.name), text,
            kind="image" if attachments else "text", attachments=tuple(attachments),
        )
        turn = _Turn(message, key, images, streaming, streaming and self._config.tool_progress)
        if session is None:
            session = self._sessions[chat_id] = _Session()
        session.queue.append(turn)
        self._pending += 1
        if session.worker is None:
            session.worker = asyncio.create_task(self._work(chat_id, session))
        return turn

    def disconnect(self, turn: _Turn) -> None:
        if turn.done.is_set() or turn.disconnected:
            return
        turn.disconnected = True
        session = self._sessions[turn.message.chat_id]
        if session.queue[0] is turn:
            turn.changed.set()
        else:
            session.queue.remove(turn)
            self._pending -= 1

    async def _work(self, chat_id: str, session: _Session) -> None:
        try:
            while session.queue:
                turn = session.queue[0]
                self._images.update(turn.images)
                try:
                    if not turn.disconnected:
                        await self._run(turn)
                except Exception as error:  # noqa: BLE001 — 单次请求失败不能中止整个队列。
                    _logger.error("处理 OpenAI 兼容入口请求时出错（%s）。", type(error).__name__)
                finally:
                    await turn.finish(note=t(self.language, "chat.turn_failed"))
                    for file_id in turn.images:
                        self._images.pop(file_id)
                    session.queue.popleft()
                    self._pending -= 1
        finally:
            # 停止监听时释放尚未开始的请求。
            for turn in session.queue:
                await turn.finish(note=t(self.language, "chat.turn_failed"))
            self._pending -= len(session.queue)
            del self._sessions[chat_id]

    async def _run(self, turn: _Turn) -> None:
        handler = self._handler
        assert handler is not None
        token = self._dispatch_key.set(turn.key)
        usage_token = usage_reporter.set(turn.record_usage)
        try:
            await handler.on_message(turn.message)
            await turn.changed.wait()
            if turn.disconnected and not turn.done.is_set():
                await handler.on_message(replace(
                    turn.message, event_id=uuid4().hex, text="/stop", kind="text", attachments=(),
                ))
                # 网关中断压缩时不发回复。压缩之后的模型轮次仍由网关串行执行。
                if not turn.message.attachments and slash_command_name(turn.message.text) == "compress":
                    return
                await turn.done.wait()
        finally:
            usage_reporter.reset(usage_token)
            self._dispatch_key.reset(token)

    def _head(self, chat_id: str) -> _Turn | None:
        session = self._sessions.get(chat_id)
        return session.queue[0] if session and session.queue else None

    async def send_text(self, chat_id: str, text: str) -> None:
        turn = self._head(chat_id)
        if turn is None or turn.claimed or turn.done.is_set():
            _logger.debug("OpenAI 兼容入口丢弃没有待回复请求的文字。")
            return
        turn.claimed = True
        await turn.append(text)
        await turn.finish()

    async def start_stream(self, chat_id: str) -> StreamHandle:
        turn = self._head(chat_id)
        if turn is None or turn.claimed or turn.done.is_set():
            return _DiscardStream()
        turn.claimed = True
        return turn

    async def download(self, attachment: Attachment, dest: Path, *, max_bytes: int) -> None:
        data = self._images.get(attachment.file_id)
        if data is None:
            raise UserFacingError("找不到入口图片。")
        if len(data) > max_bytes:
            raise UserFacingError("图片太大。")
        dest.write_bytes(data)
