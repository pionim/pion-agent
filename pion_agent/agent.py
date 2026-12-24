import asyncio
import base64
import hashlib
import json
import logging
import mimetypes
import os
import time
from collections.abc import Coroutine, Iterator, Sequence
from contextlib import aclosing, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, Protocol, TypeVar

from pion_agent.compaction import (
    SUMMARY_FAILED,
    SUMMARY_PREFIX,
    choose_cut,
    estimate_tokens,
    summarize,
)
from pion_agent.config import Config, chat_context_window
from pion_agent.errors import UserFacingError
from pion_agent.grants import skill_grant
from pion_agent.hooks import (
    HookBus,
    PostToolCall,
    PreToolCall,
    SessionStart,
    TurnEnd,
    TurnStart,
)
from pion_agent.i18n import localize_error, resolve_language, t
from pion_agent.identity import Role
from pion_agent.llm import (
    ChatModel,
    Completed,
    LLMError,
    ReasoningDelta,
    TextDelta,
    ToolCallStarted,
)
from pion_agent.memory import MemoryStore
from pion_agent.paths import Home
from pion_agent.prompt import build_system_prompt, refresh_browser_guidance
from pion_agent.skills import SkillLibrary
from pion_agent.store import Checkpoint, Session, Store, StoredMessage
from pion_agent.tools.registry import (
    MAX_RESULT_CHARS,
    ToolContext,
    ToolRegistry,
    available_toolsets,
    tool_result_ok,
    toolsets_for_turn,
)


@dataclass(frozen=True)
class TurnContext:
    conversation_key: str
    channel: str
    chat_id: str
    role: Role
    sender_name: str
    sender_id: str = ""
    chat_kind: Literal["dm", "group"] = "dm"
    mode: Literal["chat", "cron", "delegate", "kanban"] = "chat"
    toolsets: frozenset[str] | None = None
    local_cwd: str | None = None
    grant_chat: tuple[str, str] | None = None


class TurnSink(Protocol):
    async def on_text(self, delta: str) -> None: ...

    async def on_tool_start(self, call_id: str, name: str, arguments: str) -> None:
        pass

    async def on_tool_end(self, call_id: str, name: str, ok: bool, seconds: float) -> None:
        pass

    async def on_finish(self, *, note: str | None) -> None: ...


@dataclass(frozen=True)
class TurnResult:
    status: Literal["ok", "error", "cancelled"]
    text: str


_REASONING_INTERVAL = 10.0
_INTERRUPTED_RESULT = '{"error": "interrupted"}'
_OVERFLOW_MESSAGE = "对话内容超出了模型的上下文窗口，压缩后仍放不下。可以发送 /reset 开始新会话。"
_USAGE_KEY = "compaction_usage"
_MAX_COMPACTIONS = 3
_T = TypeVar("_T")


async def _until_cancelled(
    operation: Coroutine[Any, Any, _T], cancel: asyncio.Event,
) -> _T | None:
    worker = asyncio.create_task(operation)
    stop = asyncio.create_task(cancel.wait())
    try:
        await asyncio.wait((worker, stop), return_when=asyncio.FIRST_COMPLETED)
        if worker.done():
            return worker.result()
        return None
    finally:
        stop.cancel()
        worker.cancel()
        await asyncio.gather(worker, stop, return_exceptions=True)


def _expand_image(block: dict, *, recent: bool) -> dict:
    path = Path(block["path"])
    try:
        if path.is_symlink() or not path.is_file():
            raise FileNotFoundError
        if recent:
            content = path.read_bytes()
            mime = mimetypes.guess_type(path.name)[0] or ""
            if not mime.startswith("image/"):
                if content.startswith(b"\xff\xd8"):
                    mime = "image/jpeg"
                elif content.startswith((b"GIF87a", b"GIF89a")):
                    mime = "image/gif"
                elif content.startswith(b"RIFF") and content[8:12] == b"WEBP":
                    mime = "image/webp"
                else:
                    mime = "image/png"
            data = base64.b64encode(content).decode("ascii")
            return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}}
    except OSError:
        return {"type": "text", "text": f"[图片已不在：{path}]"}
    return {"type": "text", "text": f"[图片：{path}]"}


