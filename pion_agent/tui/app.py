import asyncio
import os
import shlex
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, suppress
from time import monotonic

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Static
from textual.worker import Worker, WorkerCancelled

from pion_agent.channels.base import slash_command_name
from pion_agent.config import profile_language
from pion_agent.console import Backend, BackendError
from pion_agent.errors import UserFacingError
from pion_agent.i18n import Lang, localize_error, t
from pion_agent.tools.registry import tool_result_ok

from .kanban import KanbanScreen
from .manage import ManageScreen
from .sessions import SessionsScreen
from .widgets import AssistantMessage, ChatInput, PromptCard, ToolLine, plain

_ADMIN = {"/pairing", "/owner", "/toolsets", "/cron", "/plugins", "/mcp"}


class ChatApp(App[int]):
    CSS = """
    Screen { layout: vertical; }
    #header { height: auto; background: $panel; }
    #title { width: 1fr; }
    #owner { width: auto; color: $accent; }
    #transcript { height: 1fr; scrollbar-size-vertical: 1; }
    #input { height: 3; border: tall $accent; }
    #banner { height: auto; color: $warning; }
    #status { height: auto; max-height: 3; background: $panel; }
    Markdown { margin: 0; }
    ToolLine, .prompt-card { height: auto; }
    .tool-summary, .prompt-choice { color: $accent; }
    .tool-summary:focus, .prompt-choice.selected { background: $boost; }
    .tool-details { margin-left: 2; }
    .prompt-card { border: solid $warning; }
    .prompt-card:focus { border: solid $accent; }
    .prompt-card.answered { opacity: 60%; }
    .notice { color: $text-muted; }
    .notice.error { color: $error; }
    """
    BINDINGS = (
        Binding("escape", "interrupt", show=False, priority=True),
        Binding("ctrl+c", "interrupt_or_quit", show=False, priority=True),
        Binding("ctrl+d", "quit", show=False, priority=True),
        Binding("f2", "manage", show=False),
        Binding("f3", "sessions", show=False),
        Binding("ctrl+k", "kanban", show=False, priority=True),
    )

    def __init__(
        self, backend_factory: Callable[[], Awaitable[Backend]], *, cwd: str | None = None, lang: Lang = "zh",
    ):
        super().__init__()
        self._backend_factory = backend_factory
        self._cwd = cwd
        self._lang = lang
        self._backend: Backend | None = None
        self._connected = False
        self._status: dict = {}
        self._busy = False
        self._busy_revision = 0
        self._last_interrupt: float | None = None
        self._offline_command = ""
        self._events_lock = asyncio.Lock()
        self._stream: AssistantMessage | None = None
        self._dirty: dict[AssistantMessage, None] = {}
        self._tools: dict[str, ToolLine] = {}
        self._prompts: deque[dict] = deque()
        self._card: PromptCard | None = None
        self._connection_worker: Worker | None = None
        self._poll_worker: Worker | None = None
        self._input = ChatInput(self._lang)
        self._record = VerticalScroll(id="transcript")
        self._title = Static(t(self._lang, "tui.title", model="—", session="—"), id="title", markup=False)
        self._reasoning_status = ""
        self._footer = Static("", id="status", markup=False)
        self._banner = Static("", id="banner", markup=False)
        self._banner.display = False

    def compose(self) -> ComposeResult:
        with Horizontal(id="header"):
            yield self._title
            yield Static(t(self._lang, "tui.owner"), id="owner", markup=False)
        yield self._record
        yield self._banner
        yield self._input
        yield self._footer

    def on_mount(self) -> None:
        self._record.anchor()
        self._connection_worker = self.run_worker(self._maintain_connection())
        self.set_interval(3, self._poll_status)
        self.set_interval(0.05, self._flush_stream)

    async def on_unmount(self) -> None:
        if self._connection_worker is not None:
            with suppress(WorkerCancelled):
                await self._connection_worker.wait()

    async def _maintain_connection(self) -> None:
        connected_once = False
        while True:
            backend = None
            retry_delay = False
            try:
                backend = await self._backend_factory()
                self._backend = backend

                async def receive(event: dict, source: Backend = backend) -> None:
                    async with self._events_lock:
                        if self._backend is source:
                            await self._on_event(event)

                async with self._events_lock:
                    await backend.connect(receive)
                    status = await backend.request("status")
                    history = await backend.request("history")
                    if backend.closed.is_set():
                        raise BackendError(t(self._lang, "tui.disconnected"))
                    await self._load_history(history)
                    self._status = status
                    self._set_busy(status["busy"])
                    self._connected = connected_once = True
                    self._input.disabled = False
                    self._input.focus()
                    self._offline_command = ""
                    self._show_banner("")
                await backend.closed.wait()
            except UserFacingError as error:
                if not connected_once and (backend is None or not backend.closed.is_set()):
                    self.exit(1, return_code=1, message=plain(localize_error(self._lang, error)))
                    return
                retry_delay = True
            finally:
                self._connected = False
                self._backend = None
                if backend is not None:
                    await backend.close()
            await self._disconnect()
            # 连接中断后立即试一次，其后的失败才退避。
            if retry_delay:
                await asyncio.sleep(0.5)

    async def _disconnect(self) -> None:
        self._input.disabled = True
        self._show_banner(t(self._lang, "tui.reconnecting"))
        self._last_interrupt = None
        self._set_busy(False)
        if self._poll_worker is not None:
            self._poll_worker.cancel()
        self._prompts.clear()
        if self._card is not None:
            await self._card.remove()
            self._card = None
        self._stream = None
        self._tools.clear()

    async def _load_history(self, history: dict) -> None:
        self._dirty.clear()
        await self._record.remove_children()
        rows = []
        for item in history["messages"]:
            role, text = item["role"], item["text"]
            if role == "assistant":
                rows.append(AssistantMessage(text))
            elif role == "tool":
                line = ToolLine(item.get("name") or t(self._lang, "tui.tool"), item.get("arguments", ""), expandable=False)
                line.finish(item["ok"] if "ok" in item else tool_result_ok(text))
                rows.append(line)
            else:
                rows.append(Static(plain(t(self._lang, "tui.you", text=text))))
        if rows:
            await self._record.mount(*rows)
        self._record.anchor()

    def _poll_status(self) -> None:
        if self._connected and (self._poll_worker is None or self._poll_worker.is_finished):
            self._poll_worker = self.run_worker(self._refresh_status())

    async def _refresh_status(self) -> None:
        backend = self._backend
        if backend is None or not self._connected:
            return
        revision = self._busy_revision
        try:
            status = await backend.request("status")
        except BackendError as error:
            if self._backend is backend and not backend.closed.is_set():
                await self._notice(localize_error(self._lang, error), error=True)
        else:
            if self._backend is backend:
                self._status = status
                if revision == self._busy_revision:
                    self._set_busy(status["busy"])
                else:
                    self._render_status()

    def _set_busy(self, busy: bool) -> None:
        self._busy_revision += 1
        self._busy = busy
        if not busy:
            self._reasoning_status = ""
        if busy:
            self._last_interrupt = None
            if self._connected:
                self._show_banner("")
        self._render_status()

    def _render_status(self) -> None:
        model = self._status.get("model") or "—"
        session = self._status.get("session_id")
        self._title.update(plain(t(self._lang, "tui.title", model=model, session=session if session is not None else "—")))
        symbols = {"ok": "●", "off": "○", "error": "✗"}
        parts = [f"{row['label']} {symbols[row['state']]}" for row in self._status.get("channels", [])]
        parts.append(t(self._lang, "tui.pending_pairs", count=len(self._status.get("pending", []))))
        if self._status.get("mode") == "standalone":
            parts.insert(0, t(self._lang, "tui.standalone"))
        if self._busy:
            parts.insert(0, self._reasoning_status or t(self._lang, "tui.replying"))
        self._footer.update(plain(" · ".join(parts)))

    def _show_banner(self, text: str) -> None:
        self._banner.update(plain(text))
        self._banner.display = bool(text)

    async def _notice(self, text: str, *, error: bool = False) -> None:
        await self._record.mount(Static(plain(text), classes="notice error" if error else "notice"))

    async def _on_event(self, event: dict) -> None:
        match event["event"]:
            case "reasoning":
                self._reasoning_status = event["text"]
                if self._busy:
                    self._render_status()
                else:
                    self._set_busy(True)
            case "text":
                self._reasoning_status = ""
                self._render_status()
                if self._stream is None:
                    self._stream = AssistantMessage()
                    await self._record.mount(self._stream)
                self._stream.chunks.append(event["delta"])
                self._dirty[self._stream] = None
                if not self._busy:
                    self._set_busy(True)
            case "finish":
                self._stream = None
                self._tools.clear()
                self._set_busy(False)
                if note := event["note"]:
                    await self._notice(note)
            case "tool_start":
                self._reasoning_status = ""
                self._render_status()
                line = ToolLine(event["name"], event["arguments"])
                self._tools[event["call_id"]] = line
                await self._record.mount(line)
                if not self._busy:
                    self._set_busy(True)
                # 回复在工具调用前后可能各有一段。
                self._stream = None
            case "tool_result":
                if line := self._tools.get(event["call_id"]):
                    line.set_output(event["output"])
            case "tool_end":
                if line := self._tools.pop(event["call_id"], None):
                    line.finish(event["ok"], event["seconds"])
            case "message":
                await self._notice(event["text"])
            case "prompt":
                message_id = event["message_id"]
                if (self._card is None or self._card.message_id != message_id) and not any(
                    queued["message_id"] == message_id for queued in self._prompts
                ):
                    self._prompts.append(event)
                    await self._show_next_prompt()
            case "prompt_closed":
                await self._close_prompt(event["message_id"], event["text"])

    async def _flush_stream(self) -> None:
        if not self._dirty or self._events_lock.locked():
            return
        async with self._events_lock:
            dirty, self._dirty = self._dirty, {}
            with self.batch_update():
                for message in dirty:
                    await message.flush()

    async def _show_next_prompt(self) -> None:
        if self._card is None and self._prompts:
            self._card = PromptCard(self._prompts.popleft())
            await self._record.mount(self._card)
            self._card.focus()

    async def _close_prompt(self, message_id: str, text: str, *, error: bool = False) -> None:
        if self._card is not None and self._card.message_id == message_id:
            card = self._card
            self._card = None
            # 在原卡片位置保留结果，让它仍属于对应的提问。
            await self._record.mount(
                Static(plain(text), classes="notice error" if error else "notice"), before=card,
            )
            await card.remove()
            await self._show_next_prompt()
            if self._card is None and self._connected:
                self._input.focus()
            return
        for event in self._prompts:
            if event["message_id"] == message_id:
                self._prompts.remove(event)
                await self._notice(text, error=error)
                break

    def on_prompt_card_answered(self, event: PromptCard.Answered) -> None:
        if self._connected and self._card is event.card and self._backend is not None:
            self.run_worker(self._answer(self._backend, event.card, event.value))

    async def _answer(self, backend: Backend, card: PromptCard, value: str) -> None:
        try:
            await backend.request("answer", message_id=card.message_id, value=value)
        except BackendError as error:
            async with self._events_lock:
                if self._backend is backend and self._card is card:
                    await self._close_prompt(card.message_id, localize_error(self._lang, error), error=True)

    def on_chat_input_submitted(self, event: ChatInput.Submitted) -> None:
        command, *arguments = event.text.strip().split(maxsplit=1)
        if command == "/exit":
            self.action_quit()
        elif command == "/help":
            self.run_worker(self._notice(t(self._lang, "tui.help")))
        elif command == "/manage":
            self.action_manage()
        elif command == "/sessions":
            self._open_sessions(arguments[0] if arguments else "")
        elif command == "/kanban" and not arguments:
            self.action_kanban()
        elif self._connected and self._backend is not None:
            self.run_worker(self._submit(self._backend, event.text, command))

    async def _submit(self, backend: Backend, text: str, command: str) -> None:
        if command == "/kanban":
            try:
                reply = await backend.request("kanban", view="command", line=text.strip().split(maxsplit=1)[1])
            except BackendError as error:
                await self._notice(localize_error(self._lang, error), error=True)
            else:
                if self._backend is backend:
                    await self._notice(reply["output"], error=reply["code"] != 0)
            return
        if command in _ADMIN:
            try:
                words = shlex.split(text) if command in {"/cron", "/mcp", "/plugins"} else text.split()
            except ValueError:
                await self._notice(t(self._lang, "tui.invalid_quoting"), error=True)
                return
            try:
                result = await backend.request("admin", argv=[command[1:], *words[1:]])
            except BackendError as error:
                await self._notice(localize_error(self._lang, error), error=True)
            else:
                if self._backend is backend:
                    await self._notice(result["output"], error=result["code"] != 0)
                    self._poll_status()
            return
        await self._record.mount(Static(plain(t(self._lang, "tui.you", text=text))))
        self._record.anchor()
        await self._send(backend, text, starts_turn=not slash_command_name(text))

    async def _send(self, backend: Backend, text: str, *, starts_turn: bool = False) -> None:
        if self._backend is not backend:
            return
        was_busy = self._busy
        if starts_turn:
            self._set_busy(True)
        revision = self._busy_revision
        try:
            params = {"text": text}
            if self._cwd is not None:
                params["cwd"] = self._cwd
            await backend.request("send", **params)
        except BackendError as error:
            if self._backend is backend:
                if revision == self._busy_revision:
                    self._set_busy(was_busy)
                await self._notice(localize_error(self._lang, error), error=True)

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        if action == "interrupt" and len(self.screen_stack) > 1:
            return False
        return super().check_action(action, parameters)

    def action_interrupt(self) -> None:
        if self._busy and self._connected and self._backend is not None:
            self.run_worker(self._send(self._backend, "/stop"))

    def action_interrupt_or_quit(self) -> None:
        if self._busy:
            self.action_interrupt()
            return
        now = monotonic()
        if self._last_interrupt is not None and now - self._last_interrupt <= 2:
            self.action_quit()
        else:
            self._last_interrupt = now
            if self._connected:
                self._show_banner(t(self._lang, "tui.quit"))
            else:
                self._show_banner(t(self._lang, "tui.reconnecting_quit"))

    def on_key(self, event: events.Key) -> None:
        if self._connected:
            return
        # 离线时禁用编辑器，只识别用于退出的整条命令。
        if event.key == "enter":
            if self._offline_command == "/exit":
                self.action_quit()
            self._offline_command = ""
        elif event.key == "backspace":
            self._offline_command = self._offline_command[:-1]
        elif event.character is not None and len(self._offline_command) <= len("/exit"):
            self._offline_command += event.character
        event.stop()

    def action_quit(self) -> None:
        self.exit(0)

    def action_kanban(self) -> None:
        if len(self.screen_stack) == 1 and self._connected and self._backend is not None:
            self.push_screen(KanbanScreen(self._backend, lang=self._lang), self._kanban_closed)

    def _kanban_closed(self, _result: None) -> None:
        self.call_after_refresh(self._input.focus)

    def action_manage(self) -> None:
        if self._connected and self._backend is not None:
            self.push_screen(ManageScreen(self._backend, lang=self._lang), self._manage_closed)

    def _manage_closed(self, _result: None) -> None:
        self.call_after_refresh(self._input.focus)
        self._poll_status()

    def action_sessions(self) -> None:
        self._open_sessions()

    def _open_sessions(self, query: str = "") -> None:
        if self._connected and (backend := self._backend) is not None:
            def closed(switched: bool | None) -> None:
                if switched and self._backend is backend:
                    self._input.disabled = True
                    self.run_worker(self._reload_history(backend))
                else:
                    self.call_after_refresh(self._input.focus)

            self.push_screen(SessionsScreen(backend, query, lang=self._lang), closed)

    async def _reload_history(self, backend: Backend) -> None:
        async with self._events_lock:
            if self._backend is not backend:
                return
            try:
                history = await backend.request("history")
            except BackendError as error:
                if self._backend is backend:
                    await self._notice(localize_error(self._lang, error), error=True)
            else:
                if self._backend is backend:
                    self._stream = None
                    self._tools.clear()
                    await self._load_history(history)
                    self._status["session_id"] = history["session_id"]
                    self._render_status()
            if self._backend is backend:
                self._input.disabled = False
                self._input.focus()


