"""Pion IM渠道的收件与发件。"""

import asyncio
import json
import logging
import tempfile
from collections.abc import Sequence
from pathlib import Path

from pion_agent.channels.base import (
    Attachment,
    AttachmentTooLarge,
    Button,
    Channel,
    ChannelFatal,
    Command,
    InboundMessage,
    Interaction,
    MessageHandler,
    Sender,
    StreamHandle,
)
from pion_agent.channels.pion import stream
from pion_agent.channels.pion.client import BotAPIError, BotClient
from pion_agent.channels.pion.webhook import WebhookReceiver
from pion_agent.config import PionChannelConfig
from pion_agent.errors import UserFacingError
from pion_agent.i18n import t
from pion_agent.paths import Home

MAX_MESSAGE_CHARS = stream.MAX_MESSAGE_CHARS
_MISSING_WEBHOOK_SECRET = "Webhook 模式需要 .env 里的 PION_WEBHOOK_SECRET"

_FATAL_ERRORS = {
    "INVALID_TOKEN": "Pion IM Bot Key 已失效，请运行 pion-agent setup 重新配对",
    "POLL_PREEMPTED": "另一个进程正在用同一把 Bot Key 收消息，请先停掉它",
    "WEBHOOK_ACTIVE": (
        "这个机器人已设置为 Webhook 收件，请把 channels.pion.mode 改为 webhook，"
        "或在Pion IM里取消 Webhook"
    ),
}
_logger = logging.getLogger(__name__)


def _raise_if_fatal(error: BotAPIError) -> None:
    if error.code in _FATAL_ERRORS:
        raise ChannelFatal(_FATAL_ERRORS[error.code]) from None


def event_to_message(event: dict, bot_id: str) -> InboundMessage | None:
    if event.get("event_type") != "message.created" or event.get("bot_id") != bot_id:
        return None
    message = event["event"]["message"]
    sender = message.get("from")
    if not sender or sender.get("is_bot") or sender["id"] == bot_id:
        return None
    content = message["content"]
    kind = content["type"]
    if kind not in ("text", "image", "file", "voice"):
        kind = "other"
    attachments = ()
    if kind in ("image", "file", "voice"):
        file = content.get("file")
        if isinstance(file, dict) and file.get("file_id"):
            attachments = (Attachment(
                kind, file["file_id"], file.get("name") or file["file_id"],
                file.get("mime_type"), file.get("size"),
            ),)
    event_id = event["event_id"] if "event_id" in event else f"{bot_id}:{event['seq']}"
    return InboundMessage(
        channel="pion",
        event_id=event_id,
        chat_id=message["chat"]["id"],
        chat_kind="dm",
        sender=Sender(sender["id"], sender["first_name"]),
        text=content.get("text" if kind == "text" else "caption", "") if kind != "other" else "",
        kind=kind,
        attachments=attachments,
    )


def event_to_interaction(event, bot_id) -> Interaction | None:
    if event.get("event_type") != "interaction.created" or event.get("bot_id") != bot_id:
        return None
    interaction = event["event"]
    if interaction.get("source", {}).get("type") != "keyboard_button":
        return None
    sender = interaction["from"]
    if sender.get("is_bot") or sender["id"] == bot_id:
        return None
    message = interaction["message"]
    return Interaction(
        "pion", interaction["id"], message["chat"]["id"], str(message["message_id"]),
        Sender(sender["id"], sender["first_name"]), interaction["data"],
    )


async def _dispatch_event(event: dict, bot_id: str, handler: MessageHandler) -> None:
    message = event_to_message(event, bot_id)
    if message is not None:
        await handler.on_message(message)
    interaction = event_to_interaction(event, bot_id)
    if interaction is not None:
        await handler.on_interaction(interaction)


