"""Pion IM流式消息与会话写入节流。"""

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from typing import TypeVar
from weakref import WeakKeyDictionary

from pion_agent.channels.pion.client import BotAPIError, BotClient

MAX_MESSAGE_CHARS = 16000
MAX_STREAM_CHARS = 64000
_MAX_CHUNK_CHARS = 4000
_APPEND_LIMIT = 20
_logger = logging.getLogger(__name__)
_T = TypeVar("_T")


@dataclass
class _ChatWrite:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    next_write: float = float("-inf")


_writes: WeakKeyDictionary[BotClient, dict[str, _ChatWrite]] = WeakKeyDictionary()


class _ChatWriter:
    def __init__(self, client: BotClient, chat_id: str, clock=time.monotonic, sleep=asyncio.sleep):
        self._client = client
        self._chat_id = chat_id
        self._clock = clock
        self._sleep = sleep
        self._state = _writes.setdefault(client, {}).setdefault(chat_id, _ChatWrite())

    async def _write(self, send: Callable[[], Awaitable[_T]]) -> _T:
        async with self._state.lock:
            delay = self._state.next_write - self._clock()
            if delay > 0:
                await self._sleep(delay)
            try:
                return await send()
            finally:
                self._state.next_write = self._clock() + 1

    async def start_stream(self) -> dict:
        return await self._write(lambda: self._client.start_stream(self._chat_id, format="markdown"))

    async def send_text(self, text: str) -> None:
        start = 0
        while start < len(text):
            end = min(len(text), start + MAX_MESSAGE_CHARS)
            if end < len(text):
                newline = text.rfind("\n", start, end)
                if newline >= 0:
                    end = newline + 1
            await self._write(partial(self._client.send_text, self._chat_id, text[start:end]))
            start = end


class PionStream:
    def __init__(
        self, client: BotClient, chat_id: str, *, min_interval: float = 0.5,
        max_chars: int, clock=time.monotonic, sleep=asyncio.sleep,
    ):
        self._client = client
        self._chat_id = chat_id
        self._writer = _ChatWriter(client, chat_id, clock, sleep)
        self._min_interval = min_interval
        if max_chars < 1:
            raise ValueError("流式消息上限必须大于零")
        self._max_chars = min(max_chars, MAX_STREAM_CHARS)
        self._clock = clock
        self._sleep = sleep
        self._buffer = ""
        self._message_id: int | None = None
        self._sent_chars = 0
        self._seq = 0
        self._append_times: deque[float] = deque(maxlen=_APPEND_LIMIT)
        self._last_flush = float("-inf")
        self._has_text = False
        self._fallback = False
        self._finished = False
        self._pending: asyncio.Task[None] | None = None

    async def append(self, delta: str) -> None:
        if self._finished or not delta:
            return
        await self._wait_pending()
        self._has_text = True
        self._buffer += delta
        if not self._fallback and self._clock() - self._last_flush >= self._min_interval:
            # 网关中断模型读取时，已在途的写入仍由 finish 接手。
            self._pending = asyncio.create_task(self._flush())
            await self._wait_pending()

    async def finish(self, *, note: str | None = None) -> None:
        if self._finished:
            return
        self._finished = True
        await self._wait_pending()
        if note:
            self._buffer += ("\n\n" if self._has_text else "") + note
        try:
            await self._flush()
        finally:
            await self._close_message()

    async def _wait_pending(self) -> None:
        if self._pending is None:
            return
        try:
            await asyncio.shield(self._pending)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._pending = None
            raise
        else:
            self._pending = None

    async def _close_message(self) -> None:
        if self._message_id is None:
            return
        try:
            await self._client.finish_stream(self._chat_id, self._message_id)
        except BotAPIError:
            _logger.warning("Pion IM流式消息收尾失败")
        finally:
            self._message_id = None
            self._sent_chars = 0
            self._seq = 0
            self._append_times.clear()

    async def _flush(self) -> None:
        while self._buffer and not self._fallback:
            if self._sent_chars == self._max_chars:
                await self._close_message()
            if self._message_id is None:
                message = await self._writer.start_stream()
                self._message_id = message["message_id"]

            size = min(_MAX_CHUNK_CHARS, self._max_chars - self._sent_chars)
            chunk = self._buffer[:size]
            if len(self._append_times) == _APPEND_LIMIT:
                delay = self._append_times[0] + 1 - self._clock()
                if delay > 0:
                    await self._sleep(delay)
            try:
                await self._client.append_stream(self._chat_id, self._message_id, self._seq + 1, chunk)
            except BotAPIError:
                self._fallback = True
                await self._close_message()
                break
            self._seq += 1
            self._sent_chars += len(chunk)
            self._buffer = self._buffer[len(chunk):]
            self._last_flush = self._clock()
            self._append_times.append(self._last_flush)

        if self._buffer and self._fallback:
            text, self._buffer = self._buffer, ""
            try:
                await self._writer.send_text(text)
            except BotAPIError:
                _logger.warning("Pion IM流式消息转为普通消息后发送失败")