def run_tui(runtime_factory, home) -> int:
    from pion_agent.cli.run_cmd import RuntimeConsoleService
    from pion_agent.console.channel import ConsoleChannel
    from pion_agent.console.transport import (
        InProcessBackend,
        SocketBackend,
        gateway_running,
    )

    cwd = os.getcwd()

    async def run() -> int:
        async with AsyncExitStack() as cleanup:
            path = home.console_socket
            remote = await gateway_running(path)
            local_backend = None

            async def factory() -> Backend:
                nonlocal local_backend
                # 已连接网关后，等它恢复，避免同时写同一份本机会话。
                if remote:
                    return SocketBackend(path)
                if local_backend is None:
                    runtime = runtime_factory(home)
                    cleanup.callback(runtime.store.close)
                    cleanup.push_async_callback(runtime.aclose)
                    channel = ConsoleChannel(runtime.console_secrets)
                    gateway = runtime.build_gateway([channel])
                    cleanup.push_async_callback(gateway.stop)
                    await runtime.start_services()
                    await gateway.start()
                    service = RuntimeConsoleService(runtime, gateway, channel, mode="standalone")
                    local_backend = InProcessBackend(service)
                return local_backend

            app = ChatApp(factory, cwd=cwd, lang=profile_language(home))
            await app.run_async()
            return app.return_code if app.return_code is not None else 0

    return asyncio.run(run())
