import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Sequence
from uuid import uuid4

from pion_agent.channels.base import (
    Button,
    Channel,
    InboundMessage,
    Interaction,
    MessageHandler,
    Sender,
)
from pion_agent.console import BackendError
from pion_agent.i18n import t

LOCAL_SENDER = Sender("local", "主人")
EventCallback = Callable[[dict], Awaitable[None]]


class _ConsoleStream:
    def __init__(self, channel: "ConsoleChannel"):
        self._channel = channel
        self._finished = False

    async def set_reasoning_status(self, text: str) -> None:
        await self._channel.emit("reasoning", text=text)

    async def append(self, delta: str) -> None:
        await self._channel.emit("text", delta=self._channel.redact(delta))

    async def on_tool_start(self, call_id: str, name: str, arguments: str) -> None:
        await self._channel.emit(
            "tool_start", call_id=call_id, name=self._channel.redact(name),
            arguments=self._channel.redact(arguments),
        )

    async def on_tool_result(self, call_id: str, output: str) -> None:
        length = len(output)
        output = self._channel.redact(output)
        if len(output) > 4000:
            output = t(self._channel.language, 'console.tool_truncated', output=output[:4000], length=length)
        await self._channel.emit("tool_result", call_id=call_id, output=output)

    async def on_tool_end(self, call_id: str, name: str, ok: bool, seconds: float) -> None:
        await self._channel.emit("tool_end", call_id=call_id, ok=ok, seconds=seconds)

    async def finish(self, *, note: str | None = None) -> None:
        if not self._finished:
            self._finished = True
            await self._channel.emit(
                "finish", note=self._channel.redact(note) if note is not None else None,
            )


class ConsoleChannel(Channel):
    name = "local"
    supports_buttons = True

    def __init__(self, secrets: Sequence[str]):
        self._handler: MessageHandler | None = None
        self._subscribers: dict[object, EventCallback] = {}
        self._event_lock = asyncio.Lock()
        self._answers: dict[str, str | None] = {}
        self._delivering: dict[str, asyncio.Event] = {}
        self._secret_values: set[str] = set()
        self._redaction: re.Pattern[str] | None = None
        self.add_secrets(secrets)

    def add_secrets(self, secrets: Sequence[str]) -> None:
        new_values = {value for value in secrets if value} - self._secret_values
        if not new_values:
            return
        self._secret_values.update(new_values)
        values = self._secret_values | {
            json.dumps(value, ensure_ascii=ascii_only)[1:-1]
            for value in self._secret_values for ascii_only in (False, True)
        }
        self._redaction = re.compile(
            "|".join(re.escape(value) for value in sorted(values, key=len, reverse=True)),
        )

    def redact(self, text: str) -> str:
        return self._redaction.sub("***", text) if self._redaction is not None else text

    @property
    def can_prompt(self) -> bool:
        return bool(self._subscribers)

    def subscribe(self, callback: EventCallback) -> Callable[[], None]:
        token = object()
        self._subscribers[token] = callback

        def unsubscribe() -> None:
            self._subscribers.pop(token, None)

        return unsubscribe

    async def emit(self, event: str, **fields) -> int:
        delivered = 0
        async with self._event_lock:
            for token, callback in tuple(self._subscribers.items()):
                if token not in self._subscribers:
                    continue
                try:
                    await callback({"event": event, **fields})
                except Exception:  # noqa: BLE001 — 一个界面故障不影响其他界面。
                    self._subscribers.pop(token, None)
                else:
                    delivered += 1
        return delivered

    async def start(self, handler: MessageHandler) -> None:
        self._handler = handler

    async def stop(self) -> None:
        self._handler = None

    async def check(self) -> str:
        return t(self.language, 'console.ready')

    async def send(self, text: str, *, cwd: str | None = None) -> None:
        if self._handler is None:
            raise BackendError(t(self.language, 'console.not_started'))
        await self._handler.on_message(InboundMessage(
            self.name, uuid4().hex, "local", "dm", LOCAL_SENDER, text, local_cwd=cwd,
        ))

    async def send_text(self, chat_id: str, text: str) -> None:
        await self.emit("message", text=self.redact(text))

    async def start_stream(self, chat_id: str) -> _ConsoleStream:
        return _ConsoleStream(self)

    async def send_buttons(
        self, chat_id: str, text: str, rows: Sequence[Sequence[Button]],
    ) -> str:
        message_id = uuid4().hex
        ready = self._delivering[message_id] = asyncio.Event()
        try:
            delivered = await self.emit(
                "prompt", message_id=message_id, text=self.redact(text),
                options=[
                    {"label": self.redact(button.label), "value": button.data}
                    for row in rows for button in row
                ],
            )
            if not delivered:
                raise BackendError(t(self.language, 'console.prompts_unavailable'))
        finally:
            del self._delivering[message_id]
            ready.set()
        return message_id

    async def answer(self, message_id: str, value: str) -> None:
        handler = self._handler
        if handler is None:
            raise BackendError(t(self.language, 'console.not_started'))
        ready = self._delivering.get(message_id)
        if ready is not None:
            await ready.wait()
        interaction_id = uuid4().hex
        self._answers[interaction_id] = t(self.language, 'console.expired')
        try:
            await handler.on_interaction(Interaction(
                self.name, interaction_id, "local", message_id, LOCAL_SENDER, value,
            ))
            error = self._answers[interaction_id]
            if error is not None:
                raise BackendError(error)
        finally:
            del self._answers[interaction_id]

    async def answer_interaction(self, interaction_id: str, text: str | None = None) -> None:
        if interaction_id in self._answers:
            self._answers[interaction_id] = text

    async def close_buttons(self, chat_id: str, message_id: str, text: str) -> None:
        await self.emit("prompt_closed", message_id=message_id, text=self.redact(text))