def _turn_boundary(reason: str) -> dict:
    return {
        "role": "assistant",
        "content": f"【上一轮请求{reason}，该轮已结束。仅在用户明确要求继续时恢复。】",
    }


def _with_turn_boundaries(history: list[dict]) -> list[dict]:
    # 只封闭已经遇到下一条用户消息的旧轮次，保留当前轮及其工具消息。
    messages = []
    awaiting_reply = False
    for message in history:
        if message["role"] == "user":
            if awaiting_reply:
                messages.append(_turn_boundary("未完成"))
            awaiting_reply = True
        elif message["role"] == "assistant" and not message.get("tool_calls"):
            awaiting_reply = False
        messages.append(message)
    return messages


def _model_messages(
    session: Session, history: list[dict], checkpoint: Checkpoint | None,
) -> list[dict]:
    messages = [{"role": "system", "content": session.system_prompt}]
    if checkpoint is not None:
        # 放在历史之前，紧随其后的用户消息会并入同一条，避免连续两条用户消息。
        messages.append({"role": "user", "content": SUMMARY_PREFIX + checkpoint.summary})
    history = _with_turn_boundaries(history)
    image_messages = [
        index for index, message in enumerate(history)
        if message["role"] == "user" and isinstance(message["content"], list)
        and any(block["type"] == "image_path" for block in message["content"])
    ]
    recent = set(image_messages[-4:])
    for index, message in enumerate(history):
        if message["role"] == "user" and isinstance(message["content"], list):
            message = {**message, "content": [
                _expand_image(block, recent=index in recent)
                if block["type"] == "image_path" else block
                for block in message["content"]
            ]}
        if (
            message["role"] == messages[-1]["role"] == "user"
            and isinstance(message["content"], str)
            and isinstance(messages[-1]["content"], str)
        ):
            content = messages[-1]["content"] + "\n\n" + message["content"]
            messages[-1] = {"role": "user", "content": content}
        else:
            messages.append(message)
    return messages


@dataclass(frozen=True)
class _SummaryInput:
    checkpoint: Checkpoint | None
    messages: list[dict]
    key: bytes

    @classmethod
    def from_history(
        cls, checkpoint: Checkpoint | None, history: list[StoredMessage], cut: int,
        config: Config,
    ) -> "_SummaryInput":
        # 切点后的第一条消息用于识别恰好在切点前结束的旧轮次。
        messages = _with_turn_boundaries([item.message for item in history[:cut + 1]])[:-1]
        content = json.dumps(
            [config.compression_threshold, config.compression_tail_ratio,
             [(item.id, item.message) for item in history[:cut]], messages],
            sort_keys=True,
        )
        return cls(checkpoint, messages, hashlib.sha256(content.encode()).digest())

    async def summarize(self, model: ChatModel) -> str:
        return await summarize(
            model, self.checkpoint.summary if self.checkpoint else None, self.messages,
        )


@dataclass
class _TurnSettings:
    secrets: dict[str, str] = field(repr=False)
    model: ChatModel
    summarizer: ChatModel
    context_window: int
    idle: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    _active: int = field(default=0, init=False)
    preparation: asyncio.Task[None] | None = field(default=None, init=False)
    prepared: dict[int, tuple[Checkpoint | None, bytes, str]] = field(
        default_factory=dict, init=False, repr=False,
    )

    async def wait_idle(self) -> bool:
        while True:
            await self.idle.wait()
            task = self.preparation
            if task is None or task.done():
                return True
            await asyncio.wait({task})

    def __post_init__(self) -> None:
        self.idle.set()

    @contextmanager
    def use(self) -> Iterator[None]:
        self._active += 1
        self.idle.clear()
        try:
            yield
        finally:
            self._active -= 1
            if not self._active:
                self.idle.set()


