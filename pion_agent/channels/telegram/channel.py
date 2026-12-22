"""Telegram 入站事件和渠道出站操作。"""

import asyncio
import hmac
import json
import logging
import re
import tempfile
import time
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from aiohttp import web

from pion_agent.channels.base import (
    Attachment,
    Button,
    Channel,
    ChannelFatal,
    Command,
    InboundMessage,
    Interaction,
    MessageHandler,
    Sender,
)
from pion_agent.channels.editstream import EditStream
from pion_agent.channels.telegram.client import TelegramClient, TelegramError
from pion_agent.channels.telegram.format import split_text, to_html
from pion_agent.config import TelegramChannelConfig
from pion_agent.errors import UserFacingError
from pion_agent.i18n import Lang, t
from pion_agent.paths import Home

_logger = logging.getLogger(__name__)
_MISSING_WEBHOOK_SECRET = "Telegram 渠道缺少 TELEGRAM_WEBHOOK_SECRET，请运行 pion-agent setup"
_SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"


def group_usage(bot: dict, *, lang: Lang = "zh") -> str:
    """群里怎么和机器人互动。隐私模式开着时普通 @ 不会投递给机器人。"""
    name = bot.get("username", t(lang, "setup.telegram_username"))
    return t(lang, "setup.telegram_group", name=name)


def privacy_warning(bot: dict, *, lang: Lang = "zh") -> str | None:
    if bot.get("can_read_all_group_messages"):
        return None
    name = bot.get("username", t(lang, "setup.telegram_username"))
    return t(lang, "setup.telegram_privacy", name=name)


_UPDATE_RETENTION = 24 * 60 * 60
_GROUPS = ("group", "supergroup")


def _raise_if_fatal(error: TelegramError) -> None:
    if error.code in (401, 409):
        raise ChannelFatal(str(error)) from None


def _sender(user: dict, bot_id: int) -> Sender | None:
    user_id = user.get("id")
    if type(user_id) is not int or user_id == bot_id or user.get("is_bot"):
        return None
    names = " ".join(filter(None, (user.get("first_name"), user.get("last_name"))))
    return Sender(str(user_id), names or user.get("username", ""))


def _mentions_bot(text: str, entities: list[dict], mention: str, bot_id: int) -> bool:
    encoded = text.encode("utf-16-le")
    target = mention.lower()
    for entity in entities:
        if entity.get("type") == "text_mention" and entity.get("user", {}).get("id") == bot_id:
            return True
        if entity.get("type") == "mention":
            start = entity["offset"] * 2
            end = start + entity["length"] * 2
            if encoded[start:end].decode("utf-16-le", errors="replace").lower() == target:
                return True
    return False


def _attachment(message: dict) -> Attachment | None:
    if "animation" in message or "live_photo" in message:
        return None
    if photos := message.get("photo"):
        media = max(photos, key=lambda photo: (
            photo["width"] * photo["height"], photo.get("file_size", 0),
        ))
        return Attachment("image", media["file_id"], "photo.jpg", "image/jpeg",
                          media.get("file_size"))
    if media := message.get("document"):
        mime = media.get("mime_type")
        kind = "image" if mime and mime.startswith("image/") else "file"
        return Attachment(kind, media["file_id"], media.get("file_name", "document"),
                          mime, media.get("file_size"))
    if media := message.get("voice") or message.get("audio"):
        name = "voice.ogg" if "voice" in message else "audio"
        return Attachment("voice", media["file_id"], media.get("file_name", name),
                          media.get("mime_type"), media.get("file_size"))
    return None


@dataclass
class _ChatWrites:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    completed: float | None = None


