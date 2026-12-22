import asyncio
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from pion_agent.channels.base import (
    Attachment,
    Button,
    Channel,
    InboundMessage,
    Interaction,
    MessageHandler,
    Sender,
)
from pion_agent.channels.editstream import EditStream
from pion_agent.channels.feishu.cards import (
    MAX_CARD_CHARS,
    buttons_card,
    closed_card,
    parse_message_content,
    strip_mentions,
    text_card,
)
from pion_agent.channels.feishu.client import FeishuClient, FeishuError
from pion_agent.channels.feishu.source import (
    CALLBACK_TIMEOUT,
    CARD_ACTION,
    MESSAGE_RECEIVE,
    EventSource,
    FeishuEvent,
)
from pion_agent.config import FeishuChannelConfig
from pion_agent.errors import UserFacingError
from pion_agent.i18n import localize_error, t


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""


def _sender(identity: dict, name: object) -> Sender | None:
    open_id = _string(identity.get("open_id"))
    return Sender(open_id, _string(name) or open_id[-6:]) if open_id else None


class FeishuChannel(Channel):
    name = "feishu"
    supports_buttons = True

    def __init__(self, home, config: FeishuChannelConfig, client: FeishuClient, source: EventSource):
        self._client = client
        self._source = source
        self._bot_open_id = ""
        self._answers: dict[str, asyncio.Future[dict]] = {}

    def health(self) -> str | None:
        error = getattr(self._source, "receive_error", None)
        return localize_error(self.language, error) if error else None

    async def start(self, handler: MessageHandler) -> None:
        self._bot_open_id = (await self._client.bot_info())["open_id"]

        async def on_event(event: FeishuEvent) -> dict | None:
            if event.type == MESSAGE_RECEIVE:
                await self._receive_message(event.body, handler)
            elif event.type == CARD_ACTION:
                return await self._receive_action(event, handler)
            return None

        await self._source.start(on_event)

    async def stop(self) -> None:
        try:
            await self._source.stop()
        finally:
            await self._client.aclose()

    async def _receive_message(self, body: dict, handler: MessageHandler) -> None:
        author = _object(body.get("sender"))
        if author.get("sender_type") != "user":
            return
        sender = _sender(_object(author.get("sender_id")), author.get("name"))
        message = _object(body.get("message"))
        message_id = _string(message.get("message_id"))
        chat_id = _string(message.get("chat_id"))
        chat_type = _string(message.get("chat_type"))
        if sender is None or sender.user_id == self._bot_open_id or not all(
            (message_id, chat_id, chat_type),
        ):
            return

        msg_type = _string(message.get("message_type"))
        text, attachments = parse_message_content(msg_type, _string(message.get("content")))
        mentions = message.get("mentions")
        text, addressed = strip_mentions(
            text, mentions if isinstance(mentions, list) else [], self._bot_open_id,
        )
        kind = "other"
        if msg_type in ("text", "post"):
            kind = "text"
        elif attachments:
            kind = attachments[0].kind
        await handler.on_message(InboundMessage(
            channel=self.name,
            event_id=message_id,
            chat_id=chat_id,
            chat_kind="dm" if chat_type == "p2p" else "group",
            sender=sender,
            text=text,
            kind=kind,
            attachments=tuple(replace(item, file_id=f"{message_id}:{item.file_id}")
                              for item in attachments),
            addressed=chat_type == "p2p" or addressed,
        ))

    async def _receive_action(self, event: FeishuEvent, handler: MessageHandler) -> dict:
        body = event.body
        operator = _object(body.get("operator"))
        sender = _sender(operator, operator.get("name"))
        context = _object(body.get("context"))
        chat_id = _string(context.get("open_chat_id"))
        message_id = _string(context.get("open_message_id"))
        data = _string(_object(_object(body.get("action")).get("value")).get("data"))
        interaction_id = _string(body.get("token")) or event.event_id
        if sender is None or not all((chat_id, message_id, data, interaction_id)):
            return {}

        pending = self._answers.get(interaction_id)
        if pending is not None:
            return await asyncio.shield(pending)

        answer = asyncio.get_running_loop().create_future()
        self._answers[interaction_id] = answer
        try:
            async with asyncio.timeout(CALLBACK_TIMEOUT):
                await handler.on_interaction(Interaction(
                    self.name, interaction_id, chat_id, message_id, sender, data,
                ))
                return await asyncio.shield(answer)
        except TimeoutError:
            return {}
        finally:
            if not answer.done():
                answer.set_result({})
            self._answers.pop(interaction_id)

    async def answer_interaction(self, interaction_id: str, text: str | None = None) -> None:
        answer = self._answers.get(interaction_id)
        if answer is not None and not answer.done():
            answer.set_result({"toast": {"type": "info", "content": text}} if text else {})

    async def _send_text_card(self, chat_id: str, text: str) -> str:
        try:
            return await self._client.send_message(chat_id, "interactive", text_card(text))
        except FeishuError as error:
            if error.code != 230099:
                raise
        # 纯文本消息无法用卡片接口更新。借此让 EditStream 在最终编辑
        # 失败时发送完整内容，同样保留纯文本回退。
        return await self._client.send_message(chat_id, "text", {"text": text})

    async def send_text(self, chat_id: str, text: str) -> None:
        for start in range(0, len(text), MAX_CARD_CHARS):
            await self._send_text_card(chat_id, text[start:start + MAX_CARD_CHARS])

    async def start_stream(self, chat_id: str) -> EditStream:
        async def send(text: str) -> str:
            return await self._send_text_card(chat_id, text)

        async def edit(message_id: str, text: str) -> None:
            await self._client.update_card(message_id, text_card(text))

        return EditStream(send, edit, max_chars=MAX_CARD_CHARS, interval=1.0, lang=self.language)

    async def send_buttons(
        self, chat_id: str, text: str, rows: Sequence[Sequence[Button]],
    ) -> str:
        return await self._client.send_message(chat_id, "interactive", buttons_card(text, rows))

    async def close_buttons(self, chat_id: str, message_id: str, text: str) -> None:
        await self._client.update_card(message_id, closed_card(text))

    async def send_image(self, chat_id: str, path: Path, caption: str | None = None) -> None:
        key = await self._client.upload_image(path)
        await self._client.send_message(chat_id, "image", {"image_key": key})
        if caption:
            await self.send_text(chat_id, caption)

    async def send_file(self, chat_id: str, path: Path, caption: str | None = None) -> None:
        key = await self._client.upload_file(path)
        await self._client.send_message(chat_id, "file", {"file_key": key})
        if caption:
            await self.send_text(chat_id, caption)

    async def send_voice(self, chat_id: str, path: Path, caption: str | None = None) -> None:
        if path.suffix.lower() not in {".ogg", ".opus"}:
            await self.send_file(chat_id, path, caption)
            return
        key = await self._client.upload_voice(path)
        await self._client.send_message(chat_id, "audio", {"file_key": key})
        if caption:
            await self.send_text(chat_id, caption)

    async def download(self, attachment: Attachment, dest: Path, *, max_bytes: int) -> None:
        message_id, _, file_key = attachment.file_id.partition(":")
        if not message_id or not file_key:
            raise UserFacingError(t(self.language, 'feishu.bad_resource'))
        kind = "image" if attachment.kind == "image" else "file"
        await self._client.download_resource(message_id, file_key, kind, dest, max_bytes=max_bytes)

    async def check(self) -> str:
        bot = await self._client.bot_info()
        return t(self.language, 'feishu.connected', name=bot['app_name'])
