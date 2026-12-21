"""校验当前插件来源，并在同步启动期间发布登记。"""

import inspect
import logging
import os
import stat
import sys
from concurrent.futures import Future, wait
from contextlib import ExitStack
from dataclasses import dataclass, replace
from importlib import metadata, util
from importlib.machinery import PathFinder, SourceFileLoader
from pathlib import Path
from threading import Thread
from types import CoroutineType

from pion_agent.apikeys import redact_secrets
from pion_agent.channels.registry import register_channel, unregister_channel
from pion_agent.config import plugin_secret_names, redaction_values
from pion_agent.gateway import CommandTable
from pion_agent.hooks import HookBus
from pion_agent.plugins.api import PluginContext, _RegistrationError
from pion_agent.plugins.discovery import (
    _GROUP,
    _package_plugin,
    _reserved_names,
    discover,
)
from pion_agent.plugins.manifest import ManifestError
from pion_agent.tools.registry import ToolRegistry

_REGISTER_TIMEOUT = 10.0
_logger = logging.getLogger(__name__)


@dataclass
class LoadResult:
    name: str
    ok: bool
    problem: str | None
    tools: tuple[str, ...]
    commands: tuple[str, ...]
    channels: tuple[str, ...]
    hooks: tuple[str, ...]


class _LoadError(Exception):
    pass


class _RegisterTimeout(TimeoutError):
    pass


def _clean(text, values) -> str:
    text = redact_secrets(text, values)
    return "".join(char if char.isprintable() else " " for char in text)[:300]


def _package_register(item):
    reserved = _reserved_names()
    entries = []
    for distribution in metadata.distributions():
        try:
            candidates = distribution.entry_points.select(group=_GROUP, name=item.name)
        except (OSError, ValueError, TypeError):
            continue
        entries.extend(candidates)
    if len(entries) != 1 or entries[0].value != item.location:
        raise _LoadError("已安装的插件来源发生变化")
    entry, = entries
    current = _package_plugin(entry, reserved)
    if current.problem or current.manifest != item.manifest:
        raise _LoadError(current.problem or "已安装插件的清单发生变化")
    _check_package_location(entry)
    return entry.load()


def _check_package_location(entry):
    parts = entry.module.split(".")
    package = Path(entry.dist.locate_file(parts[0])).resolve()
    search = None
    for index in range(len(parts)):
        name = ".".join(parts[:index + 1])
        spec = PathFinder.find_spec(name, search)
        if spec is None:
            raise _LoadError("找不到已安装插件的入口模块")
        search = spec.submodule_search_locations
        if spec.origin is None:
            valid = search is not None and any(
                Path(path).resolve().is_relative_to(package) for path in search
            )
        else:
            valid = Path(spec.origin).resolve().is_relative_to(package)
        cached = sys.modules.get(name)
        if cached is not None and getattr(cached, "__file__", None) != spec.origin:
            valid = False
        if not valid:
            raise _LoadError("入口模块的导入来源与插件发行包不符")
        if search is None and index < len(parts) - 1:
            raise _LoadError("入口模块的父级必须是包")


def _directory_source(item, home):
    root = home.root.resolve() / "plugins"
    directory = Path(item.location).resolve(strict=True)
    target = (directory / item.manifest.entry).resolve(strict=True)
    if directory == root or not directory.is_relative_to(root) or not target.is_relative_to(directory):
        raise _LoadError("插件目录或 entry 指到允许的目录外")
    # 逐级打开已解析路径，拒绝检查后又被换成符号链接的目录和入口。
    *parents, filename = target.relative_to(root).parts
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    writable = stat.S_IWGRP | stat.S_IWOTH
    with ExitStack() as descriptors:
        parent_fd = None
        for part in (root, *parents):
            parent_fd = os.open(part, directory_flags, dir_fd=parent_fd)
            descriptors.callback(os.close, parent_fd)
            if os.fstat(parent_fd).st_mode & writable:
                raise _LoadError("插件目录可被组内用户或其他用户写入")
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with open(filename, "rb", opener=lambda path, _: os.open(path, flags, dir_fd=parent_fd)) as file:
            mode = os.fstat(file.fileno()).st_mode
            if not stat.S_ISREG(mode) or mode & writable:
                raise _LoadError("entry 必须是组内用户和其他用户不可写的普通文件")
            source = file.read()
    return directory, target, source


def _directory_register(module_name, directory, target, source):
    spec = util.spec_from_file_location(
        module_name, target, loader=SourceFileLoader(module_name, str(target)),
        submodule_search_locations=[str(directory)],
    )
    module = util.module_from_spec(spec)
    sys.modules[module_name] = module
    exec(compile(source, str(target), "exec"), module.__dict__)  # noqa: S102 — 已启用的插件入口。
    return getattr(module, "register", None)


