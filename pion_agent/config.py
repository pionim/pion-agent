import datetime
import fcntl
import os
import re
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from difflib import get_close_matches
from io import StringIO
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import yaml

from pion_agent.apikeys import redactable_values
from pion_agent.errors import UserFacingError
from pion_agent.i18n import Lang, resolve_language, t
from pion_agent.mcp.config import (
    McpServerConfig,
    parse_mcp_servers,
    referenced_variables,
)
from pion_agent.paths import DEFAULT_PROFILE, PROFILE_NAME_PATTERN, Home


@dataclass(frozen=True)
class ModelInfo:
    context_window: int = 128000
    vision: bool = False


DEFAULT_MODEL_READ_TIMEOUT = 900


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    base_url: str
    api_key_env: str
    models: dict[str, ModelInfo]
    read_timeout: int = DEFAULT_MODEL_READ_TIMEOUT


@dataclass(frozen=True)
class ModelRef:
    provider: str
    model: str


@dataclass(frozen=True)
class PionChannelConfig:
    enabled: bool = False
    mode: Literal["poll", "webhook"] = "poll"
    webhook_host: str = "127.0.0.1"
    webhook_port: int = 8644
    webhook_path: str = "/pion/webhook"
    allow_users: tuple[str, ...] = ()
    allow_groups: tuple[str, ...] = ()


@dataclass(frozen=True)
class TelegramChannelConfig:
    enabled: bool = False
    mode: Literal["poll", "webhook"] = "poll"
    api_base: str = "https://api.telegram.org"
    webhook_host: str = "127.0.0.1"
    webhook_port: int = 8645
    webhook_path: str = "/telegram/webhook"
    webhook_url: str | None = None
    allow_users: tuple[str, ...] = ()
    allow_groups: tuple[str, ...] = ()


@dataclass(frozen=True)
class FeishuChannelConfig:
    enabled: bool = False
    domain: Literal["feishu", "lark"] = "feishu"
    mode: Literal["ws", "webhook"] = "ws"
    api_base: str | None = None
    webhook_host: str = "127.0.0.1"
    webhook_port: int = 8646
    webhook_path: str = "/feishu/webhook"
    allow_users: tuple[str, ...] = ()
    allow_groups: tuple[str, ...] = ()

    @property
    def base_url(self) -> str:
        if self.api_base is not None:
            return self.api_base
        if self.domain == "lark":
            return "https://open.larksuite.com"
        return "https://open.feishu.cn"


@dataclass(frozen=True)
class ApiChannelConfig:
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8642
    model_name: str = "pion-agent"
    tool_progress: bool = True


@dataclass(frozen=True)
class WebSearchConfig:
    provider: Literal["searxng", "brave"]
    base_url: str | None
    api_key_env: str | None


@dataclass(frozen=True)
class SkillSource:
    name: str
    url: str = field(repr=False)
    path: str = ""
    ref: str | None = None


DEFAULT_SKILL_SOURCES: tuple[SkillSource, ...] = (
    SkillSource("skills", "https://github.com/anthropics/skills.git"),
)


@dataclass(frozen=True)
class Config:
    providers: dict[str, ProviderConfig]
    chat: ModelRef | None
    fallback: ModelRef | None
    max_iterations: int = 90
    show_reasoning: bool = False
    pion: PionChannelConfig = field(default_factory=PionChannelConfig)
    home_chat: tuple[str, str] | None = None
    raw: dict = field(default_factory=dict, repr=False)
    owner_toolsets: tuple[str, ...] | None = None
    restricted_toolsets: tuple[str, ...] = ("web",)
    approvals_mode: Literal["on", "off"] = "on"
    approvals_timeout: int = 300
    approvals_always_allow: tuple[str, ...] = ()
    terminal_cwd: str | None = None
    terminal_timeout: int = 180
    terminal_max_timeout: int = 600
    web_search: WebSearchConfig | None = None
    web_allow_private_hosts: bool = False
    media_max_inbound_bytes: int = 20 * 1024 * 1024
    auxiliary: ModelRef | None = None
    memory_char_limit: int = 2200
    user_char_limit: int = 1375
    compression_enabled: bool = True
    compression_threshold: float = 0.75
    compression_tail_ratio: float = 0.2
    compression_prepare: bool = False
    group_toolsets: dict[str, tuple[str, ...]] = field(default_factory=dict)
    telegram: TelegramChannelConfig = field(default_factory=TelegramChannelConfig)
    feishu: FeishuChannelConfig = field(default_factory=FeishuChannelConfig)
    api: ApiChannelConfig = field(default_factory=ApiChannelConfig)
    timezone: str | None = None
    cron_enabled: bool = True
    cron_tick_seconds: int = 30
    cron_stagger_seconds: int = 0
    cron_max_parallel: int = 3
    cron_max_jobs: int = 200
    delegation_max_concurrent: int = 3
    delegation_max_iterations: int = 50
    delegation_timeout: int = 900
    code_timeout: int = 300
    code_max_tool_calls: int = 50
    code_max_output_chars: int = 50000
    mcp_servers: dict[str, McpServerConfig] = field(default_factory=dict, repr=False)
    hooks_timeout: float = 5.0
    plugins_enabled: tuple[str, ...] = ()
    plugins_config: dict[str, dict] = field(default_factory=dict)
    image_model: ModelRef | None = None
    transcription_model: ModelRef | None = None
    speech_model: ModelRef | None = None
    image_size: str = "1024x1024"
    image_timeout: int = 180
    voice_name: str = "alloy"
    voice_format: Literal["mp3", "opus", "wav"] = "mp3"
    voice_auto_reply: Literal["off", "on", "voice"] = "off"
    voice_max_chars: int = 4000
    voice_language: str | None = None
    voice_timeout: int = 120
    browser_headless: bool = True
    browser_idle_timeout: int = 600
    browser_max_contexts: int = 3
    browser_persist_login: bool = False
    browser_navigation_timeout: int = 30
    browser_executable_path: str | None = None
    skill_sources: tuple[SkillSource, ...] = DEFAULT_SKILL_SOURCES
    kanban_dispatch: bool = True
    kanban_dispatch_interval: int = 30
    kanban_max_workers: int = 3
    kanban_failure_limit: int = 3
    kanban_heartbeat_timeout: int = 300
    kanban_max_runtime: int = 3600
    kanban_auto_review: bool = False
    kanban_reviewer: str | None = None
    kanban_subscribe_mode: Literal["notify", "wake", "both"] = "notify"
    kanban_notify_interval: int = 10
    unknown_keys: tuple[str, ...] = field(default=(), repr=False)
    language: Lang | None = None
    skills_allow: tuple[str, ...] | None = None
    skills_subagent: tuple[str, ...] | None = None
    has_group_defaults: bool = False
    group_default_toolsets: tuple[str, ...] | None = None
    group_default_skills: tuple[str, ...] | None = None
    group_skills: dict[str, tuple[str, ...]] = field(default_factory=dict)
    dm_skills: dict[str, tuple[str, ...]] = field(default_factory=dict)


