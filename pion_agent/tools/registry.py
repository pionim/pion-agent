from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pion_agent.apikeys import redact_secrets
from pion_agent.config import Config, group_toolsets_for, redaction_values
from pion_agent.identity import Role
from pion_agent.paths import Home

if TYPE_CHECKING:
    from pion_agent.agent import TurnContext

MAX_RESULT_CHARS = 100_000
MODE_EXCLUDED: dict[str, frozenset[str]] = {
    "chat": frozenset(),
    "cron": frozenset({"cron", "clarify", "kanban"}),
    "delegate": frozenset({"delegation", "cron", "memory", "messaging", "clarify", "kanban"}),
    "kanban": frozenset({"cron", "clarify", "messaging"}),
}
ToolHandler = Callable[[dict, "ToolContext"], Awaitable[dict | str]]
logger = logging.getLogger(__name__)


def tool_result_ok(content: str) -> bool:
    try:
        value = json.loads(content)
    except (ValueError, RecursionError):
        # 注册表可能会截断过长的结果。
        return not content.startswith('{"error":')
    return not (isinstance(value, dict) and "error" in value)


@dataclass(frozen=True)
class Tool:
    name: str
    toolset: str
    description: str
    parameters: dict
    handler: ToolHandler
    read_only: bool = False
    available: Callable[["ToolContext"], bool] | None = None  # noqa: UP037


@dataclass
class ToolContext:
    turn: TurnContext
    session_id: int
    home: Home
    config: Config
    secrets: dict[str, str] = field(repr=False)
    cancel: asyncio.Event
    services: dict[str, Any] = field(repr=False)
    delivery_attempted: bool = field(default=False, init=False)

    @property
    def redaction_values(self) -> frozenset[str]:
        return redaction_values(
            self.home, self.config, self.secrets, plugin_env=self.services.get("plugin_env"),
        )


def _error(message: str) -> str:
    return json.dumps({"error": message}, ensure_ascii=False)


def _report_error(error: Exception, ctx: ToolContext) -> str:
    try:
        message = f"{type(error).__name__}: {error}"
    except Exception:  # noqa: BLE001 — 异常本身的文字转换也可能失败。
        message = type(error).__name__
    message = redact_secrets(message, ctx.redaction_values)
    logger.warning("工具调用失败：%s", message)
    return message


def _reject_constant(value: str) -> None:
    raise ValueError(value)


def _available(tool: Tool, ctx: ToolContext, allowed: frozenset[str]) -> bool:
    return tool.toolset in allowed and (tool.available is None or tool.available(ctx))


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"工具已注册：{tool.name}")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def unregister(self, name: str) -> bool:
        return self._tools.pop(name, None) is not None

    def names(self) -> list[str]:
        return sorted(self._tools)

    def toolsets(self) -> list[str]:
        return sorted({tool.toolset for tool in self._tools.values()})

    def schemas(self, ctx: ToolContext, allowed: frozenset[str]) -> list[dict]:
        schemas = []
        for name in self.names():
            tool = self._tools[name]
            try:
                if not _available(tool, ctx, allowed):
                    continue
            except Exception as error:  # noqa: BLE001 — 工具回调的异常在此转成结果。
                _report_error(error, ctx)
                continue
            schemas.append({
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                },
            })
        return schemas

    async def dispatch(
        self, name: str, arguments: str, ctx: ToolContext, allowed: frozenset[str],
    ) -> str:
        tool = self.get(name)
        if tool is None:
            return _error(f"Unknown tool: {name}")

        try:
            if not _available(tool, ctx, allowed):
                return _error(f"Tool not available in this conversation: {name}")
            try:
                args = json.loads(arguments, parse_constant=_reject_constant)
            except (ValueError, TypeError, RecursionError):
                return _error("Arguments must be a JSON object")
            if not isinstance(args, dict):
                return _error("Arguments must be a JSON object")
            for key in tool.parameters.get("required", ()):
                if key not in args:
                    return _error(f"Missing required argument: {key}")
            properties = tool.parameters.get("properties", {})
            declared_args = {key: value for key, value in args.items() if key in properties}
            result = await tool.handler(declared_args, ctx)
            output = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        except Exception as error:  # noqa: BLE001 — 工具回调的异常在此转成结果。
            output = _error(_report_error(error, ctx))

        if len(output) > MAX_RESULT_CHARS:
            return output[:MAX_RESULT_CHARS] + f"\n[result truncated: {len(output)} chars total]"
        return output


def configured_mcp_toolsets(config: Config) -> frozenset[str]:
    return frozenset(f"mcp:{name}" for name, server in config.mcp_servers.items() if server.enabled)


def toolsets_for(
    role: Role, config: Config, registry: ToolRegistry, *,
    additional: frozenset[str] = frozenset(),
) -> frozenset[str]:
    registered = frozenset(registry.toolsets()) | additional
    if role is Role.OWNER:
        return registered if config.owner_toolsets is None else registered.intersection(
            config.owner_toolsets
        )
    if role is Role.RESTRICTED:
        return registered.intersection(config.restricted_toolsets)
    return frozenset()


def toolsets_for_turn(turn: TurnContext, config: Config, registry: ToolRegistry) -> frozenset[str]:
    if turn.chat_kind == "dm":
        allowed = toolsets_for(turn.role, config, registry)
    else:
        configured = group_toolsets_for(config, turn.channel, turn.chat_id)
        allowed = frozenset(registry.toolsets()).intersection(configured)
    if turn.toolsets is not None:
        allowed &= turn.toolsets
    return allowed - MODE_EXCLUDED[turn.mode]


def available_toolsets(ctx: ToolContext, registry: ToolRegistry) -> frozenset[str]:
    allowed = toolsets_for_turn(ctx.turn, ctx.config, registry)
    return frozenset(
        registry.get(schema["function"]["name"]).toolset
        for schema in registry.schemas(ctx, allowed)
    )