def _register_in_thread(register, ctx) -> None:
    if not callable(register):
        raise _LoadError("缺少可调用的 register")
    if inspect.iscoroutinefunction(register):
        raise _LoadError("register 不能是协程函数")
    result = Future()

    def run():
        try:
            value = register(ctx)
            if inspect.isawaitable(value):
                if type(value) is CoroutineType:
                    value.close()
                raise _LoadError("register 不能返回协程")
        except BaseException as error:  # noqa: BLE001 — 插件异常不应终止启动。
            result.set_exception(error)
        else:
            result.set_result(None)

    Thread(target=run, daemon=True, name=f"pion-register-{ctx.name}").start()
    try:
        done, _ = wait((result,), timeout=_REGISTER_TIMEOUT)
        if not done:
            raise _RegisterTimeout("register 执行超时")
        result.result()
    finally:
        ctx._closed = True


def _publish(ctx, manifest, config, registry, hooks, commands):
    tools, plugin_commands, channels, points = ctx._pending.values()
    if ctx._problem is not None:
        raise _LoadError(str(ctx._problem))
    with ExitStack() as rollback:
        for name, tool in tools.items():
            registered = replace(tool, toolset=f"plugin:{manifest.name}")
            if registered.name != name:
                raise _LoadError(f"工具登记后改名：{name} → {registered.name}")
            if registry.get(name) is not None:
                raise _LoadError(f"工具名字重复：{name}")
            registry.register(registered)
            rollback.callback(registry.unregister, name)
        for name, (description, handler, owner_only) in plugin_commands.items():
            commands.register(name, description, handler, owner_only=owner_only, source=manifest.name)
            rollback.callback(commands._unregister, name)
        for name, factory in channels.items():
            register_channel(name, factory, config=config)
            rollback.callback(unregister_channel, name, config=config)
        for point, handler in points.items():
            rollback.callback(hooks.register(point, handler, source=manifest.name))
        rollback.pop_all()

    for kind, registered in ctx._pending.items():
        missing = set(ctx._declared[kind]) - registered.keys()
        if missing:
            _logger.warning("插件 %s 声明的%s未登记：%s", manifest.name, kind, "、".join(sorted(missing)))
    return LoadResult(manifest.name, True, None, tuple(tools), tuple(plugin_commands),
                      tuple(channels), tuple(points))


def _plugin_modules(prefix):
    return {name: module for name, module in sys.modules.copy().items()
            if name == prefix or name.startswith(prefix + ".")}


def _load_one(name, home, config, secrets, registry, hooks, commands, values):
    module_name = f"pion_plugin_{name}"
    previous = None
    stage = "校验插件来源失败"
    try:
        # 启用项只记名字。每次加载都按当前目录、清单与发行包重新解析。
        item = next((item for item in discover(home) if item.name == name), None)
        if item is None:
            raise _LoadError("未找到插件")
        if item.problem or item.manifest is None:
            raise _LoadError(item.problem or "缺少清单")
        manifest = item.manifest
        stage = "导入插件入口失败"
        if item.source == "directory":
            directory, target, source = _directory_source(item, home)
            previous = _plugin_modules(module_name)
            for module in previous:
                sys.modules.pop(module, None)
            register = _directory_register(module_name, directory, target, source)
        else:
            register = _package_register(item)
        stage = "执行 register 失败"
        ctx = PluginContext(manifest, home, config, secrets)
        _register_in_thread(register, ctx)
        stage = "发布插件登记失败"
        return _publish(ctx, manifest, config, registry, hooks, commands), manifest.env
    except BaseException as error:  # noqa: BLE001 — 插件可抛出 SystemExit 等异常。
        if previous is not None:
            for module in _plugin_modules(module_name):
                sys.modules.pop(module, None)
            sys.modules.update(previous)
        known = {_LoadError, ManifestError, _RegistrationError, _RegisterTimeout}
        detail = str(error) if type(error) in known else stage
        if stage == "发布插件登记失败" and type(error) is ValueError:
            detail = str(error)
        error_name = "TimeoutError" if type(error) is _RegisterTimeout else type(error).__name__
        problem = _clean(f"{error_name}：{detail}", values)
        return LoadResult(name, False, problem, (), (), (), ()), ()


def _load_plugins(home, config, secrets, *, registry, hooks, commands):
    results = []
    env = plugin_secret_names(home, config)
    values = redaction_values(home, config, secrets, plugin_env=env)
    for name in sorted(config.plugins_enabled):
        result, declared_env = _load_one(name, home, config, secrets, registry, hooks, commands, values)
        results.append(result)
        env.update(declared_env)
    return results, env


def load_plugins(home, config, secrets, *, registry: ToolRegistry, hooks: HookBus,
                 commands: CommandTable) -> list[LoadResult]:
    results, _ = _load_plugins(home, config, secrets, registry=registry, hooks=hooks, commands=commands)
    return results