def group_toolsets_for(config: Config, channel: str, chat_id: str) -> tuple[str, ...]:
    default = config.group_default_toolsets
    if default is None:
        default = config.restricted_toolsets
    return config.group_toolsets.get(f"{channel}:{chat_id}", default)


# 与解析器同步，由配置参考中的完整示例校验。None 键表示用户自定义的名字。
_MODEL_REF_KEYS = dict.fromkeys(("provider", "model"))
_WEBHOOK_KEYS = dict.fromkeys(("host", "port", "path"))
_POLL_CHANNEL_KEYS = dict.fromkeys(("enabled", "mode", "allow_users", "allow_groups"))
_CONFIG_KEYS = {
    "providers": {None: {
        "base_url": None,
        "api_key_env": None,
        "read_timeout": None,
        "models": {None: dict.fromkeys(("context_window", "vision"))},
    }},
    "models": dict.fromkeys(
        ("chat", "fallback", "auxiliary", "image", "transcription", "speech"), _MODEL_REF_KEYS,
    ),
    "channels": {
        "pion": dict(_POLL_CHANNEL_KEYS, webhook=_WEBHOOK_KEYS),
        "telegram": dict(
            _POLL_CHANNEL_KEYS, api_base=None, webhook=dict(_WEBHOOK_KEYS, public_url=None),
        ),
        "feishu": dict(_POLL_CHANNEL_KEYS, api_base=None, domain=None, webhook=_WEBHOOK_KEYS),
        "api": dict.fromkeys(("enabled", "host", "port", "model_name", "tool_progress")),
    },
    "home_chat": dict.fromkeys(("channel", "chat_id")),
    "agent": dict.fromkeys(("max_iterations", "show_reasoning")),
    "tools": dict.fromkeys(("owner", "restricted")),
    "groups": {None: {"toolsets": None, "skills": None}},
    "group_defaults": dict.fromkeys(("toolsets", "skills")),
    "dms": {None: {"skills": None}},
    "approvals": dict.fromkeys(("mode", "timeout_seconds", "always_allow")),
    "terminal": dict.fromkeys(("cwd", "timeout", "max_timeout")),
    "web": {
        "allow_private_hosts": None,
        "search": dict.fromkeys(("provider", "base_url", "api_key_env")),
    },
    "media": {"max_inbound_bytes": None},
    "image": dict.fromkeys(("size", "timeout")),
    "voice": dict.fromkeys((
        "speech_voice", "speech_format", "auto_reply", "max_speech_chars", "language", "timeout",
    )),
    "browser": dict.fromkeys((
        "headless", "idle_timeout", "max_contexts", "persist_login", "navigation_timeout",
        "executable_path",
    )),
    "kanban": dict.fromkeys((
        "dispatch_in_gateway", "dispatch_interval", "max_workers", "failure_limit",
        "heartbeat_timeout", "max_runtime", "auto_review", "reviewer", "subscribe_mode",
        "notify_interval",
    )),
    "memory": dict.fromkeys(("memory_char_limit", "user_char_limit")),
    "compression": dict.fromkeys(("enabled", "threshold", "tail_ratio", "prepare")),
    "cron": dict.fromkeys(("enabled", "tick_seconds", "stagger_seconds", "max_parallel", "max_jobs")),
    "timezone": None,
    "language": None,
    "delegation": dict.fromkeys(("max_concurrent", "max_iterations", "timeout")),
    "code_execution": dict.fromkeys(("timeout", "max_tool_calls", "max_output_chars")),
    "hooks": {"timeout": None},
    "plugins": dict.fromkeys(("enabled", "config")),
    "skills": {
        "sources": [dict.fromkeys(("name", "repo", "path", "ref"))],
        "allow": None,
        "subagent": None,
    },
    "mcp_servers": None,  # parse_mcp_servers 已拒绝未知键。
}


def _unknown_config_entries(value: Any, keys: Any, prefix: str = ""):
    if isinstance(keys, list) and isinstance(value, list):
        for item in value:
            yield from _unknown_config_entries(item, keys[0], prefix)
    elif isinstance(keys, dict) and isinstance(value, dict):
        for key, item in value.items():
            if key in keys or None in keys:
                yield from _unknown_config_entries(item, keys.get(key, keys.get(None)), f"{prefix}{key}.")
            else:
                yield prefix, key, keys


