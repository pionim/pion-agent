import asyncio
import os

from pion_agent.agent import _until_cancelled
from pion_agent.approval import _REQUIRED_APPROVAL, ApprovalManager, Risk
from pion_agent.config import Config
from pion_agent.console import BackendError
from pion_agent.console.transport import SocketBackend
from pion_agent.i18n import resolve_language, t
from pion_agent.kanban.db import StaleRun
from pion_agent.paths import Home
from pion_agent.tools.registry import ToolContext

_DENIALS = frozenset({"deny", "timeout", "undeliverable"})


async def _ignore_event(event: dict) -> None:
    pass


class RemoteApprovals(ApprovalManager):
    def __init__(
        self, home: Home, config: Config, *, cancel: asyncio.Event | None = None,
    ):
        super().__init__(home, config, None, None)
        self._cancel = cancel

    async def _request(self, path: str, params: dict) -> str:
        backend = SocketBackend(path)
        try:
            async with asyncio.timeout(self._config.approvals_timeout + 10):
                await backend._open(_ignore_event)
                response = await backend.request("kanban_approve", **params)
        except TimeoutError:
            return "timeout"
        except (BackendError, OSError):
            return "undeliverable"
        finally:
            await backend.close()
        outcome = response.get("outcome")
        return outcome if outcome == "once" or outcome in _DENIALS else "undeliverable"

    async def _decide(self, ctx: ToolContext, action: str, risk: Risk) -> str:
        if ctx.cancel.is_set():
            return "cancelled"
        if risk.key not in _REQUIRED_APPROVAL and (
            self._config.approvals_mode == "off"
            or risk.key in self._config.approvals_always_allow
        ):
            return "exempt"
        run = ctx.services["kanban_run"]
        board = run["board"]
        lang = resolve_language(self._config.language)
        shown = self._redact(action, ctx)
        if len(shown) > 500:
            shown = shown[:500] + t(lang, "approval.truncated")
        params = {
            "board": board.slug, "task_id": run["task_id"], "profile": self._home.profile,
            "action": shown, "reason": self._redact(risk.display_reason(lang), ctx),
        }
        path = os.environ.get("PION_AGENT_KANBAN_GATEWAY_SOCKET")
        outcome = (
            await _until_cancelled(self._request(path, params), ctx.cancel)
            if path else "undeliverable"
        )
        if ctx.cancel.is_set():
            return "cancelled"
        if outcome != "once":
            reason = t(lang, f"approval.kanban_{outcome}", action=shown)
            try:
                board.block(run["task_id"], reason, actor=self._home.profile, run_id=run["run_id"])
                self._denials.setdefault(ctx.session_id, []).append(reason)
            except StaleRun:
                pass
            finally:
                ctx.cancel.set()
                if self._cancel is not None:
                    self._cancel.set()
        return outcome
