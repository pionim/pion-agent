"""插件作者使用的版本化接口。"""

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from pion_agent.agent import TurnContext
from pion_agent.channels.base import (
    Attachment,
    Button,
    Channel,
    Command,
    InboundMessage,
    Interaction,
    MessageHandler,
    Sender,
    StreamHandle,
)
from pion_agent.channels.delivery import (
    DeliveryPart,
    DeliveryReceipt,
    PartialDeliveryError,
    PluginChannel,
)
from pion_agent.errors import UserFacingError
from pion_agent.hooks import (
    DROP,
    Deny,
    PostToolCall,
    PreSend,
    PreToolCall,
    SessionStart,
    TurnEnd,
    TurnStart,
)
from pion_agent.i18n import resolve_language, t
from pion_agent.identity import Role
from pion_agent.plugins.manifest import API_VERSION
from pion_agent.tools.registry import Tool, ToolContext

__all__ = [
    "API_VERSION", "DROP", "Attachment", "Button", "Channel", "Command", "CommandContext",
    "DeliveryPart", "DeliveryReceipt", "Deny", "InboundMessage", "Interaction", "MessageHandler",
    "PartialDeliveryError", "PlatformSettings", "PluginChannel", "PluginContext", "PostToolCall", "PreSend",
    "PreToolCall", "Role", "Sender", "SessionStart", "StreamHandle", "Tool", "ToolContext",
    "TurnContext", "TurnEnd", "TurnStart", "UserFacingError",
]


@dataclass(frozen=True)
class CommandContext:
    name: str
    args: str
    turn: TurnContext
    sender_role: Role


def _readonly(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _readonly(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(map(_readonly, value))
    if isinstance(value, set):
        return frozenset(value)
    return value


@dataclass(frozen=True)
class PlatformSettings:
    config: Mapping
    secrets: Mapping[str, str]


class _RegistrationError(ValueError):
    pass


class PluginContext:
    name: str
    config: Mapping
    secrets: Mapping[str, str]
    logger: logging.Logger

    def __init__(self, manifest, home, config, secrets):
        self.name = manifest.name
        self._manifest = manifest
        self._language = resolve_language(config.language)
        self.config = _readonly(config.plugins_config.get(manifest.name, {}))
        self.secrets = MappingProxyType({key: secrets[key] for key in manifest.env if key in secrets})
        self.logger = logging.getLogger(f"pion_agent.plugins.{manifest.name}")
        self._root = home.root.resolve() / "plugins"
        self._data_dir = home.plugins_dir / manifest.name / "data"
        self._declared = {
            "工具": manifest.tools, "命令": manifest.commands,
            "渠道": manifest.channels, "钩子": manifest.hooks,
        }
        self._pending: dict[str, dict] = {kind: {} for kind in self._declared}
        self._problem: _RegistrationError | None = None
        self._closed = False

    @property
    def data_dir(self) -> Path:
        directory = self._data_dir.parent
        if (not directory.resolve().is_relative_to(self._root)
                or self._data_dir.is_symlink()):
            raise ValueError("插件数据目录路径不安全")
        directory.mkdir(mode=0o700, exist_ok=True)
        self._data_dir.mkdir(mode=0o700, exist_ok=True)
        self._data_dir.chmod(0o700)
        return self._data_dir

    def _reject(self, message: str) -> None:
        error = _RegistrationError(message)
        if self._problem is None:
            self._problem = error
        raise error

    def _record(self, kind: str, name: str, value) -> None:
        if self._closed:
            raise ValueError("插件登记已经结束")
        if type(name) is not str:
            self._reject(f"{kind}名字必须是字符串")
        if name not in self._declared[kind]:
            # 未验证的名字可能是密钥或包含控制字符，由加载器负责净化。
            self._reject(f"未声明的{kind}：{name}")
        if name in self._pending[kind]:
            self._reject(f"{kind}名字重复：{name}")
        self._pending[kind][name] = value

    def register_tool(self, tool: Tool) -> None:
        if not isinstance(tool, Tool):
            self._reject("登记的工具必须是 Tool")
        self._record("工具", tool.name, tool)

    def register_hook(self, point: str, handler) -> None:
        if not callable(handler):
            self._reject("钩子处理函数必须可调用")
        self._record("钩子", point, handler)

    def register_command(self, name: str, description: str, handler, *, owner_only: bool = True) -> None:
        self._record("命令", name, (description, handler, owner_only))

    def register_channel(self, name: str, factory) -> None:
        if not callable(factory):
            self._reject("渠道工厂必须可调用")
        self._record("渠道", name, factory)

    def register_platform(
        self, name: str, factory: Callable[[PlatformSettings], PluginChannel | None],
    ) -> None:
        if not callable(factory):
            self._reject(t(self._language, "plugin.platform_factory_callable"))
        manifest = self._manifest

        def build(home, config, secrets):
            values = config.plugins_config.get(manifest.name, {})
            settings = PlatformSettings(
                _readonly({key: values[key] for key in manifest.settings if key in values}),
                MappingProxyType({key: secrets[key] for key in manifest.env if key in secrets}),
            )
            channel = factory(settings)
            if channel is not None and not isinstance(channel, PluginChannel):
                raise ValueError(t(resolve_language(config.language), "plugin.platform_factory_result"))
            return channel

        self.register_channel(name, build)