def _config_key_suggestion(key: str, siblings: dict) -> str | None:
    for name, children in siblings.items():
        if isinstance(children, dict) and key.startswith(f"{name}_"):
            child = key[len(name) + 1:]
            if child in children:
                return f"{name}.{child}"
    matches = get_close_matches(key, siblings, n=1, cutoff=0.75)
    return matches[0] if matches else None


def _display_config_path(path: str) -> str:
    return "".join(char if char.isprintable() else ascii(char)[1:-1] for char in path)


def unknown_config_warnings(config: Config) -> tuple[str, ...]:
    if not config.unknown_keys:
        return ()
    lang = resolve_language(config.language)
    messages = {}
    for prefix, key, siblings in _unknown_config_entries(config.raw, _CONFIG_KEYS):
        path = prefix + key
        message = t(lang, "config.unknown_key", path=_display_config_path(path))
        if suggestion := _config_key_suggestion(key, siblings):
            message += t(lang, "config.key_suggestion", path=_display_config_path(prefix + suggestion))
        messages[path] = message
    return tuple(messages[path] for path in config.unknown_keys)


@dataclass(frozen=True)
class ResolvedModel:
    provider: ProviderConfig
    model: str
    info: ModelInfo
    api_key: str = field(repr=False)


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except UnicodeError:
        raise UserFacingError(f"{path.name} 必须使用 UTF-8 编码") from None
    except OSError:
        raise UserFacingError(f"无法读取 {path.name}，请检查文件权限") from None


def _mapping(value: Any, path: str) -> dict:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise UserFacingError(f"{path} 必须是以字符串为键的映射")
    return value


def _section(data: dict, key: str, parent: str = "") -> dict:
    return _mapping(data.get(key, {}), f"{parent}{key}")


