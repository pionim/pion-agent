import asyncio
import errno
import inspect
import logging
import os
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4
from weakref import WeakValueDictionary

from pion_agent.agent import Agent, TurnContext, _until_cancelled
from pion_agent.channels.base import (
    Attachment,
    AttachmentTooLarge,
    Channel,
    Command,
    InboundMessage,
    Interaction,
    StreamHandle,
    slash_command_name,
)
from pion_agent.channels.delivery import (
    DeliveryPart,
    DeliveryReceipt,
    PluginChannel,
    deliver_parts,
)
from pion_agent.cli import kanban_cmd
from pion_agent.config import Config, ResolvedModel, load_config, update_config
from pion_agent.errors import UserFacingError
from pion_agent.hooks import HookBus, PreSend
from pion_agent.i18n import Lang, localize_error, resolve_language, t
from pion_agent.identity import Identity, Role
from pion_agent.llm import usage_reporter
from pion_agent.media_models import (
    MediaError,
    media_model,
    save_outbox,
    synthesize,
    transcriber,
)
from pion_agent.paths import Home
from pion_agent.prompts_io import Answer, _PendingPrompt
from pion_agent.store import Store

if TYPE_CHECKING:
    from pion_agent.tools.terminal import ProcessTable

COMMANDS: tuple[Command, ...] = tuple(
    Command(name, t("zh", f"chat.help_{name}"))
    for name in ("start", "reset", "new", "stop", "compress", "model", "help")
)
_logger = logging.getLogger(__name__)
_COMMAND_TIMEOUT = 30.0
_MEDIA_NAMES = {"image": "图片", "file": "文件", "voice": "语音"}
_MAX_TRANSCRIPT_CHARS = 8000


def _speech_text(markdown: str) -> str:
    from markdown_it import MarkdownIt

    # 块级代码没有 inline token。链接保留可见文字，隐藏目的地址。
    blocks = []
    for token in MarkdownIt().enable("strikethrough").parse(markdown):
        if token.type == "inline":
            blocks.append("".join(
                child.content if child.type in {"text", "code_inline", "image"} else " "
                for child in token.children or ()
                if child.type in {"text", "code_inline", "image", "softbreak", "hardbreak"}
            ))
    return " ".join(" ".join(blocks).split())


@dataclass(frozen=True)
class _CommandEntry:
    command: Command
    handler: Callable | None = None
    owner_only: bool = False
    source: str | None = None


class CommandTable:
    def __init__(self):
        self._entries = {command.name: _CommandEntry(command) for command in COMMANDS}
        self._private_builtins = {
            "kanban": _CommandEntry(Command("kanban", "管理任务看板"), owner_only=True),
        }

    def register(self, name, description, handler, *, owner_only, source) -> None:
        if self.get(name) is not None:
            raise ValueError(f"命令名字重复：{name}")
        if type(description) is not str or not description.strip():
            raise ValueError(f"命令 {name} 缺少说明")
        if not inspect.iscoroutinefunction(handler) or type(owner_only) is not bool:
            raise ValueError(f"命令 {name} 需要异步处理函数和布尔值 owner_only")
        self._entries[name] = _CommandEntry(
            Command(name, f"{description}（插件：{source}）"), handler, owner_only, source,
        )

    def get(self, name):
        return self._entries.get(name) or self._private_builtins.get(name)

    def all(self, lang: Lang = "zh") -> list[Command]:
        return [
            Command(entry.command.name, t(lang, f"chat.help_{entry.command.name}"))
            if entry.handler is None else entry.command
            for entry in self._entries.values()
        ]

    def _unregister(self, name):
        self._entries.pop(name, None)


class _VoiceFailed(Exception):
    pass



def conversation_key(message) -> str:
    return f"{message.channel}:{message.chat_kind}:{message.chat_id}"


@dataclass
class _Chat:
    queue: deque[tuple[
        TurnContext, str | None, tuple[Attachment, ...], Callable[[dict], None] | None, bool,
    ]] = field(default_factory=deque)
    task: asyncio.Task[None] | None = None
    cancel: asyncio.Event | None = None
    sender_id: str | None = None

    def interrupt(self) -> bool:
        queued = bool(self.queue)
        self.queue.clear()
        if self.cancel is None:
            return queued
        self.cancel.set()
        return True