class PionChannel(Channel):
    name = "pion"
    supports_buttons = True

    def __init__(
        self, home: Home, cfg: PionChannelConfig, client: BotClient, *, webhook_secret: str = "",
    ):
        self._state_path = home.platform_dir(self.name) / "state.json"
        self._cfg = cfg
        self._client = client
        self._webhook_secret = webhook_secret
        self._webhook: WebhookReceiver | None = None
        self._webhook_closed = asyncio.Event()
        self._poll_task: asyncio.Task[None] | None = None
        self._sleep = asyncio.sleep
        self._receive_error: str | None = None

    def health(self) -> str | None:
        return self._receive_error

    async def _get_me(self) -> dict:
        try:
            return await self._client.get_me()
        except BotAPIError as error:
            _raise_if_fatal(error)
            raise

    async def start(self, handler: MessageHandler) -> None:
        if self._cfg.mode == "webhook" and not self._webhook_secret:
            raise UserFacingError(_MISSING_WEBHOOK_SECRET)
        bot = await self._get_me()
        bot_id = bot["id"]
        if self._cfg.mode == "webhook":
            async def on_event(event: dict) -> None:
                await _dispatch_event(event, bot_id, handler)

            receiver = WebhookReceiver(
                self._webhook_secret, self._cfg.webhook_host, self._cfg.webhook_port,
                self._cfg.webhook_path, on_event,
            )
            await receiver.start()
            self._webhook_closed.clear()
            self._webhook = receiver
            return
        cursor = self._load_cursor(bot_id)
        self._poll_task = asyncio.create_task(self._poll(handler, bot_id, cursor))

    def _load_cursor(self, bot_id: str) -> int:
        try:
            state = json.loads(self._state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return 0
        except ValueError:
            _logger.warning("Pion IM收件进度格式有误，将从头收件")
            return 0
        if isinstance(state, dict) and state.get("bot_id") == bot_id:
            cursor = state.get("cursor")
            if type(cursor) is int and cursor >= 0:
                return cursor
        self._save_cursor(bot_id, 0)
        return 0

    def _save_cursor(self, bot_id: str, cursor: int) -> None:
        directory = self._state_path.parent
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=directory, delete=False,
            ) as handle:
                temp_path = Path(handle.name)
                json.dump({"cursor": cursor, "bot_id": bot_id}, handle)
            temp_path.replace(self._state_path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    async def _poll(self, handler: MessageHandler, bot_id: str, cursor: int) -> None:
        delay = 1
        while True:
            try:
                events = await self._client.poll_events(cursor)
            except BotAPIError as error:
                self._receive_error = t(self.language, 'pion.receive_failed')
                _raise_if_fatal(error)
                # BotClient 对代理返回的 5xx 也会给出 BotAPIError。
                await self._sleep(delay)
                delay = min(delay * 2, 30)
                continue
            self._receive_error = None
            delay = 1
            for event in events:
                seq = event["seq"]
                if seq < cursor:
                    continue
                await _dispatch_event(event, bot_id, handler)
                cursor = seq + 1
                self._save_cursor(bot_id, cursor)

    async def wait_closed(self) -> None:
        if self._webhook is not None:
            await self._webhook_closed.wait()
            return
        task = self._poll_task
        if task is not None:
            await asyncio.wait((task,))
            if not task.cancelled():
                task.result()

    async def stop(self) -> None:
        try:
            if self._webhook is not None:
                await self._webhook.stop()
            if self._poll_task is not None:
                self._poll_task.cancel()
                await asyncio.gather(self._poll_task, return_exceptions=True)
        finally:
            self._webhook_closed.set()
            await self._client.aclose()

    async def send_text(self, chat_id: str, text: str) -> None:
        await stream._ChatWriter(self._client, chat_id).send_text(text)

    async def send_buttons(
        self, chat_id: str, text: str, rows: Sequence[Sequence[Button]],
    ) -> str:
        keyboard = [
            [{"text": button.label, "callback_data": button.data} for button in row]
            for row in rows
        ]
        message = await self._client.send_buttons(chat_id, text, keyboard)
        return str(message["message_id"])

    async def answer_interaction(self, interaction_id: str, text: str | None = None) -> None:
        try:
            await self._client.answer_interaction(interaction_id, text)
        except BotAPIError as error:
            _raise_if_fatal(error)
            _logger.warning("Pion IM未能应答按钮交互")

    async def close_buttons(self, chat_id: str, message_id: str, text: str) -> None:
        await self._client.edit_message(chat_id, message_id, text)

    async def download(self, attachment: Attachment, dest: Path, *, max_bytes: int) -> None:
        try:
            info = await self._client.get_file(attachment.file_id)
            await self._client.download(info["url"], dest, max_bytes=max_bytes)
        except BotAPIError as error:
            if error.code == "DOWNLOAD_TOO_LARGE":
                raise AttachmentTooLarge(t(self.language, "pion.download_limit")) from None
            raise UserFacingError(t(self.language, "pion.download_failed")) from None

    async def send_image(self, chat_id: str, path: Path, caption: str | None = None) -> None:
        await self._client.send_media(chat_id, "image", path, caption)

    async def send_file(self, chat_id: str, path: Path, caption: str | None = None) -> None:
        try:
            await self._client.send_media(chat_id, "file", path, caption)
        except BotAPIError as error:
            if error.code != "UNSUPPORTED_CONTENT_TYPE":
                raise
            await self.send_text(chat_id, t(self.language, 'pion.file_type', caption=caption or '', name=path.name))

    async def start_stream(self, chat_id: str) -> StreamHandle:
        return stream.PionStream(self._client, chat_id, max_chars=stream.MAX_STREAM_CHARS)

    async def send_typing(self, chat_id: str) -> None:
        try:
            await self._client.send_action(chat_id, "typing")
        except BotAPIError:
            _logger.warning("Pion IM发送「正在输入」状态失败")

    async def set_commands(self, commands: Sequence[Command]) -> None:
        try:
            await self._client.set_commands([
                {"command": command.name, "description": command.description}
                for command in commands
            ])
        except BotAPIError as error:
            _raise_if_fatal(error)
            raise

    async def check(self) -> str:
        bot = await self._get_me()
        return t(self.language, 'pion.connected', name=bot['name'])
