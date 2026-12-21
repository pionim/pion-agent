import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx

from pion_agent.config import ModelInfo, ResolvedModel

if TYPE_CHECKING:
    from openai import APIError, APIStatusError


_logger = logging.getLogger(__name__)


usage_reporter: ContextVar[Callable[[dict], None] | None] = ContextVar(
    "usage_reporter", default=None,
)


@dataclass(frozen=True)
class TextDelta:
    text: str


@dataclass(frozen=True)
class ReasoningDelta:
    text: str


@dataclass(frozen=True)
class ToolCallStarted:
    index: int
    name: str


@dataclass(frozen=True)
class Completed:
    message: dict
    usage: dict | None
    finish_reason: str | None = None


class LLMError(Exception):
    def __init__(self, retryable: bool, user_message: str, context_overflow: bool = False):
        super().__init__(user_message)
        self.retryable = retryable
        self.user_message = user_message
        self.context_overflow = context_overflow


def _is_context_overflow(error: "APIStatusError") -> bool:
    if error.status_code not in (400, 413):
        return False
    if error.code == "context_length_exceeded":
        return True
    body = error.body
    if isinstance(body, dict):
        body = body.get("error", body)
        if isinstance(body, dict):
            if body.get("code") == "context_length_exceeded":
                return True
            body = body.get("message")
    message = body.casefold() if isinstance(body, str) else ""
    return any(term in message for term in (
        "context length", "maximum context", "context window",
        "too many tokens", "prompt is too long",
    ))


def _rejects_stream_usage(error: "APIStatusError") -> bool:
    if error.status_code not in (400, 422):
        return False
    if error.param in (
        "stream_options", "stream_options.include_usage", "include_usage",
    ) and error.code in ("unsupported_parameter", "unknown_parameter"):
        return True
    # 兼容纯文本错误及校验错误。这里只判断错误正文，避免使用含请求地址的异常文本。
    body = str(error.body).casefold()
    return ("stream_options" in body or "include_usage" in body) and any(
        marker in body for marker in (
            "unknown parameter", "unrecognized", "unsupported", "not supported",
            "does not support", "extra_forbidden", "extra inputs", "unexpected",
        )
    )


def _model_error(
    model: ResolvedModel, error: "APIError | httpx.HTTPError | ValueError", emitted: bool
) -> LLMError:
    from openai import APIConnectionError, APIStatusError, APITimeoutError

    provider = model.provider.name
    retryable = False
    context_overflow = isinstance(error, APIStatusError) and _is_context_overflow(error)
    if isinstance(error, (APITimeoutError, httpx.TimeoutException)):
        message = f"模型回复超时（{provider}）"
        retryable = not emitted
    elif emitted and isinstance(
        error.__cause__ if isinstance(error, APIConnectionError) else error,
        (httpx.RemoteProtocolError, httpx.ReadError),
    ):
        message = f"模型回复中途中断：对端断开（{provider}）"
    elif emitted:
        message = f"模型回复中途中断（{provider}）"
    elif isinstance(error, APIStatusError):
        status = error.status_code
        retryable = status == 429 or 500 <= status < 600
        if status in (401, 403):
            message = f"模型服务拒绝了密钥（{provider}）"
        elif status == 404:
            message = f"模型不存在：{model.model}（{provider}）"
        elif status == 429:
            message = f"模型服务限流（{provider}）"
        elif retryable:
            message = f"模型服务出错（{provider}，HTTP {status}）"
        else:
            message = f"模型请求失败（{provider}，HTTP {status}）"
    elif isinstance(error, (APIConnectionError, httpx.TransportError)):
        message = f"连不上模型服务（{provider}）"
        retryable = True
    else:
        message = f"模型服务返回了无效的回复（{provider}）"

    # 服务商和模型名来自配置，也可能误填了密钥。
    if model.api_key:
        message = message.replace(model.api_key, "***")
    return LLMError(retryable, message, context_overflow=context_overflow)


