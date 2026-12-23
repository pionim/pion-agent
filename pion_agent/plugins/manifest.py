import re
from dataclasses import dataclass
from pathlib import Path

import yaml
from yaml.tokens import AliasToken, AnchorToken

from pion_agent.errors import UserFacingError

API_VERSION = 1
_NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_SYMBOL = re.compile(r"[a-z][a-z0-9_]{0,47}")
_CHANNEL = re.compile(r"[a-z][a-z0-9_]{0,31}")
_ENV = re.compile(r"[A-Z_][A-Z0-9_]*")
_HOOKS = frozenset({
    "session_start", "turn_start", "turn_end", "pre_tool_call", "post_tool_call", "pre_send",
})


class ManifestError(UserFacingError):
    pass


@dataclass(frozen=True)
class Manifest:
    name: str
    version: str
    description: str
    api_version: int
    entry: str
    tools: tuple[str, ...]
    commands: tuple[str, ...]
    channels: tuple[str, ...]
    hooks: tuple[str, ...]
    env: tuple[str, ...]
    settings: tuple[str, ...] = ()


def _read_manifest(path: Path):
    try:
        if not path.is_file():
            raise ManifestError("plugin.yaml 必须是普通文件")
        with path.open("rb") as file:
            content = file.read(64 * 1024 + 1)
    except OSError:
        raise ManifestError("plugin.yaml 无法读取") from None
    if len(content) > 64 * 1024:
        raise ManifestError("plugin.yaml 超过 64 KiB")
    try:
        source = content.decode("utf-8")
    except UnicodeError:
        raise ManifestError("plugin.yaml 必须使用 UTF-8 编码") from None
    try:
        if any(isinstance(token, (AliasToken, AnchorToken)) for token in yaml.scan(source)):
            raise ManifestError("plugin.yaml 不能包含 YAML 锚点或别名")
        return yaml.safe_load(source)
    except (yaml.YAMLError, RecursionError, ValueError, OverflowError):
        raise ManifestError("plugin.yaml 的 YAML 格式有误") from None


def _mapping(value, field: str, allowed: set[str]) -> dict:
    if not isinstance(value, dict):
        raise ManifestError(f"{field} 必须是映射")
    for key in value:
        if not isinstance(key, str):
            raise ManifestError(f"{field} 必须使用字符串键")
        if key not in allowed:
            prefix = "" if field == "plugin.yaml" else f"{field}."
            raise ManifestError(f"未知字段 {prefix}{key}")
    return value


def _string(data: dict, field: str) -> str:
    value = data.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ManifestError(f"{field} 必须是非空字符串")
    return value


def _names(data: dict, field: str, pattern, *, allowed=None, reserved=()) -> tuple[str, ...]:
    key = field.rsplit(".", 1)[-1]
    values = data.get(key, [])
    if not isinstance(values, list):
        raise ManifestError(f"{field} 必须是字符串数组")
    names = set()
    for value in values:
        if not isinstance(value, str) or pattern.fullmatch(value) is None:
            raise ManifestError(f"{field} 含格式无效的名字")
        if allowed is not None and value not in allowed:
            raise ManifestError(f"{field} 含未知名字 {value}")
        if value in reserved or (key == "tools" and value.startswith("mcp__")):
            raise ManifestError(f"{field} 使用了保留名字 {value}")
        if value in names:
            raise ManifestError(f"{field} 含重复名字 {value}")
        names.add(value)
    return tuple(values)


def _directory_entry(directory: Path, data: dict) -> str:
    entry = _string({"entry": "plugin.py", **data}, "entry")
    relative = Path(entry)
    if relative.is_absolute() or ".." in relative.parts or not entry.endswith(".py") or "\0" in entry:
        raise ManifestError("entry 必须是插件目录内的相对 .py 路径")
    try:
        target = (directory / relative).resolve(strict=True)
        if not target.is_relative_to(directory.resolve()):
            raise ManifestError("entry 指到插件目录外")
        if not target.is_file():
            raise ManifestError("entry 必须指向普通文件")
    except (OSError, RuntimeError, UnicodeError):
        raise ManifestError("entry 无法访问或文件不存在") from None
    return entry


def _load_manifest(path: Path, reserved: dict[str, set[str]], *, package: bool = False) -> Manifest:
    data = _mapping(_read_manifest(path), "plugin.yaml", {
        "name", "version", "description", "api_version", "entry", "provides", "requires", "settings",
    })
    name = _string(data, "name")
    if _NAME.fullmatch(name) is None:
        raise ManifestError("name 格式无效")
    version = _string(data, "version")
    description = _string(data, "description")
    if len(description) > 200 or description.splitlines() != [description]:
        raise ManifestError("description 必须为一行且最长 200 字符")
    api_version = data.get("api_version")
    if type(api_version) is not int or api_version != API_VERSION:
        raise ManifestError(f"api_version 必须为整数 {API_VERSION}")
    if package and "entry" in data:
        raise ManifestError("已安装包的清单不能设置 entry")
    entry = "" if package else _directory_entry(path.parent, data)
    provides = _mapping(data.get("provides", {}), "provides", {"tools", "commands", "channels", "hooks"})
    requires = _mapping(data.get("requires", {}), "requires", {"env"})
    return Manifest(
        name, version, description, api_version, entry,
        _names(provides, "provides.tools", _SYMBOL, reserved=reserved["tools"]),
        _names(provides, "provides.commands", _SYMBOL, reserved=reserved["commands"]),
        _names(provides, "provides.channels", _CHANNEL, reserved=reserved["channels"]),
        _names(provides, "provides.hooks", _SYMBOL, allowed=_HOOKS),
        _names(requires, "requires.env", _ENV),
        _names(data, "settings", _SYMBOL),
    )


def load_manifest(path: Path) -> Manifest:
    from pion_agent.plugins.discovery import _reserved_names

    return _load_manifest(path, _reserved_names())