def _string(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise UserFacingError(f"{path} 必须是非空字符串")
    return value


def _optional_string(value: Any, path: str) -> str | None:
    return None if value is None else _string(value, path)


def _string_list(value: Any, path: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise UserFacingError(f"{path} 必须是字符串列表")
    return tuple(value)


def _optional_string_list(section: dict, key: str, parent: str) -> tuple[str, ...] | None:
    if key not in section:
        return None
    return _string_list(section[key], f"{parent}.{key}")


def _boolean(value: Any, path: str) -> bool:
    if not isinstance(value, bool):
        raise UserFacingError(f"{path} 必须是布尔值")
    return value


def _positive_int(value: Any, path: str) -> int:
    if type(value) is not int or value <= 0:
        raise UserFacingError(f"{path} 必须是正整数")
    return value


def _nonnegative_int(value: Any, path: str, lang: Lang) -> int:
    if type(value) is not int or value < 0:
        raise UserFacingError(t(lang, "config.nonnegative_int", path=path))
    return value


def _bounded_float(value: Any, path: str, minimum: float, maximum: float) -> float:
    if type(value) not in (int, float) or not minimum <= value <= maximum:
        raise UserFacingError(f"{path} 必须是 {minimum} 到 {maximum} 之间的数值（含端点）")
    return float(value)


def _read_config(home: Home) -> dict:
    try:
        raw = yaml.safe_load(_read_text(home.config_file))
    except yaml.YAMLError as error:
        # 解析器的报错和上下文可能带有文件原文。
        mark = getattr(error, "problem_mark", None)
        location = f"（第 {mark.line + 1} 行）" if mark is not None else ""
        raise UserFacingError(f"config.yaml 格式有误{location}：请检查 YAML 写法") from None
    return {} if raw is None else _mapping(raw, "config.yaml")


def profile_language(home: Home) -> Lang:
    # Help and repair commands must work even when the rest of the configuration is invalid.
    try:
        saved = _read_config(home).get("language")
    except UserFacingError:
        saved = None
    if saved == "en" or saved == "zh":
        return resolve_language(saved)
    return resolve_language()


def _providers(raw: dict) -> dict[str, ProviderConfig]:
    providers = {}
    for name, value in _section(raw, "providers").items():
        path = f"providers.{name}"
        provider = _mapping(value, path)
        base_url = _string(provider.get("base_url"), f"{path}.base_url")
        api_key_env = _string(provider.get("api_key_env"), f"{path}.api_key_env")
        models = {}
        for model, metadata in _section(provider, "models", f"{path}.").items():
            model_path = f"{path}.models.{model}"
            info = {} if metadata is None else _mapping(metadata, model_path)
            models[model] = ModelInfo(
                context_window=_positive_int(
                    info.get("context_window", 128000), f"{model_path}.context_window"
                ),
                vision=_boolean(info.get("vision", False), f"{model_path}.vision"),
            )
        read_timeout = _positive_int(
            provider.get("read_timeout", DEFAULT_MODEL_READ_TIMEOUT), f"{path}.read_timeout",
        )
        providers[name] = ProviderConfig(name, base_url, api_key_env, models, read_timeout)
    return providers


def _model_ref(value: Any, path: str) -> ModelRef | None:
    if value is None:
        return None
    ref = _mapping(value, path)
    return ModelRef(
        provider=_string(ref.get("provider"), f"{path}.provider"),
        model=_string(ref.get("model"), f"{path}.model"),
    )


def _pion_config(raw: dict) -> PionChannelConfig:
    path = "channels.pion"
    pion = _section(_section(raw, "channels"), "pion", "channels.")
    webhook = _section(pion, "webhook", f"{path}.")
    mode = pion.get("mode", "poll")
    if mode not in ("poll", "webhook"):
        raise UserFacingError(f"{path}.mode 必须是 poll 或 webhook")
    return PionChannelConfig(
        enabled=_boolean(pion.get("enabled", False), f"{path}.enabled"),
        mode=mode,
        webhook_host=_string(webhook.get("host", "127.0.0.1"), f"{path}.webhook.host"),
        webhook_port=_positive_int(webhook.get("port", 8644), f"{path}.webhook.port"),
        webhook_path=_string(webhook.get("path", "/pion/webhook"), f"{path}.webhook.path"),
        allow_users=_string_list(pion.get("allow_users", []), f"{path}.allow_users"),
        allow_groups=_string_list(pion.get("allow_groups", []), f"{path}.allow_groups"),
    )


def _telegram_config(raw: dict) -> TelegramChannelConfig:
    path = "channels.telegram"
    telegram = _section(_section(raw, "channels"), "telegram", "channels.")
    webhook = _section(telegram, "webhook", f"{path}.")
    mode = telegram.get("mode", "poll")
    if mode not in ("poll", "webhook"):
        raise UserFacingError(f"{path}.mode 必须是 poll 或 webhook")
    webhook_url = _optional_string(webhook.get("public_url"), f"{path}.webhook.public_url")
    if mode == "webhook" and webhook_url is None:
        raise UserFacingError(f"{path}.webhook.public_url 在 webhook 模式下必须配置")
    return TelegramChannelConfig(
        enabled=_boolean(telegram.get("enabled", False), f"{path}.enabled"),
        mode=mode,
        api_base=_string(telegram.get("api_base", "https://api.telegram.org"), f"{path}.api_base"),
        webhook_host=_string(webhook.get("host", "127.0.0.1"), f"{path}.webhook.host"),
        webhook_port=_positive_int(webhook.get("port", 8645), f"{path}.webhook.port"),
        webhook_path=_string(webhook.get("path", "/telegram/webhook"), f"{path}.webhook.path"),
        webhook_url=webhook_url,
        allow_users=_string_list(telegram.get("allow_users", []), f"{path}.allow_users"),
        allow_groups=_string_list(telegram.get("allow_groups", []), f"{path}.allow_groups"),
    )


def _feishu_config(raw: dict) -> FeishuChannelConfig:
    path = "channels.feishu"
    feishu = _section(_section(raw, "channels"), "feishu", "channels.")
    webhook = _section(feishu, "webhook", f"{path}.")
    domain = feishu.get("domain", "feishu")
    if domain not in ("feishu", "lark"):
        raise UserFacingError(f"{path}.domain 必须是 feishu 或 lark")
    mode = feishu.get("mode", "ws")
    if mode not in ("ws", "webhook"):
        raise UserFacingError(f"{path}.mode 必须是 ws 或 webhook")
    return FeishuChannelConfig(
        enabled=_boolean(feishu.get("enabled", False), f"{path}.enabled"),
        domain=domain,
        mode=mode,
        api_base=_optional_string(feishu.get("api_base"), f"{path}.api_base"),
        webhook_host=_string(webhook.get("host", "127.0.0.1"), f"{path}.webhook.host"),
        webhook_port=_positive_int(webhook.get("port", 8646), f"{path}.webhook.port"),
        webhook_path=_string(webhook.get("path", "/feishu/webhook"), f"{path}.webhook.path"),
        allow_users=_string_list(feishu.get("allow_users", []), f"{path}.allow_users"),
        allow_groups=_string_list(feishu.get("allow_groups", []), f"{path}.allow_groups"),
    )


def _api_config(raw: dict) -> ApiChannelConfig:
    section = _section(_section(raw, "channels"), "api", "channels.")
    defaults = ApiChannelConfig()
    port = section.get("port", defaults.port)
    if type(port) is not int or not 0 <= port <= 65535:
        raise UserFacingError("channels.api.port 必须是 0 至 65535 之间的整数")
    return ApiChannelConfig(
        enabled=_boolean(section.get("enabled", defaults.enabled), "channels.api.enabled"),
        host=_string(section.get("host", defaults.host), "channels.api.host"),
        port=port,
        model_name=_string(section.get("model_name", defaults.model_name), "channels.api.model_name"),
        tool_progress=_boolean(
            section.get("tool_progress", defaults.tool_progress), "channels.api.tool_progress",
        ),
    )


def _web_search(value: Any) -> WebSearchConfig | None:
    if value is None:
        return None
    search = _mapping(value, "web.search")
    provider = search.get("provider")
    if provider not in ("searxng", "brave"):
        raise UserFacingError("web.search.provider 必须是 searxng 或 brave")
    base_url = _optional_string(search.get("base_url"), "web.search.base_url")
    if base_url is not None:
        error = "web.search.base_url 必须是带主机名的 HTTP 或 HTTPS 地址，且不得包含认证信息、查询或片段"
        try:
            url = httpx.URL(base_url)
        except httpx.InvalidURL:
            raise UserFacingError(error) from None
        if (
            url.scheme not in ("http", "https") or not url.host or url.userinfo
            or (url.port is not None and not 1 <= url.port <= 65535)
            or any(char.isspace() or char in "\\?#" for char in base_url)
        ):
            raise UserFacingError(error)
    api_key_env = _optional_string(search.get("api_key_env"), "web.search.api_key_env")
    return WebSearchConfig(provider=provider, base_url=base_url, api_key_env=api_key_env)


def _configured_timezone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise UserFacingError("timezone 必须是有效的 IANA 时区名称") from None


def resolve_timezone(config: Config) -> datetime.tzinfo:
    if config.timezone is not None:
        return _configured_timezone(config.timezone)

    # 优先读取完整的时区规则，保留未来日期的夏令时变化。
    local = os.environ.get("TZ")
    try:
        if local is not None:
            return ZoneInfo(local.removeprefix(":"))
        with Path("/etc/localtime").open("rb") as tzfile:
            return ZoneInfo.from_file(tzfile)
    except (OSError, ValueError, ZoneInfoNotFoundError):
        return datetime.datetime.now().astimezone().tzinfo or datetime.UTC


def _skill_sources(raw: dict) -> tuple[SkillSource, ...]:
    from pion_agent.skillhub.target import parse_target

    skills = _section(raw, "skills")
    if "sources" not in skills:
        return DEFAULT_SKILL_SOURCES
    entries = skills["sources"]
    if not isinstance(entries, list):
        raise UserFacingError("skills.sources 必须是列表")
    sources: dict[str, SkillSource] = {}
    for entry in entries:
        if isinstance(entry, str):
            source = parse_target(entry)
        else:
            item = _mapping(entry, "skills.sources 的条目")
            name = _string(item.get("name"), "skills.sources.name")
            path = item.get("path", "")
            if not isinstance(path, str):
                raise UserFacingError("skills.sources.path 必须是字符串")
            parsed = parse_target(
                _string(item.get("repo"), "skills.sources.repo"),
                path=path if "path" in item else None,
                ref=_optional_string(item.get("ref"), "skills.sources.ref"),
            )
            source = SkillSource(name, parsed.url, parsed.path, parsed.ref)
        if source.name in sources:
            raise UserFacingError("skills.sources 不能包含重复名字")
        sources[source.name] = source
    return tuple(sources.values())


def load_config(home: Home) -> Config:
    return _parse_config(home, _read_config(home))


def _parse_config(home: Home, raw: dict) -> Config:
    plugins = _section(raw, "plugins")
    plugins_enabled = _string_list(plugins.get("enabled", []), "plugins.enabled")
    if len(set(plugins_enabled)) != len(plugins_enabled):
        raise UserFacingError("plugins.enabled 不能包含重复名字")
    plugins_config = _section(plugins, "config", "plugins.")
    for name, value in plugins_config.items():
        if not isinstance(value, dict):
            raise UserFacingError(f"plugins.config.{name} 必须是映射")
    models = _section(raw, "models")
    agent = _section(raw, "agent")
    tools = _section(raw, "tools")
    approvals = _section(raw, "approvals")
    terminal = _section(raw, "terminal")
    web = _section(raw, "web")
    media = _section(raw, "media")
    image = _section(raw, "image")
    voice = _section(raw, "voice")
    browser = _section(raw, "browser")
    kanban = _section(raw, "kanban")
    reviewer = _optional_string(kanban.get("reviewer"), "kanban.reviewer")
    if reviewer is not None and PROFILE_NAME_PATTERN.fullmatch(reviewer) is None:
        raise UserFacingError("kanban.reviewer 必须是合法的 profile 名")
    subscribe_mode = kanban.get("subscribe_mode", "notify")
    if subscribe_mode not in ("notify", "wake", "both"):
        raise UserFacingError("kanban.subscribe_mode 必须是 notify、wake 或 both")
    voice_format = voice.get("speech_format", "mp3")
    if voice_format not in ("mp3", "opus", "wav"):
        raise UserFacingError("voice.speech_format 必须是 mp3、opus 或 wav")
    voice_auto_reply = voice.get("auto_reply", "off")
    if isinstance(voice_auto_reply, bool):
        voice_auto_reply = "on" if voice_auto_reply else "off"
    if voice_auto_reply not in ("off", "on", "voice"):
        raise UserFacingError("voice.auto_reply 必须是 off、on 或 voice")
    memory = _section(raw, "memory")
    compression = _section(raw, "compression")
    cron = _section(raw, "cron")
    delegation = _section(raw, "delegation")
    code_execution = _section(raw, "code_execution")
    hooks_timeout = _section(raw, "hooks").get("timeout", 5.0)
    if type(hooks_timeout) not in (int, float) or not 0 < hooks_timeout <= sys.float_info.max:
        raise UserFacingError("hooks.timeout 必须是有限的正数")
    timezone = _optional_string(raw.get("timezone"), "timezone")
    if timezone is not None:
        _configured_timezone(timezone)
    language = raw.get("language")
    if "language" in raw and language not in ("en", "zh"):
        raise UserFacingError("language 必须是 en 或 zh")
    compression_enabled = compression.get("enabled", True)
    if compression_enabled in ("on", "off"):
        compression_enabled = compression_enabled == "on"
    owner = tools.get("owner")
    approvals_mode = approvals.get("mode", "on")
    if isinstance(approvals_mode, bool):
        approvals_mode = "on" if approvals_mode else "off"
    if approvals_mode not in ("on", "off"):
        raise UserFacingError("approvals.mode 必须是 on 或 off")
    home_chat = None
    if raw.get("home_chat") is not None:
        chat = _section(raw, "home_chat")
        home_chat = (
            _string(chat.get("channel"), "home_chat.channel"),
            _string(chat.get("chat_id"), "home_chat.chat_id"),
        )
    groups = _section(raw, "groups")
    has_group_defaults = "group_defaults" in raw
    group_defaults = _section(raw, "group_defaults") if raw.get("group_defaults") is not None else {}
    skills = _section(raw, "skills")
    group_toolsets = {}
    group_skills = {}
    for name, value in groups.items():
        path = f"groups.{name}"
        group = _mapping(value, path)
        if "toolsets" in group:
            group_toolsets[name] = _string_list(group["toolsets"], f"{path}.toolsets")
        if "skills" in group:
            group_skills[name] = _string_list(group["skills"], f"{path}.skills")
    dm_skills = {}
    for name, value in _section(raw, "dms").items():
        path = f"dms.{name}"
        dm = _mapping(value, path)
        if "skills" in dm:
            dm_skills[name] = _string_list(dm["skills"], f"{path}.skills")
    return Config(
        skill_sources=_skill_sources(raw),
        skills_allow=_optional_string_list(skills, "allow", "skills"),
        skills_subagent=_optional_string_list(skills, "subagent", "skills"),
        has_group_defaults=has_group_defaults,
        group_default_toolsets=_optional_string_list(group_defaults, "toolsets", "group_defaults"),
        group_default_skills=_optional_string_list(group_defaults, "skills", "group_defaults"),
        group_skills=group_skills,
        dm_skills=dm_skills,
        kanban_dispatch=_boolean(
            kanban.get("dispatch_in_gateway", home.profile == DEFAULT_PROFILE), "kanban.dispatch_in_gateway",
        ),
        kanban_dispatch_interval=_positive_int(
            kanban.get("dispatch_interval", 30), "kanban.dispatch_interval",
        ),
        kanban_max_workers=_positive_int(
            kanban.get("max_workers", 3), "kanban.max_workers",
        ),
        kanban_failure_limit=_positive_int(
            kanban.get("failure_limit", 3), "kanban.failure_limit",
        ),
        kanban_heartbeat_timeout=_positive_int(
            kanban.get("heartbeat_timeout", 300), "kanban.heartbeat_timeout",
        ),
        kanban_max_runtime=_positive_int(
            kanban.get("max_runtime", 3600), "kanban.max_runtime",
        ),
        kanban_auto_review=_boolean(
            kanban.get("auto_review", False), "kanban.auto_review",
        ),
        kanban_reviewer=reviewer,
        kanban_subscribe_mode=subscribe_mode,
        kanban_notify_interval=_positive_int(
            kanban.get("notify_interval", 10), "kanban.notify_interval",
        ),
        mcp_servers=parse_mcp_servers(raw.get("mcp_servers", {})),
        group_toolsets=group_toolsets,
        plugins_enabled=plugins_enabled,
        plugins_config=plugins_config,
        providers=_providers(raw),
        chat=_model_ref(models.get("chat"), "models.chat"),
        fallback=_model_ref(models.get("fallback"), "models.fallback"),
        max_iterations=_positive_int(agent.get("max_iterations", 90), "agent.max_iterations"),
        show_reasoning=_boolean(agent.get("show_reasoning", False), "agent.show_reasoning"),
        pion=_pion_config(raw),
        telegram=_telegram_config(raw),
        feishu=_feishu_config(raw),
        api=_api_config(raw),
        home_chat=home_chat,
        raw=raw,
        owner_toolsets=None if owner is None else _string_list(owner, "tools.owner"),
        restricted_toolsets=_string_list(tools.get("restricted", ["web"]), "tools.restricted"),
        approvals_mode=approvals_mode,
        approvals_timeout=_positive_int(
            approvals.get("timeout_seconds", 300), "approvals.timeout_seconds",
        ),
        approvals_always_allow=_string_list(
            approvals.get("always_allow", []), "approvals.always_allow",
        ),
        terminal_cwd=_optional_string(terminal.get("cwd"), "terminal.cwd"),
        terminal_timeout=_positive_int(terminal.get("timeout", 180), "terminal.timeout"),
        terminal_max_timeout=_positive_int(
            terminal.get("max_timeout", 600), "terminal.max_timeout",
        ),
        web_search=_web_search(web.get("search")),
        web_allow_private_hosts=_boolean(
            web.get("allow_private_hosts", False), "web.allow_private_hosts",
        ),
        media_max_inbound_bytes=_positive_int(
            media.get("max_inbound_bytes", 20 * 1024 * 1024), "media.max_inbound_bytes",
        ),
        auxiliary=_model_ref(models.get("auxiliary"), "models.auxiliary"),
        image_model=_model_ref(models.get("image"), "models.image"),
        transcription_model=_model_ref(models.get("transcription"), "models.transcription"),
        speech_model=_model_ref(models.get("speech"), "models.speech"),
        image_size=_string(image.get("size", "1024x1024"), "image.size"),
        image_timeout=_positive_int(image.get("timeout", 180), "image.timeout"),
        voice_name=_string(voice.get("speech_voice", "alloy"), "voice.speech_voice"),
        voice_format=voice_format,
        voice_auto_reply=voice_auto_reply,
        voice_max_chars=_positive_int(voice.get("max_speech_chars", 4000), "voice.max_speech_chars"),
        voice_language=_optional_string(voice.get("language"), "voice.language"),
        voice_timeout=_positive_int(voice.get("timeout", 120), "voice.timeout"),
        browser_headless=_boolean(browser.get("headless", True), "browser.headless"),
        browser_idle_timeout=_positive_int(browser.get("idle_timeout", 600), "browser.idle_timeout"),
        browser_max_contexts=_positive_int(browser.get("max_contexts", 3), "browser.max_contexts"),
        browser_persist_login=_boolean(browser.get("persist_login", False), "browser.persist_login"),
        browser_navigation_timeout=_positive_int(
            browser.get("navigation_timeout", 30), "browser.navigation_timeout",
        ),
        browser_executable_path=_optional_string(
            browser.get("executable_path"), "browser.executable_path",
        ),
        memory_char_limit=_positive_int(
            memory.get("memory_char_limit", 2200), "memory.memory_char_limit",
        ),
        user_char_limit=_positive_int(
            memory.get("user_char_limit", 1375), "memory.user_char_limit",
        ),
        compression_enabled=_boolean(compression_enabled, "compression.enabled"),
        compression_prepare=_boolean(compression.get("prepare", False), "compression.prepare"),
        compression_threshold=_bounded_float(
            compression.get("threshold", 0.75), "compression.threshold", 0.3, 0.95,
        ),
        compression_tail_ratio=_bounded_float(
            compression.get("tail_ratio", 0.2), "compression.tail_ratio", 0.05, 0.5,
        ),
        timezone=timezone,
        language=language,
        cron_enabled=_boolean(cron.get("enabled", True), "cron.enabled"),
        cron_tick_seconds=_positive_int(cron.get("tick_seconds", 30), "cron.tick_seconds"),
        cron_stagger_seconds=_nonnegative_int(
            cron.get("stagger_seconds", 0), "cron.stagger_seconds", resolve_language(language),
        ),
        cron_max_parallel=_positive_int(cron.get("max_parallel", 3), "cron.max_parallel"),
        cron_max_jobs=_positive_int(cron.get("max_jobs", 200), "cron.max_jobs"),
        delegation_max_concurrent=_positive_int(
            delegation.get("max_concurrent", 3), "delegation.max_concurrent",
        ),
        delegation_max_iterations=_positive_int(
            delegation.get("max_iterations", 50), "delegation.max_iterations",
        ),
        delegation_timeout=_positive_int(delegation.get("timeout", 900), "delegation.timeout"),
        code_timeout=_positive_int(code_execution.get("timeout", 300), "code_execution.timeout"),
        code_max_tool_calls=_positive_int(
            code_execution.get("max_tool_calls", 50), "code_execution.max_tool_calls",
        ),
        code_max_output_chars=_positive_int(
            code_execution.get("max_output_chars", 50000), "code_execution.max_output_chars",
        ),
        hooks_timeout=float(hooks_timeout),
        unknown_keys=tuple(sorted({
            prefix + key for prefix, key, _ in _unknown_config_entries(raw, _CONFIG_KEYS)
        })),
    )


def _secret_name(line: str) -> str | None:
    name, equals, _ = line.partition("=")
    name = name.strip()
    if equals and name and not name.startswith("#"):
        return name
    return None


def load_env_file(home: Home) -> dict[str, str]:
    secrets = {}
    for line in _read_text(home.env_file).split("\n"):
        name = _secret_name(line)
        if name is not None:
            secrets[name] = line.partition("=")[2]
    return secrets


class _SecretLookup(dict[str, str]):
    def __init__(self, env_file: dict[str, str]):
        super().__init__(env_file | os.environ)
        self.env_file = env_file


def load_secrets(home: Home) -> dict[str, str]:
    return _SecretLookup(load_env_file(home))


def plugin_secret_names(home: Home, config: Config) -> set[str]:
    if not config.plugins_enabled:
        return set()
    from pion_agent.plugins.discovery import discover

    manifests = {item.name: item for item in reversed(discover(home))}
    return {
        key for name in config.plugins_enabled
        if (item := manifests.get(name)) is not None and not item.problem and item.manifest
        for key in item.manifest.env
    }


def secret_environment_names(config: Config, plugin_env: Iterable[str] = ()) -> set[str]:
    names = {
        "PION_BOT_TOKEN", "PION_WEBHOOK_SECRET",
        "TELEGRAM_BOT_TOKEN", "TELEGRAM_WEBHOOK_SECRET",
        "FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_VERIFICATION_TOKEN", "FEISHU_ENCRYPT_KEY",
        *plugin_env,
    }
    names.update(provider.api_key_env for provider in config.providers.values())
    names.update(referenced_variables(config.mcp_servers))
    if config.web_search and config.web_search.api_key_env:
        names.add(config.web_search.api_key_env)
    return names


def redaction_values(
    home: Home, config: Config, secrets: Mapping[str, str] | None = None,
    *, plugin_env: Iterable[str] | None = None,
) -> frozenset[str]:
    """使用与密钥查找一致的快照，并保留被进程环境覆盖的文件值。"""
    if secrets is None:
        secrets = load_secrets(home)
    env_file = secrets.env_file if isinstance(secrets, _SecretLookup) else load_env_file(home)
    if plugin_env is None:
        plugin_env = plugin_secret_names(home, config)
    names = secret_environment_names(config, plugin_env)
    return redactable_values((*env_file.values(), *(secrets.get(name, "") for name in names)))


def _write_text(home: Home, path: Path, text: str) -> None:
    temporary = None
    try:
        home.ensure()
        # 临时文件从创建起即为 0600，写完后在同一目录原子替换。
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False,
        ) as file:
            temporary = Path(file.name)
            os.fchmod(file.fileno(), 0o600)
            file.write(text)
        temporary.replace(path)
    except (OSError, UnicodeError):
        raise UserFacingError(f"无法写入 {path.name}，请检查目录权限、磁盘空间和编码") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def set_secret(home: Home, name: str, value: str) -> None:
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) is None:
        raise UserFacingError("密钥的环境变量名必须以字母或下划线开头，且只能包含字母、数字和下划线")
    if any(character in value for character in ("\r", "\n", "\0")):
        raise UserFacingError("密钥值不能包含换行或空字符")

    with _config_lock(home, home.env_file):
        before = _read_text(home.env_file)
        lines = []
        replacement = f"{name}={value}"
        replaced = False
        for line in StringIO(before):
            if _secret_name(line) != name:
                lines.append(line)
            elif not replaced:
                lines.append(f"{replacement}\n")
                replaced = True
        text = "".join(lines)
        if not replaced:
            if text and not text.endswith("\n"):
                text += "\n"
            text += f"{replacement}\n"
        if text != before:
            _write_text(home, home.env_file, text)


