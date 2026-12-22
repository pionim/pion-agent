import asyncio
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pion_agent.browser import BrowserManager
from pion_agent.channels.base import Button
from pion_agent.console import BackendError
from pion_agent.console.channel import ConsoleChannel, EventCallback
from pion_agent.errors import UserFacingError
from pion_agent.gateway import Gateway
from pion_agent.i18n import Lang, localize_error, t
from pion_agent.identity import Role
from pion_agent.kanban import boards
from pion_agent.plugins.discovery import discover
from pion_agent.store import SearchScope, _message_text
from pion_agent.tools.cron import format_job
from pion_agent.tools.registry import tool_result_ok, toolsets_for

if TYPE_CHECKING:
    from pion_agent.cli.main import Runtime

_KEY = "local:dm:local"
_SCOPE = SearchScope(conversation_key=_KEY)


def _channel_labels(lang: Lang) -> dict[str, str]:
    return {
        "pion": "Pion IM", "telegram": "Telegram", "feishu": t(lang, 'console.feishu'), "api": t(lang, 'console.api'),
    }


_REQUIRED = {
    "status": {}, "reload": {}, "send": {"text": str}, "answer": {"message_id": str, "value": str},
    "kanban_approve": {
        "board": str, "task_id": int, "profile": str, "action": str, "reason": str,
    },
    "history": {}, "sessions": {}, "switch": {"session_id": int}, "admin": {"argv": list},
    }
_OPTIONAL = {
    "history": {"limit": int}, "sessions": {"limit": int, "query": str}, "send": {"cwd": str},
    }
_KANBAN_VIEWS = {
    "board": ({"view": str}, {"board": str}),
    "task": ({"view": str, "task_id": int}, {"board": str}),
    "command": ({"view": str, "line": str}, {}),
    }
_KANBAN_COLUMNS = ("triage", "todo", "ready", "running", "blocked", "review", "done")


def _validate(op: str, params: dict, lang: Lang = "zh") -> None:
    if op == "kanban":
        view = params.get("view") if isinstance(params, dict) else None
        if not isinstance(view, str) or view not in _KANBAN_VIEWS:
            raise BackendError(t(lang, 'console.bad_view'))
        required, optional = _KANBAN_VIEWS[view]
    else:
        if not isinstance(op, str) or op not in _REQUIRED:
            raise BackendError(t(lang, 'console.bad_operation'))
        required, optional = _REQUIRED[op], _OPTIONAL.get(op, {})
    allowed = required | optional
    if not isinstance(params, dict) or required.keys() - params.keys():
        raise BackendError(t(lang, 'console.missing_parameter'))
    if params.keys() - allowed.keys():
        raise BackendError(t(lang, 'console.unknown_parameter'))
    for key, value in params.items():
        if type(value) is not allowed[key]:
            raise BackendError(t(lang, 'console.wrong_type', key=key))
        if isinstance(value, int) and not 0 <= value <= 2**63 - 1:
            raise BackendError(t(lang, 'console.out_of_range', key=key))
    if op == "admin" and not all(isinstance(arg, str) for arg in params["argv"]):
        raise BackendError(t(lang, 'console.argv_type'))