class ChatModel:
    def __init__(
        self,
        models: list[ResolvedModel],
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._sleep = sleep
        self._clients = []
        self._without_stream_usage: set[int] = set()
        if not models:
            return
        from openai import AsyncOpenAI

        self._clients = [
            (
                model,
                AsyncOpenAI(
                    base_url=model.provider.base_url,
                    api_key=model.api_key,
                    max_retries=0,
                    timeout=httpx.Timeout(600.0, connect=5.0, read=model.provider.read_timeout),
                    http_client=httpx.AsyncClient(trust_env=False, follow_redirects=False),
                ),
            )
            for model in models
        ]

    @property
    def context_window(self) -> int:
        if self._clients:
            return self._clients[0][0].info.context_window
        return ModelInfo().context_window

    async def stream(
        self,
        messages: list[dict],
        *,
        tools: list[dict] | None = None,
        retry: bool = True,
    ) -> AsyncIterator[TextDelta | ReasoningDelta | ToolCallStarted | Completed]:
        last_error = LLMError(False, "还没有配置对话模型，请运行 pion-agent setup")
        if not self._clients:
            raise last_error from None
        from openai import APIError, APIStatusError

        delays = (1, 2, 4, None) if retry else (None,)
        tool_options = {"tools": tools} if tools else {}
        report_usage = usage_reporter.get()
        for index, (model, client) in enumerate(self._clients):
            options = {"model": model.model, "messages": messages, "stream": True, **tool_options}
            for delay in delays:
                text = []
                reasoning = []
                usage = None
                calls: dict[int, dict] = {}
                finish_reason = None
                emitted = False
                reasoning_started = None
                reasoning_ended = None
                missing_finish = False
                try:
                    if index in self._without_stream_usage:
                        response = await client.chat.completions.create(**options)
                    else:
                        try:
                            response = await client.chat.completions.create(
                                **options, stream_options={"include_usage": True},
                            )
                        except APIStatusError as error:
                            if not _rejects_stream_usage(error):
                                raise
                            self._without_stream_usage.add(index)
                            response = await client.chat.completions.create(**options)
                    async with response:
                        async for chunk in response:
                            if chunk.usage is not None:
                                usage = chunk.usage.model_dump(exclude_none=True)
                            if not chunk.choices:
                                continue
                            choice = chunk.choices[0]
                            if choice.finish_reason is not None:
                                finish_reason = choice.finish_reason
                            delta = choice.delta
                            thought = getattr(delta, "reasoning_content", None)
                            if thought:
                                if reasoning_started is None:
                                    reasoning_started = time.monotonic()
                                reasoning.append(thought)
                                emitted = True
                                yield ReasoningDelta(thought)
                            if delta.content:
                                if reasoning_ended is None:
                                    reasoning_ended = time.monotonic()
                                text.append(delta.content)
                                emitted = True
                                yield TextDelta(delta.content)
                            for fragment in delta.tool_calls or ():
                                call = calls.setdefault(
                                    fragment.index,
                                    {
                                        "id": "",
                                        "type": "function",
                                        "function": {"name": "", "arguments": ""},
                                    },
                                )
                                call["id"] += fragment.id or ""
                                if fragment.function is None:
                                    continue
                                function = call["function"]
                                name = fragment.function.name or ""
                                first_name = bool(name and not function["name"])
                                function["name"] += name
                                function["arguments"] += (
                                    fragment.function.arguments or ""
                                )
                                if first_name:
                                    if reasoning_ended is None:
                                        reasoning_ended = time.monotonic()
                                    emitted = True
                                    yield ToolCallStarted(fragment.index, name)

                    # SDK 会消费 [DONE]，单凭迭代结束无法区分正常收尾与提前 EOF。
                    if finish_reason is None:
                        missing_finish = True
                        raise httpx.RemoteProtocolError("缺少流式结束分片")
                except (APIError, httpx.HTTPError, ValueError) as error:
                    if emitted:
                        elapsed = (
                            max(0.0, (reasoning_ended or time.monotonic()) - reasoning_started)
                            if reasoning_started is not None else 0.0
                        )
                        cause = error.__cause__
                        # 异常正文与请求对象可能包含凭据，只记录结构化诊断字段。
                        _logger.warning(
                            "模型流中断 exception=%s cause=%s http_status=%s "
                            "missing_finish=%s reasoning_seconds=%.3f reasoning_chars=%d text_chars=%d",
                            type(error).__name__, type(cause).__name__ if cause else None,
                            error.status_code if isinstance(error, APIStatusError) else None,
                            missing_finish, elapsed, sum(map(len, reasoning)), sum(map(len, text)),
                        )
                    last_error = _model_error(model, error, emitted)
                else:
                    message = {"role": "assistant", "content": "".join(text)}
                    if reasoning:
                        message["reasoning_content"] = "".join(reasoning)
                    if calls:
                        message["tool_calls"] = [
                            calls[index] for index in sorted(calls)
                        ]
                    if usage is not None and report_usage is not None:
                        report_usage(usage)
                    yield Completed(message, usage, finish_reason)
                    return

                # 在 except 之外抛出，避免异常链携带 SDK 的原始响应。
                if emitted or last_error.context_overflow:
                    raise last_error from None
                if not last_error.retryable or delay is None:
                    break
                await self._sleep(delay)

        raise last_error from None

    async def aclose(self) -> None:
        await asyncio.gather(*(client.close() for _, client in self._clients))
