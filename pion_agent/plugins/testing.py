"""在调用者提供的临时主目录中运行目录插件的测试辅助。"""

import asyncio
import json
import shutil
import stat
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from pion_agent.agent import TurnContext
from pion_agent.channels.base import InboundMessage, Interaction
from pion_agent.channels.delivery import (
    DeliveryPart,
    DeliveryReceipt,
    PluginChannel,
    deliver_parts,
)
from pion_agent.channels.registry import _for_config
from pion_agent.config import Config
from pion_agent.errors import UserFacingError
from pion_agent.gateway import CommandTable
from pion_agent.hooks import HookBus
from pion_agent.identity import Role
from pion_agent.paths import DEFAULT_PROFILE, Home
from pion_agent.plugins.api import CommandContext, PluginContext
from pion_agent.plugins.discovery import _directory_plugin, _reserved_names
from pion_agent.plugins.loader import _clean, load_plugins
from pion_agent.tools import build_registry
from pion_agent.tools.registry import Tool, ToolContext, toolsets_for_turn


def _turn(role: Role) -> TurnContext:
    return TurnContext("local:dm:test", "local", "test", Role(role), "测试用户", "test")


def _restrict_copy(path: Path) -> None:
    if path.is_symlink():
        return
    mode = path.stat().st_mode
    path.chmod(stat.S_IMODE(mode) & ~0o022)
    if stat.S_ISDIR(mode):
        for child in path.iterdir():
            _restrict_copy(child)


@dataclass
class PlatformFixture:
    channel: PluginChannel
    messages: list[InboundMessage] = field(default_factory=list)
    interactions: list[Interaction] = field(default_factory=list)

    async def on_message(self, message: InboundMessage) -> None:
        if not isinstance(message, InboundMessage) or message.channel != self.channel.name:
            raise ValueError("入站消息必须属于测试渠道")
        self.messages.append(message)

    async def on_interaction(self, interaction: Interaction) -> None:
        if not isinstance(interaction, Interaction) or interaction.channel != self.channel.name:
            raise ValueError("交互事件必须属于测试渠道")
        self.interactions.append(interaction)

    async def deliver(self, chat_id: str, parts: tuple[DeliveryPart, ...]) -> DeliveryReceipt:
        return await deliver_parts(self.channel, chat_id, parts)


@dataclass
class PluginHarness:
    tools: dict[str, Tool]
    commands: dict[str, object]
    hooks: dict[str, list]
    channels: dict[str, object]
    data_dir: Path

    @asynccontextmanager
    async def platform(self, name: str):
        """启动平台并收集入站事件，退出时停止平台。"""
        channel = self.channels[name](self._home, self._config, self._secrets)
        if not isinstance(channel, PluginChannel) or channel.name != name:
            raise ValueError("平台工厂未返回同名 PluginChannel")
        fixture = PlatformFixture(channel)
        try:
            await channel.start(fixture)
            yield fixture
        finally:
            await channel.stop()

    async def call_tool(self, name: str, args: dict, *, role: Role = "owner") -> str:
        self.tools[name]
        turn = _turn(role)
        ctx = ToolContext(turn, 1, self._home, self._config, self._secrets, asyncio.Event(), {})
        allowed = toolsets_for_turn(turn, self._config, self._registry)
        return await self._registry.dispatch(name, json.dumps(args, ensure_ascii=False), ctx, allowed)

    async def run_command(
        self, name: str, args: str = "", *, role: Role = "owner",
    ) -> str | None:
        entry = self.commands[name]
        turn = _turn(role)
        if entry.owner_only and turn.role is not Role.OWNER:
            return "只有主人可以使用这个命令。"
        return await entry.handler(CommandContext(name, args.strip(), turn, turn.role))


def load_plugin(directory: Path, *, home: Path, config: Mapping | None = None,
                secrets: Mapping[str, str] | None = None) -> PluginHarness:
    home = Home(home.resolve(), DEFAULT_PROFILE)
    directory = Path(directory).absolute()
    secret_values = dict(secrets or {})
    # 先检查源目录，再按正式布局安装，避免复制改变清单的验证结果。
    item = _directory_plugin(
        directory, directory.parent.resolve(), _reserved_names(), allow_group_writable=True,
    )
    if item is None or item.problem is not None or item.manifest is None:
        detail = item.problem if item is not None else "未找到插件"
        raise UserFacingError(_clean(f"_LoadError：{detail or '缺少清单'}", secret_values.values()))
    name = item.name
    target = home.plugins_dir / name
    if home.plugins_dir.is_symlink():
        raise UserFacingError("_LoadError：插件目录指到 plugins/ 目录外")
    try:
        home.ensure()
        if directory.resolve() != target.absolute():
            # 只带代码进去：源目录里试用时留下的数据不该成为测试的初始状态。
            shutil.copytree(directory, target, symlinks=True,
                            ignore=shutil.ignore_patterns("data", "__pycache__"))
            # copytree 会保留源权限，只收紧副本内的目录和非链接文件。
            _restrict_copy(target)
    except OSError as error:
        raise UserFacingError(_clean(f"无法安装测试插件：{error}", secret_values.values())) from None

    settings = Config({}, None, None, plugins_enabled=(name,),
                      plugins_config={name: dict(config or {})})
    registry, hooks, commands = build_registry(), HookBus(), CommandTable()
    result, = load_plugins(
        home, settings, secret_values, registry=registry, hooks=hooks, commands=commands,
    )
    if not result.ok:
        raise UserFacingError(result.problem)
    try:
        data_dir = PluginContext(item.manifest, home, settings, secret_values).data_dir
    except (OSError, ValueError):
        raise UserFacingError("无法创建插件数据目录") from None
    harness = PluginHarness(
        {key: registry.get(key) for key in result.tools},
        {key: commands.get(key) for key in result.commands},
        {key: [entry.handler for entry in hooks._handlers[key]] for key in result.hooks},
        dict(_for_config(settings)),
        data_dir,
    )
    harness._home = home
    harness._config = settings
    harness._secrets = secret_values
    harness._registry = registry
    return harness