class ConsoleService:
    def __init__(
        self, runtime: "Runtime", gateway: Gateway, channel: ConsoleChannel, *,
        mode: Literal["gateway", "standalone"],
    ):
        self._runtime = runtime
        self._gateway = gateway
        self._channel = channel
        self._mode = mode
        self._subscriptions: dict[asyncio.Task, Callable[[], None]] = {}

    def subscribe(self, callback: EventCallback) -> Callable[[], None]:
        unsubscribe = self._channel.subscribe(callback)
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        if task is None:
            return unsubscribe
        self._subscriptions[task] = unsubscribe

        def remove() -> None:
            if self._subscriptions.get(task) is unsubscribe:
                self._subscriptions.pop(task)
            unsubscribe()

        return remove

    async def handle(self, op: str, params: dict) -> dict:
        lang = self._gateway.language
        _validate(op, params, lang)
        if op == "kanban":
            return await asyncio.to_thread(self._kanban, params)
        if op == "kanban_approve":
            return await self._kanban_approve(params)
        if op == "status":
            return self._status()
        if op == "history":
            return self._history(params.get("limit", 200))
        if op == "sessions":
            return self._sessions(params.get("query"), params.get("limit", 20))
        if op == "admin":
            return await self._admin(params["argv"])
        if op == "reload":
            try:
                await self._runtime.reload()
            except UserFacingError as error:
                raise BackendError(self._channel.redact(str(error))) from None
        elif op == "send":
            cwd = params.get("cwd")
            if cwd is not None and ("\0" in cwd or not Path(cwd).is_absolute()):
                raise BackendError(t(lang, 'console.cwd'))
            await self._channel.send(params["text"], cwd=cwd)
        elif op == "answer":
            await self._channel.answer(params["message_id"], params["value"])
        elif op == "switch":
            self._switch(params["session_id"])
        return {}

    def _kanban(self, params: dict) -> dict:
        from pion_agent.cli.kanban_cmd import run_line

        home = self._runtime.home
        view = params["view"]
        if view == "command":
            code, output = run_line(
                home, params["line"], actor="主人@local", origin=(home.profile, "local", "local"),
            )
            return {"code": code, "output": self._channel.redact(output)}
        try:
            with closing(boards.open_board(home, params.get("board"))) as board:
                if view == "board":
                    columns = {state: [] for state in _KANBAN_COLUMNS}
                    for task in board.list(limit=2**63 - 1):
                        columns[task.status].append({
                            "id": task.id, "title": self._channel.redact(task.title),
                            "assignee": task.assignee, "priority": task.priority,
                            "failures": task.failures,
                        })
                    return {"board": board.slug, "boards": boards.list_boards(home), "columns": columns}
                task_id = params["task_id"]
                events = board.events(task_id=task_id, limit=20, newest_first=True)
                return {
                    "task": self._kanban_record(board.get(task_id)),
                    "comments": [self._kanban_record(row) for row in board.comments(task_id)],
                    "runs": [self._kanban_record(row) for row in board.runs(task_id)],
                    "events": [self._kanban_record(row) for row in reversed(events)],
                }
        except UserFacingError as error:
            raise BackendError(self._channel.redact(str(error))) from None

    def _kanban_record(self, record) -> dict:
        def encode(value):
            if isinstance(value, datetime):
                return value.isoformat()
            if isinstance(value, str):
                return self._channel.redact(value)
            if isinstance(value, tuple):
                return [encode(item) for item in value]
            return value

        return {key: encode(value) for key, value in asdict(record).items()}

    async def _kanban_approve(self, params: dict) -> dict:
        lang = self._gateway.language
        # 发起批准请求的工作进程也会被传输层订阅，只有终端会话可以接收提问。
        unsubscribe = self._subscriptions.pop(asyncio.current_task(), None)
        if unsubscribe is not None:
            unsubscribe()
        home = self._gateway.home_chat()
        prompter = self._runtime._services.get("prompter")
        if self._mode != "gateway" or home is None or prompter is None:
            return {"outcome": "undeliverable"}
        targets = [home]
        if prompter.can_prompt("local"):
            targets.append(("local", "local"))
        text = self._channel.redact(
            t(lang, 'console.kanban_approval', id=params['task_id'], profile=params['profile'], board=params['board'], action=params['action'], reason=localize_error(lang, params["reason"]))
        )
        answer = await prompter.ask_first(
            tuple(dict.fromkeys(targets)), text,
            ((Button(t(lang, 'console.approve'), "once"), Button(t(lang, 'console.deny'), "deny")),),
            timeout=self._runtime.config.approvals_timeout, owner_only=True,
        )
        if answer.kind == "button":
            return {"outcome": "once" if answer.value == "once" else "deny"}
        return {"outcome": "timeout" if answer.kind == "timeout" else "undeliverable"}

    def _status(self) -> dict:
        runtime = self._runtime
        config = runtime.config
        identity = runtime.identity
        session = runtime.store.current_session(_KEY)
        owner = toolsets_for(Role.OWNER, config, runtime.registry)
        restricted = toolsets_for(Role.RESTRICTED, config, runtime.registry)
        owners = {(item.channel, item.user_id): item for item in identity.owners()}
        # 通过配置获得聊天资格的主人可能没有配对记录。
        approved = {(item.channel, item.user_id): item for item in identity.approved()}
        for key, item in owners.items():
            approved.setdefault(key, item)
        media = {
            purpose: self._channel.redact(f"{ref.provider}/{ref.model}") if ref else None
            for purpose, ref in (
                ("image", config.image_model), ("transcription", config.transcription_model),
                ("speech", config.speech_model),
            )
        }
        browser = runtime._services["browser"].status()
        return {
            "mode": self._mode, "profile": runtime.home.profile,
            "busy": self._gateway.is_busy(_KEY), "session_id": session.id if session else None,
            "model": f"{config.chat.provider}/{config.chat.model}" if config.chat else None,
            "fallback": (
                f"{config.fallback.provider}/{config.fallback.model}" if config.fallback else None
            ),
            "media": {**media, "auto_reply": config.voice_auto_reply},
            "browser": {
                "installed": BrowserManager.installed(),
                "running": browser["running"],
                "contexts": browser["contexts"],
                "persist_login": config.browser_persist_login,
            },
            "providers": [
                {"name": name, "models": list(provider.models)}
                for name, provider in config.providers.items()
            ],
            "toolsets": [
                {"name": name, "owner": name in owner, "restricted": name in restricted}
                for name in sorted(runtime.registry.toolsets())
            ],
            "channels": self._channels(),
            "plugins": self._plugins(),
            "mcp": self._mcp_status(),
            "hook_failures": [
                [self._channel.redact(value) for value in failure]
                for failure in runtime._services["hooks"].failures()[-5:]
            ],
            "cron": [
                format_job(job) | {"last_status": job.last_status}
                for job in runtime._services["cron_jobs"].list(include_completed=True)
            ],
            "pending": [
                {"kind": "user", "channel": item.channel, "code": item.code,
                 "id": item.user_id, "name": item.user_name}
                for item in identity.pending()
            ] + [
                {"kind": "group", "channel": item.channel, "code": item.code,
                 "id": item.chat_id, "name": item.title}
                for item in identity.pending_groups()
            ],
            "approved": [
                {"kind": "user", "channel": item.channel, "id": item.user_id,
                 "name": item.user_name, "owner": (item.channel, item.user_id) in owners}
                for item in approved.values()
            ] + [
                {"kind": "group", "channel": item.channel, "id": item.chat_id,
                 "name": item.title, "owner": False}
                for item in identity.approved_groups()
            ],
        }

    def _plugins(self) -> list[dict]:
        lang = self._gateway.language
        runtime = self._runtime
        found = {item.name: item for item in reversed(discover(runtime.home))}
        loaded = {result.name: result for result in runtime.plugins}
        enabled = set(runtime.config.plugins_enabled)
        rows = []
        for name in sorted(found.keys() | loaded.keys() | enabled):
            item = found.get(name)
            result = loaded.get(name)
            if item is None and (result is None or not result.ok):
                state, detail = "missing", t(lang, 'console.plugin_missing')
            elif result is not None:
                state = "loaded" if result.ok else "failed"
                detail = result.problem or (t(lang, 'console.plugin_restart_disable') if name not in enabled else "")
            else:
                state = "disabled"
                detail = item.problem or (t(lang, 'console.plugin_restart_enable') if name in enabled else "")
            rows.append({
                "name": self._channel.redact(name),
                "version": self._channel.redact(item.manifest.version) if item and item.manifest else "",
                "source": item.source if item else "",
                "state": state, "detail": self._channel.redact(detail),
            })
        return rows

    def _mcp_status(self) -> list[dict]:
        manager = self._runtime.mcp
        return [
            {"name": status.name, "state": status.state, "detail": status.detail,
             "tools": len(status.tools)}
            for status in (manager.status() if manager is not None else ())
        ]

    def _channels(self) -> list[dict]:
        lang = self._gateway.language
        rows = []
        for name, label in _channel_labels(lang).items():
            enabled = getattr(getattr(self._runtime.config, name, None), "enabled", False)
            if not enabled and name != "api":
                continue
            channel = self._gateway.channel(name)
            if self._mode == "standalone":
                state, detail = "off", t(lang, 'console.gateway_stopped')
            elif channel is not None:
                error = channel.health()
                state, detail = ("error", self._channel.redact(error)) if error else ("ok", "")
            else:
                state, detail = "off", t(lang, 'console.channel_restart') if enabled else t(lang, 'console.channel_disabled')
            rows.append({"name": name, "label": label, "state": state, "detail": detail})
        return rows

    def _history(self, limit: int) -> dict:
        lang = self._gateway.language
        store = self._runtime.store
        session = store.current_session(_KEY)
        if session is None:
            return {"session_id": None, "messages": []}
        entries = []
        pending_calls = {}
        if limit:
            for message in store.messages(session.id):
                role = message.get("role")
                if role not in ("user", "assistant", "tool"):
                    continue
                text = _message_text(message)
                if role == "assistant":
                    calls = message.get("tool_calls") or ()
                    pending_calls.update((call["id"], call["function"]) for call in calls)
                    if calls and not text:
                        continue
                if role == "tool":
                    call = pending_calls.pop(message.get("tool_call_id"), {})
                    entries.append({
                        "role": role, "text": "",
                        "name": self._channel.redact(call.get("name") or message.get("name") or t(lang, 'console.unnamed_tool')),
                        "arguments": self._channel.redact(call.get("arguments") or ""),
                        "ok": tool_result_ok(text),
                    })
                else:
                    entries.append({"role": role, "text": self._channel.redact(text)})
        return {"session_id": session.id, "messages": entries[-limit:]}

    def _sessions(self, query: str | None, limit: int) -> dict:
        store = self._runtime.store
        snippets = {}
        if query is not None:
            snippets = {
                hit.session_id: self._channel.redact(hit.snippet)
                for hit in store.search_messages(query, _SCOPE, limit=limit, one_per_session=True)
            }
        rows = store.list_sessions(
            _SCOPE, limit=limit, session_ids=list(snippets) if query is not None else None,
        )
        current = store.current_session(_KEY)
        sessions = []
        for row in rows:
            entry = {
                "id": row.id, "created_at": row.created_at, "count": row.message_count,
                "preview": self._channel.redact(row.first_user_text),
                "current": current is not None and row.id == current.id,
            }
            if query is not None:
                entry["snippet"] = snippets[row.id]
            sessions.append(entry)
        return {"sessions": sessions}

    def _switch(self, session_id: int) -> None:
        lang = self._gateway.language
        if self._gateway.is_busy(_KEY):
            raise BackendError(t(lang, 'console.busy'))
        store = self._runtime.store
        session = store.get_session(session_id)
        if session is None or session.conversation_key != _KEY:
            raise BackendError(t(lang, 'console.session_missing'))
        store.resume_session(session_id)

    async def _admin(self, argv: list[str]) -> dict:
        lang = self._gateway.language
        from pion_agent.admin import changes_config, run_admin

        runtime = self._runtime
        code, output = run_admin(runtime.home, argv)
        if code == 0 and changes_config(argv):
            try:
                await runtime.reload()
            except UserFacingError as error:
                output = t(lang, 'console.reload_failed', output=output.rstrip(), error=localize_error(lang, error))
        return {"code": code, "output": self._channel.redact(output)}