_UNCONDITIONAL = object()


def update_config(home: Home, path: str, value: Any, *, expected: Any = _UNCONDITIONAL) -> None:
    def replace_value(current):
        if expected is not _UNCONDITIONAL and current != expected:
            raise UserFacingError(f"{path} 已被其他操作修改")
        return value

    modify_config(home, path, replace_value)


def modify_config(home: Home, path: str, modify: Callable[[Any], Any]) -> Any:
    """Compute a replacement under the write lock without mutating the input."""
    keys = path.split(".")
    if not all(keys):
        raise UserFacingError("配置路径不能包含空键")

    with _config_transaction(home) as raw:
        updated = raw.copy()
        parent = updated
        for index, key in enumerate(keys[:-1], start=1):
            # YAML 别名可能让多个键共享同一个映射。
            child = _mapping(parent.get(key, {}), ".".join(keys[:index])).copy()
            parent[key] = child
            parent = child
        key = keys[-1]
        value = modify(parent.get(key))
        if key in parent and _dump_config(parent[key]) == _dump_config(value):
            return value
        parent[key] = value
        raw.update(updated)
        return value


def set_skill_grant(
    home: Home, scope: str, key: str | None,
    names: list[str] | None | Callable[[Config], list[str]],
) -> list[str] | None:
    with _config_transaction(home) as raw:
        if callable(names):
            names = names(_parse_config(home, raw))
        if scope in ("group", "dm"):
            if key is None:
                raise UserFacingError("请指定渠道:chat_id")
            section_name = "groups" if scope == "group" else "dms"
            section = _section(raw, section_name).copy()
            entry = _section(section, key, f"{section_name}.").copy()
            if names is None:
                entry.pop("skills", None)
            else:
                entry["skills"] = names
            if entry:
                section[key] = entry
            else:
                section.pop(key, None)
        else:
            section_name, field_name = {
                "global": ("skills", "allow"),
                "subagent": ("skills", "subagent"),
                "group-default": ("group_defaults", "skills"),
            }[scope]
            section = (
                {} if section_name == "group_defaults" and raw.get(section_name) is None
                else _section(raw, section_name).copy()
            )
            if names is None:
                section.pop(field_name, None)
            else:
                section[field_name] = names
        if section_name == "group_defaults" and not section:
            raw.pop(section_name, None)
        elif section != raw.get(section_name, {}) and (section or section_name in raw):
            raw[section_name] = section
        return names


