from __future__ import annotations

import asyncio
import inspect
import re
from collections import deque
from collections.abc import Callable, Iterable
from contextvars import copy_context
from dataclasses import dataclass, replace
from threading import Thread
from types import CoroutineType
from typing import TYPE_CHECKING

from pion_agent.apikeys import redact_credentials, redactable_values

if TYPE_CHECKING:
    from pion_agent.agent import TurnContext

HOOK_POINTS = ("session_start", "turn_start", "turn_end", "pre_tool_call", "post_tool_call", "pre_send")


@dataclass(frozen=True)
class SessionStart:
    turn: TurnContext
    session_id: int


@dataclass(frozen=True)
class TurnStart:
    turn: TurnContext
    session_id: int
    text: str


@dataclass(frozen=True)
class TurnEnd:
    turn: TurnContext
    session_id: int
    status: str
    text: str


@dataclass(frozen=True)
class PreToolCall:
    turn: TurnContext
    session_id: int
    call_id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class PostToolCall:
    turn: TurnContext
    session_id: int
    call_id: str
    name: str
    arguments: str
    result: str
    ok: bool
    seconds: float


@dataclass(frozen=True)
class PreSend:
    channel: str
    chat_id: str
    text: str


@dataclass(frozen=True)
class Deny:
    reason: str


DROP = object()


@dataclass(eq=False)
class _Registration:
    handler: Callable
    source: str


async def _run_sync(handler: Callable, event):
    # 同步处理器超时后无法强制停止。守护线程也不会拖住事件循环关闭。
    loop = asyncio.get_running_loop()
    result = loop.create_future()
    context = copy_context()

    def publish(value, failure):
        if result.done():
            if type(value) is CoroutineType:
                value.close()
        else:
            result.set_result((value, failure))

    def run():
        try:
            value = context.run(handler, event)
        except BaseException as error:  # noqa: BLE001 — 扩展异常不可越过线程边界。
            value, failure = None, type(error).__name__
        else:
            failure = None
        try:
            loop.call_soon_threadsafe(publish, value, failure)
        except RuntimeError:  # 线程可能在事件循环关闭后才返回。
            if type(value) is CoroutineType:
                value.close()

    Thread(target=run, daemon=True, name="pion-hook").start()
    return await result


async def _invoke(handler: Callable, event):
    try:
        if inspect.iscoroutinefunction(handler):
            return await handler(event), None
        value, failure = await _run_sync(handler, event)
        if type(value) is CoroutineType:
            value = await value
        return value, failure
    except BaseException as error:  # noqa: BLE001 — 扩展异常与主流程隔离。
        return None, type(error).__name__


class HookBus:
    def __init__(self, *, timeout: float = 5.0):
        self._timeout = timeout
        self._redaction: re.Pattern[str] | None = None
        self._handlers: dict[str, list[_Registration]] = {point: [] for point in HOOK_POINTS}
        self._failures: deque[tuple[str, str, str]] = deque(maxlen=50)

    def _configure(self, timeout: float, secrets: Iterable[str]) -> None:
        self._timeout = timeout
        values = sorted(redactable_values(secrets), key=len, reverse=True)
        self._redaction = re.compile("|".join(map(re.escape, values))) if values else None

    def _redact(self, text: str) -> str:
        text = redact_credentials(text)
        return self._redaction.sub("***", text) if self._redaction is not None else text

    def register(self, point: str, handler, *, source: str) -> Callable[[], None]:
        if point not in self._handlers:
            raise ValueError("未知的钩子点")
        handlers = self._handlers[point]
        registration = _Registration(handler, source)
        handlers.append(registration)

        def unregister() -> None:
            if registration in handlers:
                handlers.remove(registration)

        return unregister

    async def _call(self, point: str, registration: _Registration, event):
        task = asyncio.create_task(_invoke(registration.handler, event))
        try:
            done, _ = await asyncio.wait((task,), timeout=self._timeout)
            if done:
                value, failure = task.result()
                if failure is None:
                    return value
                detail = f"{failure}：钩子执行失败"
            else:
                detail = "TimeoutError：钩子执行超时"
            self._failures.append((
                self._redact(registration.source), point, self._redact(detail),
            ))
        finally:
            if not task.done():
                task.cancel()
        return None

    async def emit(self, point: str, event) -> None:
        for registration in tuple(self._handlers[point]):
            await self._call(point, registration, event)

    async def check_tool(self, event: PreToolCall) -> Deny | None:
        for registration in tuple(self._handlers["pre_tool_call"]):
            value = await self._call("pre_tool_call", registration, event)
            if type(value) is Deny and issubclass(type(value.reason), str):
                return Deny(self._redact(value.reason))
        return None

    async def filter_send(self, event: PreSend) -> str | None:
        for registration in tuple(self._handlers["pre_send"]):
            value = await self._call("pre_send", registration, event)
            if value is DROP:
                return None
            if issubclass(type(value), str):
                text = str.__str__(value)
                if not text:
                    return None
                event = replace(event, text=text)
        return event.text

    def failures(self) -> list[tuple[str, str, str]]:
        return list(self._failures)