class Agent:
    def __init__(
        self,
        home: Home,
        config: Config,
        store: Store,
        model: ChatModel,
        *,
        registry: ToolRegistry | None = None,
        secrets: dict[str, str] | None = None,
        services: dict[str, Any] | None = None,
        summarizer: ChatModel | None = None,
    ):
        self._registry = registry
        self._services = services if services is not None else {}
        self._home = home
        self._store = store
        self._preparations: set[asyncio.Task[None]] = set()
        self._preparation_stopped = False
        self.reconfigure(config, secrets if secrets is not None else {}, model, summarizer)

    def reconfigure(
        self, config: Config, secrets: dict[str, str], model: ChatModel,
        summarizer: ChatModel | None,
    ) -> None:
        # 压缩预算始终按主用对话模型计算。
        self._config = config
        self._settings = _TurnSettings(
            secrets, model, model if summarizer is None else summarizer,
            chat_context_window(config),
        )

    def when_models_idle(self) -> Coroutine[Any, Any, bool]:
        # 捕获当前这批客户端的空闲事件，后续重载不会改变等待对象。
        return self._settings.wait_idle()

    def stop_preparing(self) -> None:
        self._preparation_stopped = True
        for task in self._preparations:
            task.cancel()

    def _new_session(self, ctx: TurnContext) -> Session:
        config, secrets = self._config, self._settings.secrets
        allowed = skill_grant(ctx, config)
        toolsets = set()
        if self._registry is not None:
            tool_ctx = ToolContext(
                ctx, 0, self._home, config, secrets, asyncio.Event(), self._services,
            )
            toolsets = available_toolsets(tool_ctx, self._registry)
        memory = None
        if ctx.chat_kind == "dm" and "memory" in toolsets and ctx.role is Role.OWNER:
            try:
                memory_store = self._services.get("memory")
                if memory_store is None:
                    memory_store = MemoryStore(
                        self._home,
                        memory_char_limit=config.memory_char_limit,
                        user_char_limit=config.user_char_limit,
                    )
                memory = memory_store.snapshot()
            except Exception:  # noqa: BLE001 - 可注入的快照服务失败时仍需创建会话。
                logging.getLogger(__name__).warning("无法读取会话的记忆快照")

        skills = []
        if "skills" in toolsets:
            try:
                library = self._services.get("skills")
                if library is None:
                    library = SkillLibrary(
                        self._home.skills_dir, env=os.environ | secrets, toolsets=toolsets,
                    )
                else:
                    library = library.with_toolsets(toolsets)
                skills, broken = library.with_allowed(None).scan()
                if allowed is not None:
                    skills = [skill for skill in skills if skill.name in allowed]
                if any(item.directory == library.root for item in broken):
                    logging.getLogger(__name__).warning("无法扫描会话的技能目录")
            except Exception:  # noqa: BLE001 - 技能索引是可选的会话内容。
                skills = []
                logging.getLogger(__name__).warning("无法扫描会话的技能目录")
        prompt = build_system_prompt(
            self._home, channel=ctx.channel, role=ctx.role, toolsets=toolsets,
            memory=memory, skills=skills, mode=ctx.mode,
        )
        session = self._store.new_session(ctx.conversation_key, prompt, role=ctx.role.value)
        if allowed is not None:
            self._store.set_session_data(session.id, "skill_grant", sorted(allowed))
        return session

    def reset(self, ctx: TurnContext) -> None:
        self._new_session(ctx)

    async def reset_with_hooks(self, ctx: TurnContext) -> None:
        session = self._new_session(ctx)
        if (hooks := self.hooks) is not None:
            await hooks.emit("session_start", SessionStart(ctx, session.id))

    @property
    def hooks(self) -> HookBus | None:
        return self._services.get("hooks")

    async def _read_stream(
        self,
        model: ChatModel,
        show_reasoning: bool,
        messages: list[dict],
        sink: TurnSink,
        cancel: asyncio.Event,
        partial: list[str],
        tools: list[dict] | None,
        previous_text: bool,
    ) -> Completed | None:
        if cancel.is_set():
            return None
        options = {} if tools is None else {"tools": tools}
        progress = getattr(sink, "on_reasoning", None) if not show_reasoning else None
        clock = asyncio.get_running_loop().time
        started = None
        next_update = 0.0
        response_started = False
        pending = None
        async with aclosing(model.stream(messages, **options)) as stream:
            try:
                while not cancel.is_set():
                    if started is None or response_started:
                        event = await anext(stream, None)
                    else:
                        pending = asyncio.create_task(anext(stream, None))
                        while not pending.done():
                            await asyncio.wait({pending}, timeout=max(0, next_update - clock()))
                            if not pending.done():
                                await progress(int(clock() - started))
                                next_update = clock() + _REASONING_INTERVAL
                        event = pending.result()
                        pending = None
                    if cancel.is_set():
                        return None
                    if event is None:
                        break
                    if isinstance(event, TextDelta):
                        response_started = True
                        if previous_text and not partial:
                            await sink.on_text("\n\n")
                        partial.append(event.text)
                        await sink.on_text(event.text)
                    elif isinstance(event, ToolCallStarted):
                        response_started = True
                    elif isinstance(event, ReasoningDelta):
                        if show_reasoning:
                            await sink.on_text(event.text)
                        elif progress is not None and not response_started:
                            now = clock()
                            if started is None:
                                started = now
                            if now >= next_update:
                                await progress(int(now - started))
                                next_update = clock() + _REASONING_INTERVAL
                    elif isinstance(event, Completed):
                        return event
            finally:
                if pending is not None:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
        if cancel.is_set():
            return None
        raise LLMError(False, "模型服务返回了无效的回复")

    def _context(
        self, session_id: int,
    ) -> tuple[Checkpoint | None, list[StoredMessage]]:
        checkpoint = self._store.latest_checkpoint(session_id)
        after_id = checkpoint.upto_message_id if checkpoint else 0
        return checkpoint, self._store.stored_messages(session_id, after_id=after_id)

    async def _compact(
        self,
        settings: _TurnSettings,
        config: Config,
        session: Session,
        checkpoint: Checkpoint | None,
        history: list[StoredMessage],
        cancel: asyncio.Event | None = None,
    ) -> int:
        cut = choose_cut(
            [item.message for item in history],
            tail_budget=int(config.compression_tail_ratio * settings.context_window),
        )
        if not cut:
            return 0
        summary = None
        if config.compression_enabled and config.compression_prepare:
            prepared = settings.prepared.pop(session.id, None)
            if prepared is not None:
                source = _SummaryInput.from_history(checkpoint, history, cut, config)
                if prepared[:2] == (checkpoint, source.key):
                    summary = prepared[2]
        if summary is None:
            messages = _with_turn_boundaries([item.message for item in history[:cut + 1]])[:-1]
            summary = await summarize(
                settings.summarizer, checkpoint.summary if checkpoint else None, messages,
            )
        if cancel is not None and cancel.is_set():
            return 0
        if self._store.latest_checkpoint(session.id) != checkpoint:
            return 0
        self._store.add_checkpoint(session.id, history[cut - 1].id, summary)
        return cut

    async def compact(self, ctx: TurnContext, *, cancel: asyncio.Event | None = None) -> str:
        lang = resolve_language(self._config.language)
        session = self._store.current_session(ctx.conversation_key)
        if session is None or session.role != ctx.role.value:
            return t(lang, "chat.no_conversation")
        settings = self._settings
        with settings.use():
            operation = self._compact(
                settings, self._config, session, *self._context(session.id), cancel,
            )
            count = await operation if cancel is None else await _until_cancelled(operation, cancel)
        return t(lang, "chat.compacted", count=count) if count else t(lang, "chat.nothing_to_compact")

    def _save_usage(
        self, session_id: int, checkpoint: Checkpoint | None, covered_count: int,
        completed: Completed,
    ) -> None:
        usage = completed.usage or {}
        prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
        value = None
        if isinstance(prompt, int) and isinstance(completion, int):
            value = [checkpoint.id if checkpoint else None, covered_count, prompt + completion]
        self._store.set_session_data(session_id, _USAGE_KEY, value)

    def _estimate_context(
        self, session_id: int, checkpoint: Checkpoint | None, history: list[StoredMessage],
        messages: list[dict],
    ) -> int:
        usage = self._store.get_session_data(session_id, _USAGE_KEY)
        if usage is not None:
            checkpoint_id, covered_count, tokens = usage
            if checkpoint_id == (checkpoint.id if checkpoint else None):
                return tokens + estimate_tokens([item.message for item in history[covered_count:]])
        return estimate_tokens(messages)

    async def _run_tool_batch(
        self,
        registry: ToolRegistry,
        tool_ctx: ToolContext,
        allowed: frozenset[str],
        message: dict,
        sink: TurnSink,
    ) -> list[dict]:
        calls = message["tool_calls"]
        results = [
            {"role": "tool", "tool_call_id": call["id"], "content": _INTERRUPTED_RESULT}
            for call in calls
        ]
        # 兼容只实现了 on_tool_start / on_tool_result 的渠道。
        on_start = getattr(sink, "on_tool_start", None)
        on_result = getattr(sink, "on_tool_result", None)
        on_end = getattr(sink, "on_tool_end", None)
        hooks = tool_ctx.services.get("hooks")

        async def execute(call: dict, result: dict) -> None:
            if tool_ctx.cancel.is_set():
                return
            name = call["function"]["name"]
            arguments = call["function"]["arguments"]
            if on_start is not None:
                await on_start(call["id"], name, arguments)
            started = time.monotonic()
            if not tool_ctx.cancel.is_set():
                denied = None
                if hooks is not None:
                    denied = await hooks.check_tool(PreToolCall(
                        tool_ctx.turn, tool_ctx.session_id, call["id"], name, arguments,
                    ))
                if denied is not None:
                    content = json.dumps(
                        {"error": f"Blocked by hook: {denied.reason}"}, ensure_ascii=False,
                    )
                    if len(content) > MAX_RESULT_CHARS:
                        content = (
                            content[:MAX_RESULT_CHARS]
                            + f"\n[result truncated: {len(content)} chars total]"
                        )
                    result["content"] = content
                elif not tool_ctx.cancel.is_set():
                    call_ctx = replace(tool_ctx)
                    content = await registry.dispatch(name, arguments, call_ctx, allowed)
                    # 保留已经尝试投递的回执，停止边界仍由整轮写入。
                    if call_ctx.delivery_attempted:
                        result["content"] = content
                        if tool_ctx.cancel.is_set():
                            return
                    # 看板汇报工具在返回结果前会主动结束本轮。
                    elif tool_ctx.turn.mode == "kanban" or not tool_ctx.cancel.is_set():
                        result["content"] = content
            if on_result is not None:
                await on_result(call["id"], result["content"])
            if on_end is not None or hooks is not None:
                ok = tool_result_ok(result["content"])
                seconds = time.monotonic() - started
                if hooks is not None:
                    await hooks.emit("post_tool_call", PostToolCall(
                        tool_ctx.turn, tool_ctx.session_id, call["id"], name, arguments,
                        result["content"], ok, seconds,
                    ))
                if on_end is not None:
                    await on_end(call["id"], name, ok, seconds)

        batch = [message, *results]
        try:
            tools = [registry.get(call["function"]["name"]) for call in calls]
            if all(tool is not None and tool.read_only for tool in tools):
                async with asyncio.TaskGroup() as tasks:
                    for call, result in zip(calls, results, strict=True):
                        tasks.create_task(execute(call, result))
            else:
                for call, result in zip(calls, results, strict=True):
                    await execute(call, result)
        finally:
            self._store.append_messages(tool_ctx.session_id, batch)
        return batch

    def _prepare_compression(
        self, settings: _TurnSettings, config: Config, ctx: TurnContext,
    ) -> None:
        if self._preparation_stopped or settings is not self._settings:
            return
        if settings.preparation is not None and not settings.preparation.done():
            return

        try:
            session = self._store.current_session(ctx.conversation_key)
            if session is None or session.role != ctx.role.value:
                return
            checkpoint, history = self._context(session.id)
            cached = settings.prepared.get(session.id)
            # 同一检查点保留一次成功的预备，避免随预计切点前移反复请求。
            if cached is not None and cached[0] == checkpoint:
                return
            messages = _model_messages(session, [item.message for item in history], checkpoint)
            if self._estimate_context(session.id, checkpoint, history, messages) < (
                0.9 * config.compression_threshold * settings.context_window
            ):
                return
            # 用空的下一条用户消息预测切点，实际压缩时重新计算并校验。
            predicted = [*history, StoredMessage(0, {"role": "user", "content": ""}, 0)]
            cut = choose_cut(
                [item.message for item in predicted],
                tail_budget=int(config.compression_tail_ratio * settings.context_window),
            )
            if not cut:
                return
            source = _SummaryInput.from_history(checkpoint, predicted, cut, config)
        except Exception:
            logging.getLogger(__name__).debug("无法准备会话压缩", exc_info=True)
            return

        async def prepare() -> None:
            try:
                async with asyncio.timeout(30):
                    summary = await source.summarize(settings.summarizer)
                if summary != SUMMARY_FAILED:
                    settings.prepared.pop(session.id, None)
                    if len(settings.prepared) >= 32:
                        del settings.prepared[next(iter(settings.prepared))]
                    settings.prepared[session.id] = (checkpoint, source.key, summary)
            except Exception:
                logging.getLogger(__name__).debug("预备会话压缩失败", exc_info=True)

        task = asyncio.create_task(prepare())
        settings.preparation = task
        self._preparations.add(task)
        task.add_done_callback(self._preparations.discard)

    async def run_turn(
        self, ctx: TurnContext, user_text: str, sink: TurnSink, cancel: asyncio.Event,
        *, images: Sequence[Path] = (), max_iterations: int | None = None,
    ) -> TurnResult:
        settings, config = self._settings, self._config
        with settings.use():
            result = await self._run_turn(
                settings, config, ctx, user_text, sink, cancel,
                images=images, max_iterations=max_iterations,
            )
            if (
                ctx.mode == "chat" and result.status == "ok" and not cancel.is_set()
                and config.compression_enabled and config.compression_prepare
            ):
                self._prepare_compression(settings, config, ctx)
            return result

    async def _run_turn(
        self, settings: _TurnSettings, config: Config, ctx: TurnContext, user_text: str, sink: TurnSink,
        cancel: asyncio.Event, *, images: Sequence[Path], max_iterations: int | None,
    ) -> TurnResult:
        lang = resolve_language(config.language)
        note = t(lang, "chat.turn_failed")
        session = None
        turn_pending = False
        result = None
        hooks = self.hooks
        partial: list[str] = []
        output: list[str] = []
        registry = self._registry
        iteration_limit = config.max_iterations
        if max_iterations is not None:
            iteration_limit = min(iteration_limit, max_iterations)

        def streamed_text() -> str:
            return "\n\n".join(filter(None, [*output, "".join(partial)]))

        try:
            mcp = self._services.get("mcp")
            if mcp is not None and not cancel.is_set() and (pending := mcp.first_connection_tasks()):
                # asyncio.wait 被取消时，共享的首次连接等待仍可供其他轮使用。
                await _until_cancelled(asyncio.wait(pending), cancel)
            session = self._store.current_session(ctx.conversation_key)
            grant = skill_grant(ctx, config)
            grant_data = None if grant is None else sorted(grant)
            if (
                session is None or session.role != ctx.role.value
                or self._store.get_session_data(session.id, "skill_grant") != grant_data
            ):
                session = self._new_session(ctx)
                if hooks is not None:
                    await hooks.emit("session_start", SessionStart(ctx, session.id))
            content = user_text
            if images:
                content = [
                    {"type": "text", "text": user_text},
                    *({"type": "image_path", "path": str(path.absolute())} for path in images),
                ]
            self._store.append(session.id, {"role": "user", "content": content})
            turn_pending = True
            if hooks is not None:
                await hooks.emit("turn_start", TurnStart(ctx, session.id, user_text))
            checkpoint, history = self._context(session.id)
            messages = _model_messages(session, [item.message for item in history], checkpoint)
            compactions = 0

            async def compact_context() -> bool:
                nonlocal checkpoint, history, messages, compactions
                if not config.compression_enabled or compactions >= _MAX_COMPACTIONS:
                    return False
                count = await _until_cancelled(
                    self._compact(settings, config, session, checkpoint, history, cancel), cancel,
                )
                if not count:
                    return False
                compactions += 1
                checkpoint, history = self._context(session.id)
                messages = _model_messages(session, [item.message for item in history], checkpoint)
                return True

            tool_ctx = None
            allowed: frozenset[str] = frozenset()
            if registry is not None:
                allowed = toolsets_for_turn(ctx, config, registry)
                tool_config = config
                if ctx.local_cwd is not None and config.terminal_cwd is None:
                    tool_config = replace(config, terminal_cwd=ctx.local_cwd)
                tool_ctx = ToolContext(
                    ctx, session.id, self._home, tool_config, settings.secrets, cancel,
                    {**self._services, "registry": registry},
                )

            for _ in range(iteration_limit):
                if cancel.is_set():
                    break
                tools = (
                    registry.schemas(tool_ctx, allowed)
                    if registry is not None and tool_ctx is not None
                    else None
                )
                if (
                    config.compression_enabled
                    and compactions < _MAX_COMPACTIONS
                    and self._estimate_context(session.id, checkpoint, history, messages)
                    > config.compression_threshold * settings.context_window
                ):
                    await compact_context()
                    if cancel.is_set():
                        break

                async def read_response(tools: list[dict] | None) -> Completed | None:
                    if registry is not None:
                        browser_available = any(
                            registry.get(schema["function"]["name"]).toolset == "browser"
                            for schema in tools or ()
                        )
                        messages[0]["content"] = refresh_browser_guidance(
                            session.system_prompt, browser_available,
                        )
                    return await _until_cancelled(
                        self._read_stream(
                            settings.model, config.show_reasoning, messages, sink, cancel,
                            partial, tools, bool(output),
                        ),
                        cancel,
                    )

                try:
                    completed = await read_response(tools)
                except LLMError as error:
                    if not error.context_overflow:
                        raise
                    compacted = await compact_context()
                    if cancel.is_set():
                        break
                    if not compacted:
                        raise UserFacingError(_OVERFLOW_MESSAGE) from None
                    try:
                        completed = await read_response(tools)
                    except LLMError as retry_error:
                        if not retry_error.context_overflow:
                            raise
                        raise UserFacingError(_OVERFLOW_MESSAGE) from None
                if completed is None:
                    break

                message = completed.message
                covered_count = len(history) + 1
                if partial:
                    output.append("".join(partial))
                    partial.clear()
                if registry is not None and tool_ctx is not None and message.get("tool_calls"):
                    messages.extend(await self._run_tool_batch(
                        registry, tool_ctx, allowed, message, sink
                    ))
                    if config.compression_enabled:
                        self._save_usage(session.id, checkpoint, covered_count, completed)
                        history.extend(self._store.stored_messages(
                            session.id, after_id=history[-1].id,
                        ))
                    continue

                message.pop("tool_calls", None)
                self._store.append(session.id, message)
                turn_pending = False
                if config.compression_enabled:
                    self._save_usage(session.id, checkpoint, covered_count, completed)
                text = message["content"]
                if not output and not text:
                    await sink.on_text("（模型没有返回内容）")
                note = None
                result = TurnResult("ok", "\n\n".join(output) if registry is not None else text)
                return result

            if cancel.is_set():
                note = t(lang, "chat.interrupted")
                result = TurnResult("cancelled", streamed_text())
            else:
                note = t(lang, "chat.iteration_limit", limit=iteration_limit)
                result = TurnResult("error", "\n\n".join(output))
            return result
        except LLMError as error:
            note = t(lang, "chat.turn_error", error=localize_error(lang, error.user_message))
            result = TurnResult("error", streamed_text())
            return result
        except UserFacingError as error:
            note = t(lang, "chat.turn_error", error=localize_error(lang, error))
            result = TurnResult("error", streamed_text())
            return result
        except asyncio.CancelledError:
            note = t(lang, "chat.interrupted")
            result = TurnResult("cancelled", streamed_text())
            raise
        finally:
            try:
                if session is not None and turn_pending:
                    interrupted = result is not None and result.status == "cancelled"
                    boundary = _turn_boundary("已中断" if interrupted else "未完成")
                    if partial:
                        boundary["content"] = "".join(partial) + "\n\n" + boundary["content"]
                    self._store.append(session.id, boundary)
                if session is not None and hooks is not None:
                    ended = result if result is not None else TurnResult("error", streamed_text())
                    await hooks.emit("turn_end", TurnEnd(ctx, session.id, ended.status, ended.text))
            finally:
                await sink.on_finish(note=note)