def select_model(home: Home, target: str, ref: ModelRef) -> None:
    with _config_transaction(home) as raw:
        providers = _section(raw, "providers").copy()
        if ref.provider not in providers:
            raise UserFacingError(f"不存在的服务商：{ref.provider}")
        provider = _section(providers, ref.provider, "providers.").copy()
        models = _section(provider, "models", f"providers.{ref.provider}.").copy()
        if ref.model not in models:
            models[ref.model] = None
            provider["models"] = models
            providers[ref.provider] = provider
            raw["providers"] = providers

        selections = _section(raw, "models").copy()
        selection = {"provider": ref.provider, "model": ref.model}
        if selections.get(target) != selection:
            selections[target] = selection
            raw["models"] = selections


@contextmanager
def _config_lock(home: Home, path: Path) -> Iterator[None]:
    try:
        home.ensure()
        # 锁住目录，原子替换文件时锁仍然有效。
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)
    except OSError:
        raise UserFacingError(f"无法保存 {path.name}，请检查目录权限和磁盘空间") from None


@contextmanager
def _config_transaction(home: Home) -> Iterator[dict]:
    with _config_lock(home, home.config_file):
        raw = _read_config(home)
        before = _dump_config(raw)
        yield raw
        after = _dump_config(raw)
        if after != before:
            _write_text(home, home.config_file, after)


