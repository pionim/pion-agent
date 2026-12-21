import logging
from collections.abc import Callable
from weakref import ref

from pion_agent.channels.base import Channel
from pion_agent.config import Config
from pion_agent.paths import Home

ChannelFactory = Callable[[Home, Config, dict[str, str]], Channel | None]
_factories: dict[str, ChannelFactory] = {}
# 每份运行配置只看到自己的插件工厂，内置工厂由所有运行环境共用。
_plugin_factories: dict[int, tuple[ref[Config], dict[str, ChannelFactory]]] = {}
_logger = logging.getLogger(__name__)


def _for_config(config: Config, *, create: bool = False) -> dict[str, ChannelFactory]:
    key = id(config)
    entry = _plugin_factories.get(key)
    if entry is not None and entry[0]() is config:
        return entry[1]
    factories: dict[str, ChannelFactory] = {}
    if create:
        _plugin_factories[key] = (ref(config, lambda _: _plugin_factories.pop(key, None)), factories)
    return factories


def register_channel(name: str, factory: ChannelFactory, *, config: Config | None = None) -> None:
    if name == "local":
        raise ValueError("local 是本地终端渠道的保留名")
    factories = _factories if config is None else _for_config(config, create=True)
    if name in _factories or name in factories:
        raise ValueError(f"渠道已注册：{name}")
    factories[name] = factory


def unregister_channel(name: str, *, config: Config | None = None) -> None:
    factories = _factories if config is None else _for_config(config)
    factories.pop(name, None)


def plugin_channel_names(config: Config) -> frozenset[str]:
    return frozenset(_for_config(config))


def retain_plugin_channels(previous: Config, current: Config) -> None:
    factories = _for_config(previous)
    if factories:
        _for_config(current, create=True).update(factories)


def build_channels(home, config, secrets) -> list[Channel]:
    channels = []
    for factory in _factories.values():
        channel = factory(home, config, secrets)
        if channel is not None:
            channels.append(channel)
    for name, factory in _for_config(config).items():
        try:
            channel = factory(home, config, secrets)
            if channel is not None:
                if not isinstance(channel, Channel) or channel.name != name:
                    raise ValueError("渠道工厂返回了无效渠道")
                channels.append(channel)
        except BaseException as error:  # noqa: BLE001 — 插件工厂异常与其他渠道隔离。
            _logger.warning("插件渠道 %s 创建失败（%s）。", name, type(error).__name__)
    return channels


def registered_names() -> list[str]:
    return list(_factories)


# 渠道包导入时登记工厂，登记接口须先完成定义。
from pion_agent.channels import api as _api  # noqa: F401
from pion_agent.channels import feishu as _feishu  # noqa: F401
from pion_agent.channels import telegram as _telegram  # noqa: F401