@dataclass
class _StreamSink:
    stream: StreamHandle
    channel: Channel
    chat_id: str
    hooks: HookBus | None = None
    buffered: list[str] = field(default_factory=list, init=False)
    delivered_text: str | None = field(default=None, init=False)

    async def on_reasoning(self, seconds: int) -> None:
        update = getattr(self.stream, "set_reasoning_status", None)
        if update is not None:
            try:
                await update(f"思考中…（{seconds} 秒）")
            except Exception:  # noqa: BLE001 — 状态更新失败时继续读取正文。
                _logger.warning("无法更新思考状态。")

    async def on_text(self, delta: str) -> None:
        if self.hooks is None:
            await self.stream.append(delta)
        else:
            self.buffered.append(delta)

    async def on_tool_start(self, call_id: str, name: str, arguments: str) -> None:
        try:
            await self.channel.send_typing(self.chat_id)
        except Exception as error:  # noqa: BLE001 — 进度提示失败不应中断工具。
            _logger.warning("无法发送工具进度（%s）。", type(error).__name__)
        on_start = getattr(self.stream, "on_tool_start", None)
        if on_start is not None:
            await on_start(call_id, name, arguments)

    async def on_tool_result(self, call_id: str, output: str) -> None:
        on_result = getattr(self.stream, "on_tool_result", None)
        if on_result is not None:
            await on_result(call_id, output)

    async def on_tool_end(self, call_id: str, name: str, ok: bool, seconds: float) -> None:
        on_end = getattr(self.stream, "on_tool_end", None)
        if on_end is not None:
            await on_end(call_id, name, ok, seconds)

    async def on_finish(self, *, note: str | None) -> None:
        # 队列等待本轮收尾。已生成的正文继续过滤，结束提示由 Agent 决定。
        if self.hooks is not None and self.buffered:
            text = "".join(self.buffered)
            filtered = await self.hooks.filter_send(PreSend(self.channel.name, self.chat_id, text))
            if filtered is not None:
                await self.stream.append(filtered)
                self.delivered_text = filtered
        await self.stream.finish(note=note)