class _TelegramStream(EditStream):
    def __init__(
        self, client: TelegramClient, chat_id: str,
        write_slot: Callable[[str], AbstractAsyncContextManager[None]],
        clock: Callable[[], float], lang: Lang,
    ):
        self._client = client
        self._chat_id = chat_id
        self._write_slot = write_slot
        self._plain: dict[str, str] = {}
        super().__init__(self._send_plain, self._edit_plain, max_chars=4000,
                         interval=1.5, clock=clock, lang=lang)

    async def _send_plain(self, text: str) -> str:
        async with self._write_slot(self._chat_id):
            message = await self._client.send_message(self._chat_id, text)
        message_id = str(message["message_id"])
        self._plain[message_id] = text
        return message_id

    async def _edit_plain(self, message_id: str, text: str) -> None:
        async with self._write_slot(self._chat_id):
            await self._client.edit_message_text(self._chat_id, message_id, text)
        self._plain[message_id] = text

    async def finish(self, *, note: str | None = None) -> None:
        await super().finish(note=note)
        for message_id, text in self._plain.items():
            try:
                async with self._write_slot(self._chat_id):
                    await self._client.edit_message_text(
                        self._chat_id, message_id, to_html(text), html=True,
                    )
            except TelegramError:
                _logger.warning("Telegram 未能添加流式消息格式，已保留纯文本。")


