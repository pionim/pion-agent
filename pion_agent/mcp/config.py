import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlsplit

from pion_agent.errors import UserFacingError

_SERVER_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}")
_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_SERVER_KEYS = {
    "transport", "command", "args", "env", "url", "headers", "timeout",
    "connect_timeout", "enabled", "tools",
}


@dataclass(frozen=True)
class McpServerConfig:
    name: str
    transport: Literal["stdio", "http", "sse"]
    command: str | None = field(default=None, repr=False)
    args: tuple[str, ...] = field(default=(), repr=False)
    env: dict[str, str] = field(default_factory=dict, repr=False)
    url: str | None = field(default=None, repr=False)
    headers: dict[str, str] = field(default_factory=dict, repr=False)
    timeout: float = 120
    connect_timeout: float = 60
    enabled: bool = True
    include: tuple[str, ...] | None = None
    exclude: tuple[str, ...] = ()


def _mapping(value: object, path: str, keys: set[str] | None = None) -> dict:
    if not isinstance(value, Mapping) or not all(isinstance(key, str) for key in value):
        raise UserFacingError(f"{path} 必须是以字符串为键的映射")
    if keys is not None and (unknown := set(value) - keys):
        raise UserFacingError(f"{path}.{min(unknown)} 是未知配置项")
    return dict(value)


def _strings(value: object, path: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise UserFacingError(f"{path} 必须是字符串列表")
    return tuple(value)


def _values(value: object, path: str) -> dict[str, str]:
    result = _mapping(value, path)
    if not all(isinstance(item, str) for item in result.values()):
        raise UserFacingError(f"{path} 的值必须是字符串")
    return result


def _timeout(value: object, path: str) -> float:
    if type(value) in (int, float):
        try:
            if value > 0 and math.isfinite(value):
                return float(value)
        except OverflowError:
            pass
    raise UserFacingError(f"{path} 必须是有限的正数")


def _url(value: object, path: str) -> str:
    if isinstance(value, str) and not any(char.isspace() for char in value):
        try:
            parts = urlsplit(value)
            if parts.scheme in ("http", "https") and parts.hostname:
                _ = parts.port
                return value
        except ValueError:
            pass
    raise UserFacingError(f"{path} 必须是有效的 HTTP 或 HTTPS 地址")


def parse_mcp_servers(raw: object) -> dict[str, McpServerConfig]:
    servers = {}
    for name, value in _mapping(raw, "mcp_servers").items():
        if not _SERVER_NAME.fullmatch(name):
            raise UserFacingError("mcp_servers 的服务器名必须匹配 [A-Za-z][A-Za-z0-9_-]{0,31}")
        path = f"mcp_servers.{name}"
        entry = _mapping(value, path, _SERVER_KEYS)
        if ("command" in entry) == ("url" in entry):
            raise UserFacingError(f"{path} 必须且只能配置 command 或 url")
        local = "command" in entry
        command = entry.get("command")
        if local and (not isinstance(command, str) or not command.strip()):
            raise UserFacingError(f"{path}.command 必须是非空字符串")
        url = None if local else _url(entry["url"], f"{path}.url")
        transport = entry.get("transport", "stdio" if local else "http")
        if transport not in (("stdio",) if local else ("http", "sse")):
            raise UserFacingError(f"{path}.transport 与 command 或 url 不匹配")
        enabled = entry.get("enabled", True)
        if not isinstance(enabled, bool):
            raise UserFacingError(f"{path}.enabled 必须是布尔值")
        tools = _mapping(entry.get("tools", {}), f"{path}.tools", {"include", "exclude"})
        servers[name] = McpServerConfig(
            name=name, transport=transport, command=command, url=url,
            args=_strings(entry.get("args", []), f"{path}.args"),
            env=_values(entry.get("env", {}), f"{path}.env"),
            headers=_values(entry.get("headers", {}), f"{path}.headers"),
            timeout=_timeout(entry.get("timeout", 120), f"{path}.timeout"),
            connect_timeout=_timeout(entry.get("connect_timeout", 60), f"{path}.connect_timeout"),
            enabled=enabled,
            include=_strings(tools["include"], f"{path}.tools.include") if "include" in tools else None,
            exclude=_strings(tools.get("exclude", []), f"{path}.tools.exclude"),
        )
    return servers


def resolve_values(values: Mapping[str, str], secrets: Mapping[str, str]) -> dict[str, str]:
    def replace(match: re.Match[str]) -> str:
        name = match[1]
        if name not in secrets:
            raise UserFacingError(f"缺少环境变量 {name}")
        return secrets[name]

    return {key: _VARIABLE.sub(replace, value) for key, value in values.items()}


def referenced_variables(servers: Mapping[str, McpServerConfig]) -> set[str]:
    """`env` 与 `headers` 里用 ${名字} 引用的变量名，停用的服务器也算。"""
    return {
        match[1]
        for server in servers.values()
        for value in (*server.env.values(), *server.headers.values())
        for match in _VARIABLE.finditer(value)
    }