def _dump_config(raw: Any) -> str:
    try:
        return yaml.safe_dump(raw, allow_unicode=True, sort_keys=False)
    except yaml.YAMLError:
        raise UserFacingError("配置值无法写成 YAML") from None


def resolve_model(config, secrets, ref: ModelRef) -> ResolvedModel:
    provider = config.providers.get(ref.provider)
    if provider is None:
        raise UserFacingError(f"模型引用了不存在的服务商：{ref.provider}")
    api_key = secrets.get(provider.api_key_env)
    if not api_key:
        raise UserFacingError(
            f"服务商 {provider.name} 的密钥没有设置（环境变量 {provider.api_key_env}）"
        )
    info = provider.models.get(ref.model, ModelInfo())
    return ResolvedModel(provider, ref.model, info, api_key)


def resolve_chat_models(config: Config, secrets: dict[str, str]) -> list[ResolvedModel]:
    if config.chat is None:
        raise UserFacingError("还没有配置对话模型，请运行 pion-agent setup")

    models = []
    for role, ref in (("chat", config.chat), ("fallback", config.fallback)):
        if ref is None:
            continue
        if ref.provider not in config.providers:
            raise UserFacingError(f"models.{role} 引用了不存在的服务商：{ref.provider}")
        models.append(resolve_model(config, secrets, ref))
    return models


def chat_context_window(config: Config) -> int:
    ref = config.chat
    if ref is not None:
        provider = config.providers.get(ref.provider)
        if provider is not None:
            info = provider.models.get(ref.model)
            if info is not None:
                return info.context_window
    return ModelInfo().context_window
