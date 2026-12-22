import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from pion_agent.i18n import Lang, t

_logger = logging.getLogger(__name__)


class EditStream:
    """把一轮输出写入一条或多条可编辑的消息。"""

    def __init__(
        self,
        send: Callable[[str], Awaitable[str]],
        edit: Callable[[str, str], Awaitable[None]],
        *,
        max_chars: int,
        interval: float = 1.0,
        clock: Callable[[], float] = time.monotonic, lang: Lang = "zh",
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        if max_chars <= 0:
            raise ValueError("max_chars 必须是正整数")
        self._send = send
        self._edit = edit
        self._max_chars = max_chars
        self._interval = interval
        self._clock = clock
        # 节流由下一次 append 或 finish 推进，无需休眠。
        self._lock = asyncio.Lock()
        self._text = ""
        self._lang = lang
        self._message_id: str | None = None
        self._written = ""
        self._last_write = 0.0
        self._showing_status = False

    async def set_reasoning_status(self, text: str) -> None:
        async with self._lock:
            if not self._text and await self._write(text, final=False):
                self._showing_status = True

    async def append(self, delta: str) -> None:
        async with self._lock:
            self._text += delta
            await self._flush(final=False)

    async def finish(self, *, note: str | None = None) -> None:
        async with self._lock:
            if not self._text:
                self._text = note or t(self._lang, "channel.empty_stream")
            elif note:
                await self._seal_overflow(final=True)
                if len(self._text) + 2 + len(note) <= self._max_chars:
                    self._text += "\n\n" + note
                else:
                    await self._flush(final=True)
                    self._message_id = None
                    self._text = note
            await self._flush(final=True)

    async def _flush(self, *, final: bool) -> None:
        if not await self._seal_overflow(final=final):
            return
        if self._text and (
            final
            or self._showing_status
            or self._message_id is None
            or self._clock() - self._last_write >= self._interval
        ):
            await self._write(self._text, final=final)

    async def _seal_overflow(self, *, final: bool) -> bool:
        # 分段时先定稿当前消息，再发送后续内容。失败的编辑保留待写文本。
        start = 0
        try:
            while len(self._text) - start > self._max_chars:
                end = start + self._max_chars
                newline = self._text.rfind("\n", start, end)
                if newline >= start:
                    end = newline + 1
                if not await self._write(self._text[start:end], final=final):
                    return False
                self._message_id = None
                start = end
            return True
        finally:
            if start:
                self._text = self._text[start:]

    async def _write(self, text: str, *, final: bool) -> bool:
        if self._message_id is None:
            self._message_id = await self._send(text)
        elif text == self._written:
            return True
        else:
            try:
                await self._edit(self._message_id, text)
            except Exception:  # noqa: BLE001 — 渠道适配器可抛出不同类型的编辑异常。
                # 渠道异常可能含请求正文或密钥。
                _logger.warning("流式消息编辑失败。")
                self._last_write = self._clock()
                if not final:
                    return False
                self._message_id = await self._send(text)
        self._last_write = self._clock()
        self._written = text
        self._showing_status = False
        return True
