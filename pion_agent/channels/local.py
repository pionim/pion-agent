import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Sequence
from uuid import uuid4

from pion_agent.channels.base import (
    Button,
    Channel,
    InboundMessage,
    MessageHandler,
    Sender,
)


class _LocalStream:
    def __init__(self, stdout, redaction: re.Pattern[str] | None):
        self._stdout = stdout
        self._redaction = redaction
        self._finished = False
        self._line_open = False
        self._showing_status = False
        self._active_tool: str | None = None
        self._tool_lines: dict[str, str] = {}

    def break_line(self) -> None:
        if self._showing_status:
            print("\r\033[2K", end="", file=self._stdout, flush=True)
            self._showing_status = False
        if self._line_open:
            print(file=self._stdout, flush=True)
        self._line_open = False
        self._active_tool = None

    async def set_reasoning_status(self, text: str) -> None:
        self.break_line()
        self._showing_status = self._stdout.isatty()
        print(text, end="" if self._showing_status else "\n", file=self._stdout, flush=True)

    async def append(self, delta: str) -> None:
        if self._active_tool is not None or self._showing_status:
            self.break_line()
        if delta:
            print(delta, end="", file=self._stdout, flush=True)
            self._line_open = not delta.endswith("\n")

    async def on_tool_start(self, call_id: str, name: str, arguments: str) -> None:
        self.break_line()
        name = "".join(char for char in name if char.isprintable())
        if self._redaction is not None:
            arguments = self._redaction.sub("***", arguments)
        summary = "".join(char if char.isprintable() else " " for char in arguments[:81])
        if len(summary) > 80:
            summary = summary[:79] + "…"
        line = f"▸ {name} {summary}".rstrip()
        self._tool_lines[call_id] = line
        print(line, end="", file=self._stdout, flush=True)
        self._active_tool = call_id
        self._line_open = True

    async def on_tool_end(self, call_id: str, name: str, ok: bool, seconds: float) -> None:
        line = self._tool_lines.pop(call_id)
        prefix = ""
        if call_id != self._active_tool:
            self.break_line()
            prefix = line
        print(f"{prefix} {'✓' if ok else '✗'} {seconds:.2f}s", file=self._stdout, flush=True)
        self._active_tool = None
        self._line_open = False

    async def finish(self, *, note: str | None = None) -> None:
        if self._finished:
            return
        self._finished = True
        self.break_line()
        if note is not None:
            print(note, file=self._stdout, flush=True)


class LocalChannel(Channel):
    name = "local"
    supports_buttons = False

    def __init__(
        self, stdin, stdout, *, secrets: Sequence[str] = (), cwd: str | None = None,
    ):
        self._stdin = stdin
        self._stdout = stdout
        self._cwd = cwd
        values = {
            json.dumps(value, ensure_ascii=ensure_ascii)[1:-1]
            for value in secrets if value
            for ensure_ascii in (False, True)
        }
        self._redaction = (
            re.compile("|".join(re.escape(value) for value in sorted(values, key=len, reverse=True)))
            if values else None
        )
        self._choice_ready = asyncio.Event()
        self._handler: MessageHandler | None = None
        self._stream: _LocalStream | None = None

    async def start(self, handler: MessageHandler) -> None:
        self._handler = handler

    async def stop(self) -> None:
        self._handler = None

    async def send_text(self, chat_id: str, text: str) -> None:
        if self._stream is not None:
            self._stream.break_line()
        print(text, file=self._stdout, flush=True)

    async def send_buttons(
        self, chat_id: str, text: str, rows: Sequence[Sequence[Button]],
    ) -> str:
        message_id = await super().send_buttons(chat_id, text, rows)
        self._choice_ready.set()
        return message_id

    async def _wait_for_input(self, wait_idle: Callable[[], Awaitable[None]]) -> None:
        idle = asyncio.create_task(wait_idle())
        choice = asyncio.create_task(self._choice_ready.wait())
        try:
            await asyncio.wait((idle, choice), return_when=asyncio.FIRST_COMPLETED)
            if idle.done():
                idle.result()
        finally:
            idle.cancel()
            choice.cancel()
            await asyncio.gather(idle, choice, return_exceptions=True)

    async def start_stream(self, chat_id: str) -> _LocalStream:
        self._stream = _LocalStream(self._stdout, self._redaction)
        return self._stream

    async def check(self) -> str:
        return "本机终端可用"

    async def _terminal_line(self, wait_idle: Callable[[], Awaitable[None]]) -> str:
        loop = asyncio.get_running_loop()
        fd = self._stdin.fileno()
        ready = loop.create_future()

        async def show_prompt():
            await wait_idle()
            print("> ", end="", file=self._stdout, flush=True)

        def on_readable():
            loop.remove_reader(fd)
            if not ready.done():
                ready.set_result(None)

        loop.add_reader(fd, on_readable)
        prompt = asyncio.create_task(show_prompt())
        try:
            await ready
        finally:
            loop.remove_reader(fd)
            prompt.cancel()
            await asyncio.gather(prompt, return_exceptions=True)
        return self._stdin.readline()

    async def run(self, *, wait_idle: Callable[[], Awaitable[None]]) -> None:
        handler = self._handler
        if handler is None:
            raise RuntimeError("本地渠道尚未启动")
        terminal = self._stdin.isatty()
        while True:
            self._choice_ready.clear()
            line = await self._terminal_line(wait_idle) if terminal else self._stdin.readline()
            if not line or line.strip() == "/exit":
                return
            await handler.on_message(InboundMessage(
                self.name, uuid4().hex, "local", "dm", Sender("local", "主人"),
                line.rstrip("\r\n"), local_cwd=self._cwd,
            ))
            if not terminal:
                await self._wait_for_input(wait_idle)