class TelegramChannel(Channel):
    name = "telegram"
    supports_buttons = True

    def __init__(
        self, home: Home, config: TelegramChannelConfig, client: TelegramClient, *,
        webhook_secret: str = "",
    ):
        self._config = config
        self._client = client
        self._secret = webhook_secret.encode()
        self._state_path = home.platform_dir(self.name) / "state.json"
        self._state: dict = {}
        self._bot_id = 0
        self._username = ""
        self._mention = re.compile(r"(?!)")
        self._command = re.compile(r"(?!)")
        self._poll_task: asyncio.Task[None] | None = None
        self._runner: web.AppRunner | None = None
        self._closed = asyncio.Event()
        self._webhook_lock = asyncio.Lock()
        self._writes: dict[str, _ChatWrites] = {}
        self._clock = time.monotonic
        self._sleep = asyncio.sleep
        self.check_warnings: tuple[str, ...] = ()
        self._receive_error: str | None = None

    def health(self) -> str | None:
        return self._receive_error

    async def start(self, handler: MessageHandler) -> None:
        if self._config.mode == "webhook":
            if not self._secret:
                raise UserFacingError(_MISSING_WEBHOOK_SECRET)
            if not self._config.webhook_url:
                raise UserFacingError(t(self.language, 'telegram.webhook_url'))
        try:
            bot = await self._client.get_me()
            self._bot_id, self._username = bot["id"], bot["username"]
            mention = f"@{re.escape(self._username)}(?![a-zA-Z0-9_])"
            self._mention = re.compile(mention, re.IGNORECASE | re.ASCII)
            self._command = re.compile(rf"^/[\w-]+{mention}(?=\s|$)", re.IGNORECASE)
            self._load_state()
            if self._config.mode == "webhook":
                await self._start_webhook(handler, self._config.webhook_url)
            else:
                await self._client.delete_webhook()
                self._poll_task = asyncio.create_task(self._poll(handler))
        except TelegramError as error:
            _raise_if_fatal(error)
            raise

    async def wait_closed(self) -> None:
        task = self._poll_task
        if task is None:
            await self._closed.wait()
        else:
            await asyncio.wait((task,))
            if not task.cancelled():
                task.result()

    async def stop(self) -> None:
        try:
            if self._poll_task is not None:
                self._poll_task.cancel()
                await asyncio.gather(self._poll_task, return_exceptions=True)
            if self._runner is not None:
                await self._runner.cleanup()
                self._runner = None
        finally:
            self._closed.set()
            await self._client.aclose()

    async def check(self) -> str:
        try:
            bot = await self._client.get_me()
        except TelegramError as error:
            _raise_if_fatal(error)
            raise
        warning = privacy_warning(bot, lang=self.language)
        self.check_warnings = (warning,) if warning else ()
        return t(self.language, 'telegram.connected', username=bot['username'])

    def _load_state(self) -> None:
        try:
            state = json.loads(self._state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except ValueError:
            _logger.warning("Telegram 收件进度格式有误。")
            return
        if isinstance(state, dict) and state.get("bot_id") == self._bot_id:
            self._state = state

    def _save_state(self, **changes) -> None:
        state = {**self._state, **changes, "bot_id": self._bot_id}
        directory = self._state_path.parent
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=directory, delete=False,
            ) as handle:
                temp_path = Path(handle.name)
                json.dump(state, handle)
            temp_path.replace(self._state_path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
        self._state = state

    async def _poll(self, handler: MessageHandler) -> None:
        delay = 1
        offset = self._state.get("offset")
        offset_at = self._state.get("offset_at")
        if type(offset) is not int or offset <= 0:
            offset = None
        while True:
            # Telegram 在长期无消息后可能从更小的编号重新开始。
            if type(offset_at) in (int, float) and time.time() - offset_at >= _UPDATE_RETENTION:
                offset = None
            try:
                updates = await self._client.get_updates(offset)
            except TelegramError as error:
                self._receive_error = t(self.language, 'telegram.receive_failed')
                _raise_if_fatal(error)
                await self._sleep(max(delay, error.retry_after or 0))
                delay = min(delay * 2, 30)
                continue
            self._receive_error = None
            delay = 1
            next_offset = offset
            for update in sorted(updates, key=lambda item: item["update_id"]):
                update_id = update["update_id"]
                if next_offset is None or update_id >= next_offset:
                    await self._dispatch(update, handler)
                    next_offset = update_id + 1
            if next_offset != offset:
                offset_at = time.time()
                self._save_state(offset=next_offset, offset_at=offset_at)
                offset = next_offset

    async def _start_webhook(self, handler: MessageHandler, public_url: str) -> None:
        async def receive(request: web.Request) -> web.Response:
            supplied = request.headers.get(_SECRET_HEADER, "").encode(errors="surrogateescape")
            if not hmac.compare_digest(supplied, self._secret):
                raise web.HTTPForbidden()
            try:
                update = await request.json()
            except (ValueError, LookupError):
                raise web.HTTPBadRequest() from None
            if not isinstance(update, dict) or type(update.get("update_id")) is not int:
                raise web.HTTPBadRequest()
            event_id = str(update["update_id"])
            async with self._webhook_lock:
                now = time.time()
                previous = self._state.get("webhook_seen", {})
                seen = {key: stamp for key, stamp in previous.items()
                        if now - stamp < _UPDATE_RETENTION}
                if event_id not in seen:
                    await self._dispatch(update, handler)
                    seen[event_id] = now
                    self._save_state(webhook_seen=seen)
            return web.Response()

        app = web.Application()
        app.router.add_post(self._config.webhook_path, receive)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(
                runner, self._config.webhook_host, self._config.webhook_port,
            ).start()
            await self._client.set_webhook(public_url, self._secret.decode())
        except BaseException:
            await runner.cleanup()
            raise
        self._runner = runner

    async def _dispatch(self, update: dict, handler: MessageHandler) -> None:
        callback = update.get("callback_query")
        message = callback.get("message") if callback else update.get("message")
        if not message:
            return
        chat = message.get("chat", {})
        chat_type = chat.get("type")
        if chat_type not in ("private", *_GROUPS):
            return
        sender = _sender((callback or message).get("from", {}), self._bot_id)
        if sender is None:
            return
        chat_id = str(chat["id"])
        if callback:
            data = callback.get("data")
            if isinstance(data, str):
                await handler.on_interaction(Interaction(
                    self.name, callback["id"], chat_id, str(message["message_id"]), sender, data,
                ))
            return

        body = message.get("text")
        text = body or message.get("caption", "")
        entities = message.get("entities" if body else "caption_entities", [])
        is_group = chat_type in _GROUPS
        addressed = not is_group or self._addressed(message, text, entities)
        attachment = _attachment(message)
        await handler.on_message(InboundMessage(
            self.name, str(update["update_id"]), chat_id, "group" if is_group else "dm",
            sender, self._mention.sub("", text).strip(),
            kind=attachment.kind if attachment else ("text" if body else "other"),
            attachments=(attachment,) if attachment else (),
            addressed=addressed, chat_title=chat.get("title", "") if is_group else "",
        ))

    def _addressed(self, message: dict, text: str, entities: list[dict]) -> bool:
        reply = message.get("reply_to_message", {})
        if reply.get("from", {}).get("id") == self._bot_id:
            return True
        if "forward_origin" in message:
            return False
        return bool(self._command.match(text)) or _mentions_bot(
            text, entities, f"@{self._username}", self._bot_id,
        )

    @asynccontextmanager
    async def _write_slot(self, chat_id: str):
        # asyncio.Lock 按等待顺序授予同一聊天的写入机会。
        writes = self._writes.setdefault(chat_id, _ChatWrites())
        async with writes.lock:
            if writes.completed is not None:
                interval = 3 if chat_id.startswith("-") else 1
                remaining = writes.completed + interval - self._clock()
                if remaining > 0:
                    await self._sleep(remaining)
            try:
                yield
            finally:
                writes.completed = self._clock()

    async def send_text(self, chat_id: str, text: str) -> None:
        for part in split_text(text):
            try:
                async with self._write_slot(chat_id):
                    await self._client.send_message(chat_id, to_html(part), html=True)
            except TelegramError as error:
                if error.code != 400 or "parse entities" not in error.description.lower():
                    raise
                async with self._write_slot(chat_id):
                    await self._client.send_message(chat_id, part)

    async def start_stream(self, chat_id: str) -> EditStream:
        return _TelegramStream(self._client, chat_id, self._write_slot, self._clock, self.language)

    async def send_typing(self, chat_id: str) -> None:
        async with self._write_slot(chat_id):
            await self._client.send_chat_action(chat_id)

    async def set_commands(self, commands: Sequence[Command]) -> None:
        try:
            await self._client.set_my_commands(commands)
        except TelegramError as error:
            _raise_if_fatal(error)
            raise

    async def send_buttons(
        self, chat_id: str, text: str, rows: Sequence[Sequence[Button]],
    ) -> str:
        for row in rows:
            for button in row:
                if not 1 <= len(button.data.encode()) <= 64:
                    raise ValueError("Telegram 按钮数据须为 1 到 64 字节")
        keyboard = [
            [{"text": button.label, "callback_data": button.data} for button in row]
            for row in rows
        ]
        async with self._write_slot(chat_id):
            message = await self._client.send_message(
                chat_id, text, reply_markup={"inline_keyboard": keyboard},
            )
        return str(message["message_id"])

    async def answer_interaction(self, interaction_id: str, text: str | None = None) -> None:
        await self._client.answer_callback_query(interaction_id, text)

    async def close_buttons(self, chat_id: str, message_id: str, text: str) -> None:
        async with self._write_slot(chat_id):
            await self._client.edit_message_text(
                chat_id, message_id, text, reply_markup={"inline_keyboard": []},
            )

    async def download(self, attachment: Attachment, dest: Path, *, max_bytes: int) -> None:
        info = await self._client.get_file(attachment.file_id)
        await self._client.download_file(info.get("file_path", ""), dest, max_bytes=max_bytes)

    async def send_image(self, chat_id: str, path: Path, caption: str | None = None) -> None:
        if path.stat().st_size > 10 * 1024 * 1024:
            await self.send_file(chat_id, path, caption)
            return
        async with self._write_slot(chat_id):
            await self._client.send_photo(chat_id, path, caption)

    async def send_voice(self, chat_id: str, path: Path, caption: str | None = None) -> None:
        if path.stat().st_size > 50 * 1024 * 1024:
            note = t(self.language, 'telegram.voice_limit')
            await self.send_text(chat_id, f"{caption}\n{note}" if caption else note)
            return
        async with self._write_slot(chat_id):
            if path.suffix.lower() in {".ogg", ".opus"}:
                await self._client.send_voice(chat_id, path, caption)
            else:
                await self._client.send_audio(chat_id, path, caption)

    async def send_file(self, chat_id: str, path: Path, caption: str | None = None) -> None:
        async with self._write_slot(chat_id):
            await self._client.send_document(chat_id, path, caption)