class Gateway:
    def __init__(
        self, home: Home, config: Config, store: Store, identity: Identity,
        agent: Agent, channels: Sequence[Channel],
        always_owner_channels: frozenset[str] = frozenset(),
        *, processes: "ProcessTable | None" = None,
        reload: Callable[[], Awaitable[None]] | None = None,
        commands: CommandTable | None = None,
        secrets: Callable[[], dict[str, str]] = dict,
    ):
        self._home = home
        self._config = config
        self._store = store
        self._identity = identity
        self._always_owner_channels = always_owner_channels
        self._agent = agent
        self._hooks = agent.hooks
        self._processes = processes
        self._reload = reload
        self._secrets = secrets
        self._commands = commands if commands is not None else CommandTable()
        self._plugin_channels: frozenset[str] = frozenset()
        self.channel_start_failures: dict[str, str] = {}
        self._model_lock = asyncio.Lock()
        self._channels = {channel.name: channel for channel in channels}
        for channel in self._channels.values():
            channel.language = self.language
        self._pending_prompts: dict[str, _PendingPrompt] = {}
        self._chats: dict[str, _Chat] = {}
        self._owner_dm_senders: dict[tuple[str, str], str] = {}
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        # 自动语音比文字队列活得更久，沿用该轮取消事件作为投递凭据。
        self._speech_turns: dict[str, set[asyncio.Event]] = {}
        self._speech_tasks: set[asyncio.Task[None]] = set()
        self._stopping = False

    @property
    def language(self) -> Lang:
        return resolve_language(self._config.language)

    def reconfigure(self, config: Config) -> None:
        self._config = config
        for channel in self._channels.values():
            channel.language = self.language

    async def _set_commands(self, channel: Channel) -> None:
        menu = self._commands.all(self.language)
        try:
            await channel.set_commands(menu)
        except Exception as error:
            if len(menu) == len(COMMANDS):
                raise
            _logger.warning("渠道 %s 拒绝完整命令菜单（%s），重试内置命令。",
                            channel.name, type(error).__name__)
            await channel.set_commands([
                Command(command.name, t(self.language, f"chat.help_{command.name}"))
                for command in COMMANDS
            ])

    async def start(self, *, tolerate_channel_failures: bool = False) -> None:
        self._stopping = False
        self.channel_start_failures.clear()
        for name, channel in tuple(self._channels.items()):
            is_plugin = name in self._plugin_channels
            try:
                await self._set_commands(channel)
                await channel.start(self)
            except asyncio.CancelledError:
                raise
            except BaseException as error:
                if not is_plugin and (
                    not tolerate_channel_failures or name == "local" or not isinstance(error, Exception)
                ):
                    raise
                failure = type(error).__name__
                if not is_plugin:
                    if isinstance(error, UserFacingError):
                        failure = str(error)
                    elif isinstance(error, OSError) and error.errno == errno.EADDRINUSE:
                        failure = "监听端口已被占用"
                self.channel_start_failures[name] = failure
                _logger.warning("渠道 %s 启动失败（%s）。", name, type(error).__name__)
                self._channels.pop(name)
                try:
                    await channel.stop()
                except asyncio.CancelledError:
                    raise
                except BaseException as stop_error:  # noqa: BLE001 — 尽力清理部分启动的渠道。
                    _logger.warning("渠道 %s 清理失败（%s）。", name, type(stop_error).__name__)

    async def stop(self) -> None:
        self._stopping = True
        for prompt in self._pending_prompts.values():
            if prompt.is_open():
                prompt.result.set_result(Answer("cancelled"))
        for chat in self._chats.values():
            chat.interrupt()
        self._speech_turns.clear()
        speech_tasks = tuple(self._speech_tasks)
        for task in speech_tasks:
            task.cancel()
        try:
            await asyncio.gather(*speech_tasks, return_exceptions=True)
            await self.wait_idle()
        finally:
            try:
                if self._processes is not None:
                    await self._processes.shutdown()
            finally:
                results = await asyncio.gather(
                    *(channel.stop() for channel in self._channels.values()),
                    return_exceptions=True,
                )
        for result in results:
            if isinstance(result, BaseException):
                raise result

    def home_chat(self) -> tuple[str, str] | None:
        if self._config.home_chat is not None:
            return self._config.home_chat
        return next(
            ((owner.channel, owner.chat_id) for owner in self._identity.owners() if owner.chat_id),
            None,
        )

    async def wait_idle(self) -> None:
        while self._chats:
            tasks = [chat.task for chat in self._chats.values() if chat.task is not None]
            await asyncio.gather(*(asyncio.shield(task) for task in tasks))

    def drop_chat(self, channel: str, chat_kind: str, chat_id: str) -> None:
        key = f"{channel}:{chat_kind}:{chat_id}"
        self._speech_turns.pop(key, None)
        chat = self._chats.get(key)
        if chat is not None:
            chat.interrupt()

    def channel(self, name: str) -> Channel | None:
        return self._channels.get(name)

    def _owner_chat_sender(self, channel: str, chat_id: str) -> str | None:
        if not chat_id or self.channel(channel) is None:
            return None
        if (channel, chat_id) == ("local", "local"):
            return "local"
        if self._identity.group_approved(channel, chat_id):
            return None
        sender = self._owner_dm_senders.get((channel, chat_id))
        if sender is None:
            sender = next(
                (owner.user_id for owner in self._identity.owners()
                 if owner.channel == channel and owner.chat_id == chat_id),
                None,
            )
        if sender is not None and self.role_of(channel, sender) is Role.OWNER:
            return sender
        return None

    def is_owner_chat(self, channel: str, chat_id: str) -> bool:
        return self._owner_chat_sender(channel, chat_id) is not None

    async def wake(self, channel: str, chat_id: str, text: str) -> bool:
        adapter = self.channel(channel)
        sender = self._owner_chat_sender(channel, chat_id)
        if self._stopping or adapter is None or sender is None:
            return False
        ctx = TurnContext(f"{channel}:dm:{chat_id}", channel, chat_id, Role.OWNER,
                          "看板通知", sender_id=sender)
        await self._route_turn(adapter, ctx, f"[看板通知] {text}", "", handled_prompt=False,
                               attachments=(), sender_role=Role.OWNER, background=True)
        return True

    async def deliver(
        self, channel: str, chat_id: str, parts: tuple[DeliveryPart, ...],
    ) -> DeliveryReceipt:
        adapter = self.channel(channel)
        delivered = [False] * len(parts)
        if not isinstance(adapter, PluginChannel):
            return DeliveryReceipt(tuple(delivered))
        hooks = getattr(self, "_hooks", None)
        positions = []
        pending = []
        for index, part in enumerate(parts):
            if hooks is not None and part.kind == "text":
                text = await hooks.filter_send(PreSend(channel, chat_id, part.text))
                if text is None:
                    continue
                part = replace(part, text=text)
            positions.append(index)
            pending.append(part)
        receipt = await deliver_parts(adapter, chat_id, tuple(pending))
        for index, success in zip(positions, receipt.delivered, strict=True):
            delivered[index] = success
        return DeliveryReceipt(tuple(delivered))

    async def send_text(
        self, channel: str, chat_id: str, text: str, *, cancel: asyncio.Event | None = None,
    ) -> bool:
        adapter = self.channel(channel)
        if adapter is None:
            return False
        hooks = getattr(self, "_hooks", None)
        if hooks is not None:
            filtered = await hooks.filter_send(PreSend(channel, chat_id, text))
            if filtered is None:
                return False
            text = filtered
        if cancel is not None and cancel.is_set():
            return False
        await adapter.send_text(chat_id, text)
        return True

    def is_busy(self, conversation_key: str) -> bool:
        lock = self._locks.get(conversation_key)
        return conversation_key in self._chats or (lock is not None and lock.locked())

    def role_of(self, channel: str, user_id: str) -> Role:
        if channel == "local":
            return Role.OWNER
        adapter = self.channel(channel)
        if adapter is not None:
            role = adapter.role_of(user_id)
            if role is not None:
                return role
        if channel in self._always_owner_channels:
            return Role.OWNER
        return self._identity.role(channel, user_id)

    async def on_interaction(self, interaction: Interaction) -> None:
        channel = self.channel(interaction.channel)
        if channel is None or not interaction.data.startswith("p:"):
            return
        _, _, payload = interaction.data.partition(":")
        prompt_id, separator, value = payload.partition(":")
        prompt = self._pending_prompts.get(prompt_id)
        if (
            not separator or prompt is None or not prompt.is_open() or prompt.numbered
            or prompt.target != (interaction.channel, interaction.chat_id)
            or prompt.message_id != interaction.message_id
            or not any(option.data == value for option in prompt.options)
        ):
            text = t(self.language, "chat.expired")
        elif prompt.only_user is not None and prompt.only_user != interaction.sender.user_id:
            text = t(self.language, "chat.wrong_user")
        elif (
            prompt.owner_only
            and self.role_of(interaction.channel, interaction.sender.user_id) is not Role.OWNER
        ):
            text = t(self.language, "chat.owner_action")
        else:
            prompt.resolve(Answer("button", value))
            text = None
        await channel.answer_interaction(interaction.interaction_id, text)

    def _route_prompt_text(self, message: InboundMessage, role: Role, command: str) -> bool:
        cancelled = False
        for prompt in self._pending_prompts.values():
            if (
                prompt.target != (message.channel, message.chat_id) or not prompt.is_open()
                or (message.chat_kind == "group" and prompt.owner_only)
            ):
                continue
            if command in {"stop", "reset"}:
                if prompt.can_cancel(message.sender.user_id, is_owner=role is Role.OWNER):
                    prompt.resolve(Answer("cancelled"))
                    cancelled = True
            elif (
                not message.text.startswith("/") and prompt.message_id is not None
                and (not prompt.owner_only or role is Role.OWNER)
                and (prompt.only_user is None or prompt.only_user == message.sender.user_id)
            ):
                answer = prompt.text_answer(message.text)
                if answer is not None:
                    prompt.resolve(answer)
                    return True
        return cancelled

    async def on_message(self, message: InboundMessage) -> None:
        if self._stopping or not self._store.mark_event(message.channel, message.event_id):
            return
        is_group = message.chat_kind == "group"
        if is_group and not message.addressed:
            return
        channel = self._channels[message.channel]
        chat_id = message.chat_id
        sender = message.sender
        if is_group and not self._identity.group_approved(message.channel, chat_id):
            self.drop_chat(message.channel, message.chat_kind, chat_id)
            code = self._identity.request_group_code(message.channel, chat_id, message.chat_title)
            if code is not None:
                await self.send_text(
                    message.channel, chat_id,
                    t(self.language, "chat.group_pair", channel=message.channel, code=code),
                )
            return
        sender_role = self.role_of(message.channel, sender.user_id)
        role = Role.RESTRICTED if is_group else sender_role
        if role is Role.OWNER:
            self._owner_dm_senders[message.channel, chat_id] = sender.user_id
        if role is Role.UNKNOWN:
            code = self._identity.request_code(
                message.channel, sender.user_id, sender.display_name, chat_id,
            )
            if code is not None:
                await self.send_text(
                    message.channel, chat_id,
                    t(self.language, "chat.dm_pair", channel=message.channel, code=code),
                )
            return
        if message.attachments and role is Role.RESTRICTED and (
            any(attachment.kind != "voice" for attachment in message.attachments)
            or transcriber(self._config, self._secrets(), self._home) is None
        ):
            await self.send_text(message.channel, chat_id, t(self.language, "chat.restricted_text"))
            return
        if not message.attachments and message.kind != "text":
            await self.send_text(message.channel, chat_id, t(self.language, "chat.unsupported_media"))
            return

        key = conversation_key(message)
        ctx = TurnContext(
            key, message.channel, chat_id, role, sender.display_name, sender_id=sender.user_id,
            chat_kind=message.chat_kind,
            local_cwd=message.local_cwd if message.channel == "local" else None,
        )
        command = "" if message.attachments else slash_command_name(message.text)
        entry = self._commands.get(command)
        if command and entry is None:
            await self.send_text(
                message.channel, chat_id, t(self.language, "chat.unknown_command", command=command),
            )
            return
        if command == "new":
            command = "reset"
        if command == "kanban":
            if role is not Role.OWNER or message.chat_kind != "dm":
                result = t(self.language, "chat.owner_kanban")
            else:
                parts = message.text.split(maxsplit=1)
                _, result = await asyncio.to_thread(
                    kanban_cmd.run_line, self._home, parts[1] if len(parts) > 1 else "",
                    actor=f"主人@{message.channel}",
                    origin=(self._home.profile, message.channel, chat_id),
                )
                result = result.rstrip()
                if len(result) > 3500:
                    suffix = t(self.language, "chat.output_truncated")
                    result = result[:3500 - len(suffix)] + suffix
            await self.send_text(message.channel, chat_id, result)
            return
        handled_prompt = (
            not message.attachments and (not is_group or command not in {"stop", "reset"})
            and self._route_prompt_text(message, role, command)
        )
        if handled_prompt and not message.text.startswith("/"):
            return
        if entry is not None and entry.handler is not None:
            await self._run_plugin_command(entry, message.text, ctx, sender_role)
        elif command == "start":
            await self.send_text(
                message.channel, chat_id,
                t(self.language, "chat.welcome"),
            )
        elif command == "help":
            name = t(self.language, "chat.owner") if role is Role.OWNER else t(self.language, "chat.restricted")
            lines = [f"/{item.name} {item.description}" for item in self._commands.all(self.language)]
            await self.send_text(message.channel, chat_id, "\n".join([*lines, t(self.language, "chat.role", name=name)]))
        elif command == "model":
            if is_group:
                result = t(self.language, "chat.owner_dm_command")
            elif role is not Role.OWNER:
                result = t(self.language, "chat.owner_command")
            else:
                args = message.text.split(maxsplit=1)
                result = await self._model_command(args[1].strip() if len(args) == 2 else "")
            await self.send_text(message.channel, chat_id, result)
        else:
            lock = self._locks.get(key)
            if lock is None:
                lock = self._locks[key] = asyncio.Lock()
            async with lock:
                if not self._stopping:
                    if is_group and not self._identity.group_approved(message.channel, chat_id):
                        self.drop_chat(message.channel, message.chat_kind, chat_id)
                        return
                    if is_group and command in {"stop", "reset", "compress"}:
                        chat = self._chats.get(key)
                        own_turn = chat is not None and chat.sender_id == sender.user_id
                        if sender_role is not Role.OWNER and (command != "stop" or not own_turn):
                            await self.send_text(
                                message.channel, chat_id, t(self.language, "chat.owner_group_command"),
                            )
                            return
                        if command in {"stop", "reset"}:
                            handled_prompt = self._route_prompt_text(message, sender_role, command)
                    await self._route_turn(
                        channel, ctx, message.text, command, handled_prompt=handled_prompt,
                        attachments=message.attachments, sender_role=sender_role,
                    )

    async def _run_plugin_command(self, entry, text, turn, sender_role) -> None:
        from pion_agent.plugins.api import CommandContext

        if entry.owner_only and sender_role is not Role.OWNER:
            await self.send_text(turn.channel, turn.chat_id, t(self.language, "chat.owner_command"))
            return
        parts = text.split(maxsplit=1)
        args = parts[1].strip() if len(parts) == 2 else ""
        context = CommandContext(entry.command.name, args, turn, sender_role)

        async def invoke():
            try:
                reply = await entry.handler(context)
                if reply is not None and not isinstance(reply, str):
                    raise TypeError("命令返回值必须是字符串或 None")
                return reply, None
            except BaseException as error:  # noqa: BLE001 — 插件异常由网关处理。
                return None, type(error).__name__

        task = asyncio.create_task(invoke())
        try:
            done, _ = await asyncio.wait((task,), timeout=_COMMAND_TIMEOUT)
            reply, failure = task.result() if done else (None, "TimeoutError")
        finally:
            if not task.done():
                task.cancel()
        if failure is not None:
            _logger.warning("插件 %s 的命令 %s 执行失败（%s）。",
                            entry.source, entry.command.name, failure)
            reply = t(self.language, "chat.command_failed")
        if reply:
            await self.send_text(turn.channel, turn.chat_id, reply)

    async def _model_command(self, target: str) -> str:
        chat = self._config.chat
        current = t(self.language, "chat.model_unconfigured") if chat is None else f"{chat.provider}/{chat.model}"
        if target and self._reload is None:
            return t(self.language, "chat.model_read_only")

        async with self._model_lock:
            try:
                config = load_config(self._home) if target else self._config
                choices = {
                    f"{name}/{model}": {"provider": name, "model": model}
                    for name, provider in config.providers.items()
                    for model in provider.models
                }
                for ref in (config.chat, config.fallback):
                    if ref is not None:
                        choices.setdefault(
                            f"{ref.provider}/{ref.model}",
                            {"provider": ref.provider, "model": ref.model},
                        )
                options = "\n".join((t(self.language, "chat.model_options"), *(choices or (t(self.language, "chat.no_models"),))))
                if not target:
                    return t(self.language, "chat.model_current", current=current, options=options)
                if target not in choices:
                    return t(self.language, "chat.model_missing", target=target, options=options)

                previous = config.raw.get("models", {}).get("chat")
                update_config(self._home, "models.chat", choices[target], expected=previous)
                try:
                    await self._reload()
                except UserFacingError as error:
                    try:
                        update_config(
                            self._home, "models.chat", previous, expected=choices[target],
                        )
                    except UserFacingError as rollback_error:
                        return t(
                            self.language, "chat.model_rollback_failed",
                            error=localize_error(self.language, error),
                            rollback=localize_error(self.language, rollback_error),
                        )
                    return t(self.language, "chat.model_failed", error=localize_error(self.language, error))
            except UserFacingError as error:
                return t(self.language, "chat.model_failed", error=localize_error(self.language, error))
        return t(self.language, "chat.model_changed", target=target)

    async def _route_turn(
        self, channel: Channel, ctx: TurnContext, text: str, command: str, *,
        handled_prompt: bool, attachments: tuple[Attachment, ...], sender_role: Role,
        background: bool = False,
    ) -> None:
        key = ctx.conversation_key
        chat = self._chats.get(key)
        if command in {"stop", "reset"} and any(
            prompt.target == (ctx.channel, ctx.chat_id)
            and prompt.only_user is not None and prompt.is_open()
            and (ctx.chat_kind == "dm" or not prompt.owner_only)
            and not prompt.can_cancel(ctx.sender_id, is_owner=sender_role is Role.OWNER)
            for prompt in self._pending_prompts.values()
        ):
            # 整轮中断也会触发提问的取消事件。
            return
        if command == "stop":
            interrupted = chat is not None and chat.interrupt()
            speech_pending = self._speech_turns.pop(key, None) is not None
            if not interrupted and not speech_pending and not handled_prompt:
                await self.send_text(ctx.channel, ctx.chat_id, t(self.language, "chat.no_active_reply"))
        elif command == "reset":
            self._speech_turns.pop(key, None)
            if chat is not None:
                chat.interrupt()
                if chat.task is not None:
                    await asyncio.shield(chat.task)
            if not self._stopping and (
                ctx.chat_kind == "dm" or self._identity.group_approved(ctx.channel, ctx.chat_id)
            ):
                await self._agent.reset_with_hooks(ctx)
                await self.send_text(ctx.channel, ctx.chat_id, t(self.language, "chat.reset"))
        elif command == "compress" and chat is not None:
            await self.send_text(ctx.channel, ctx.chat_id, t(self.language, "chat.busy"))
        else:
            if ctx.chat_kind == "group":
                text = f"[{ctx.sender_name}] {text}"
            # 网关工作任务可处理多条消息，用量回调随每条消息入队。
            queued = (
                ctx, None if command == "compress" else text, attachments, usage_reporter.get(),
                not background and command != "compress",
            )
            if chat is None:
                chat = self._chats[key] = _Chat()
                chat.queue.append(queued)
                chat.task = asyncio.create_task(self._work(channel, key, chat))
            else:
                chat.queue.append(queued)

    async def _work(self, channel: Channel, key: str, chat: _Chat) -> None:
        try:
            while chat.queue:
                ctx, text, attachments, report_usage, supersedes_speech = chat.queue.popleft()
                usage_token = usage_reporter.set(report_usage)
                try:
                    if ctx.chat_kind == "group" and not self._identity.group_approved(
                        ctx.channel, ctx.chat_id,
                    ):
                        return
                    if supersedes_speech:
                        self._speech_turns.pop(key, None)
                    chat.cancel = asyncio.Event()
                    chat.sender_id = ctx.sender_id
                    if text is None:
                        result = await self._agent.compact(ctx, cancel=chat.cancel)
                        if not chat.cancel.is_set():
                            await self.send_text(ctx.channel, ctx.chat_id, result)
                        continue
                    images = ()
                    if attachments:
                        prepared = await self._prepare_media(
                            channel, ctx.chat_id, text, attachments, chat.cancel,
                        )
                        if prepared is None:
                            continue
                        text, images = prepared
                    if not chat.cancel.is_set():
                        await self._run_turn(
                            channel, ctx, text, chat.cancel, images=images,
                            has_voice=any(attachment.kind == "voice" for attachment in attachments),
                        )
                except Exception as error:  # noqa: BLE001 — 隔离单条消息的故障。
                    _logger.error("处理对话消息时发生内部错误（%s）。", type(error).__name__)
                    try:
                        await self.send_text(
                            ctx.channel, ctx.chat_id, t(self.language, "chat.internal_error"),
                        )
                    except Exception as error:  # noqa: BLE001 — 发送失败也不能中断队列。
                        _logger.error("无法发送对话内部错误提示（%s）。", type(error).__name__)
                finally:
                    usage_reporter.reset(usage_token)
                    chat.cancel = None
                    chat.sender_id = None
        finally:
            del self._chats[key]

    async def _prepare_media(
        self, channel: Channel, chat_id: str, text: str, attachments: tuple[Attachment, ...],
        cancel: asyncio.Event,
    ) -> tuple[str, tuple[Path, ...]] | None:
        config = self._config
        lang = resolve_language(config.language)
        limit = config.media_max_inbound_bytes
        inbox = (self._home.inbox_dir / date.today().isoformat()).absolute()
        saved: list[Path] = []
        images: list[Path] = []
        notes: list[str] = []
        ref = config.chat
        provider = config.providers.get(ref.provider) if ref else None
        info = provider.models.get(ref.model) if provider and ref else None
        transcription = None
        if any(attachment.kind == "voice" for attachment in attachments):
            transcription = transcriber(config, self._secrets(), self._home)
            if transcription is None:
                # 不把音频交给 Agent 现场装工具转写。
                await self.send_text(channel.name, chat_id, t(lang, "chat.voice_unconfigured"))
                return None

        complete = False
        try:
            inbox.mkdir(mode=0o700, parents=True, exist_ok=True)
            for attachment in attachments:
                if cancel.is_set():
                    return None
                if attachment.size is not None and attachment.size > limit:
                    raise AttachmentTooLarge
                name = "".join(
                    char for char in attachment.name if char.isalnum() or char in ".-_"
                )[:100] or "附件"
                # 文件系统的单个路径分量通常最多容纳 255 字节。
                name = name.encode()[:246].decode(errors="ignore")
                path = inbox / f"{uuid4().hex[:8]}-{name}"
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                saved.append(path)
                os.close(descriptor)
                await _until_cancelled(channel.download(attachment, path, max_bytes=limit), cancel)
                if cancel.is_set():
                    return None
                path.chmod(0o600)
                if path.stat().st_size > limit:
                    raise AttachmentTooLarge
                if attachment.kind == "image" and info and info.vision:
                    images.append(path)
                else:
                    notes.append(f"[收到{_MEDIA_NAMES[attachment.kind]}：{path}]")
                if attachment.kind == "voice" and transcription is not None:
                    if cancel.is_set():
                        return None
                    try:
                        transcript = await _until_cancelled(
                            transcription.transcribe(
                                path, language=config.voice_language,
                                timeout=config.voice_timeout,
                            ),
                            cancel,
                        )
                    except MediaError as error:
                        _logger.warning("无法转写入站语音：%s", error)
                        raise _VoiceFailed(t(lang, "chat.voice_failed", error=localize_error(lang, error))) from None
                    else:
                        if transcript is None or cancel.is_set():
                            return None
                        transcript = transcript.strip()
                        if len(transcript) > _MAX_TRANSCRIPT_CHARS:
                            transcript = transcript[:_MAX_TRANSCRIPT_CHARS] + "（已截断）"
                        notes.append(
                            f"（语音）{transcript}" if transcript else "（语音，没有识别出文字）"
                        )
            complete = True
        except Exception as error:  # noqa: BLE001 — 渠道可使用自己的下载异常类型。
            if isinstance(error, _VoiceFailed):
                reason = str(error)
            elif (
                isinstance(error, AttachmentTooLarge)
                or getattr(error, "code", None) == "DOWNLOAD_TOO_LARGE"
                or "太大" in str(error)
            ):
                reason = t(lang, "chat.attachment_too_large", limit=limit / (1024 * 1024))
            else:
                reason = t(lang, "chat.attachment_failed")
        finally:
            if not complete:
                for path in saved:
                    path.unlink(missing_ok=True)
        if not complete:
            if not cancel.is_set():
                await self.send_text(channel.name, chat_id, reason)
            return None
        if images and not text:
            text = "（图片）"
        return "\n".join(filter(None, [text, *notes])), tuple(images)

    async def _run_turn(
        self, channel: Channel, ctx: TurnContext, text: str, cancel: asyncio.Event,
        *, images: Sequence[Path] = (), has_voice: bool = False,
    ) -> None:
        config = self._config
        speech = None
        if ctx.chat_kind == "dm" and ctx.mode == "chat" and (
            config.voice_auto_reply == "on" or (config.voice_auto_reply == "voice" and has_voice)
        ):
            speech = media_model(config, self._secrets(), "speech")
        hooks = self._hooks
        filter_reply = hooks is not None and bool(hooks._handlers["pre_send"])
        await channel.send_typing(ctx.chat_id)
        stream = await channel.start_stream(ctx.chat_id)
        # 需要整条回复供钩子处理时，先缓冲文字，避免发出随后被丢弃的内容。
        sink = _StreamSink(stream, channel, ctx.chat_id, hooks if filter_reply else None)
        try:
            if cancel.is_set():
                await stream.finish(note=t(self.language, "chat.interrupted"))
                return
            options = {"images": images} if images else {}
            result = await self._agent.run_turn(ctx, text, sink, cancel, **options)
        except Exception:
            await stream.finish(note=t(self.language, "chat.turn_failed"))
            raise
        if speech is None or result.status != "ok" or cancel.is_set() or self._stopping:
            return
        spoken = result.text
        if filter_reply:
            if sink.delivered_text is None:
                return
            if sink.delivered_text != "".join(sink.buffered):
                spoken = sink.delivered_text
        spoken = _speech_text(spoken)
        if spoken and len(spoken) <= config.voice_max_chars:
            self._speech_turns.setdefault(ctx.conversation_key, set()).add(cancel)
            task = asyncio.create_task(self._send_speech(channel, ctx, speech, spoken, config, cancel))
            self._speech_tasks.add(task)
            task.add_done_callback(self._speech_tasks.discard)

    async def _send_speech(
        self, channel: Channel, ctx: TurnContext, model: ResolvedModel, text: str,
        config: Config, turn: asyncio.Event,
    ) -> None:
        try:
            data = await synthesize(
                model, text, voice=config.voice_name, fmt=config.voice_format,
                timeout=config.voice_timeout,
            )
            if self._stopping or turn not in self._speech_turns.get(ctx.conversation_key, ()):
                return
            suffix = ".ogg" if config.voice_format == "opus" else f".{config.voice_format}"
            path = save_outbox(self._home, data, suffix)
            await channel.send_voice(ctx.chat_id, path)
        except MediaError as error:
            _logger.warning("无法附带语音：%s", error)
        except Exception as error:  # noqa: BLE001 — 渠道错误可能包含密钥或服务端正文。
            _logger.warning("无法发送自动语音（%s）。", type(error).__name__)
        finally:
            turns = self._speech_turns.get(ctx.conversation_key)
            if turns is not None:
                turns.discard(turn)
                if not turns:
                    del self._speech_turns[ctx.conversation_key]
