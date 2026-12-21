import re
import stat
from collections import Counter
from dataclasses import dataclass, replace
from importlib import metadata
from pathlib import Path, PurePosixPath
from typing import Literal

from pion_agent.paths import Home
from pion_agent.plugins.manifest import Manifest, ManifestError, _load_manifest

_GROUP = "pion_agent.plugins"
_PACKAGE_ENTRY = re.compile(r"([a-zA-Z_]\w*)(?:\.[a-zA-Z_]\w*)*:[a-zA-Z_]\w*")


@dataclass
class Found:
    name: str
    source: Literal["directory", "package"]
    location: str
    manifest: Manifest | None
    problem: str | None


def _reserved_names() -> dict[str, set[str]]:
    from pion_agent.channels import pion  # noqa: F401
    from pion_agent.channels.registry import registered_names
    from pion_agent.gateway import COMMANDS
    from pion_agent.tools import build_registry

    return {
        "tools": set(build_registry().names()),
        "commands": {command.name for command in COMMANDS},
        "channels": set(registered_names()) | {"local", "api"},
    }


def _check_writable(path: Path, field: str, *, allow_group_writable: bool) -> None:
    forbidden = stat.S_IWOTH if allow_group_writable else stat.S_IWGRP | stat.S_IWOTH
    if path.stat().st_mode & forbidden:
        raise ManifestError(f"{field} 可被组内用户或其他用户写入")


def _directory_plugin(
    path: Path, root: Path, reserved: dict[str, set[str]], *, allow_group_writable: bool = False,
) -> Found | None:
    item = Found(path.name, "directory", str(path), None, None)
    try:
        if not path.is_dir() and not path.is_symlink():
            return None
        directory = path.resolve(strict=True)
        if not directory.is_relative_to(root):
            raise ManifestError("插件目录指到 plugins/ 目录外")
        if not directory.is_dir():
            return None
        manifest_path = directory / "plugin.yaml"
        if not manifest_path.exists() and not manifest_path.is_symlink():
            return None
        _check_writable(root, "plugins/ 目录", allow_group_writable=allow_group_writable)
        for parent in (directory, *directory.parents):
            if parent == root:
                break
            _check_writable(parent, "插件目录", allow_group_writable=allow_group_writable)
        if not manifest_path.resolve().is_relative_to(directory):
            raise ManifestError("plugin.yaml 指到插件目录外")
        manifest = _load_manifest(manifest_path, reserved)
        if manifest.name != path.name:
            raise ManifestError("name 必须与插件目录名相同")
        entry = directory / manifest.entry
        _check_writable(entry, "entry 文件", allow_group_writable=allow_group_writable)
        for parent in (*entry.parents, *entry.resolve().parents):
            if parent.is_relative_to(directory) and parent != directory:
                _check_writable(parent, "entry 所在目录", allow_group_writable=allow_group_writable)
        item.manifest = manifest
    except ManifestError as error:
        item.problem = str(error)
    except (OSError, RuntimeError):
        item.problem = "无法访问插件目录或文件"
    return item


def _package_plugin(entry: metadata.EntryPoint, reserved: dict[str, set[str]]) -> Found:
    item = Found(entry.name, "package", entry.value, None, None)
    try:
        match = _PACKAGE_ENTRY.fullmatch(entry.value)
        if match is None:
            raise ManifestError("入口点必须使用 包.模块:函数 格式")
        target = PurePosixPath(match[1], "plugin.yaml")
        file = next((file for file in entry.dist.files or () if file == target), None)
        if file is None or not file.locate().is_file():
            raise ManifestError("缺少清单")
        manifest = _load_manifest(Path(file.locate()), reserved, package=True)
        if manifest.name != entry.name:
            raise ManifestError("name 必须与入口点名字相同")
        item.manifest = manifest
    except ManifestError as error:
        item.problem = str(error)
    except (OSError, RuntimeError, UnicodeError, ValueError):
        item.problem = "无法读取发行包的清单"
    return item


def _package_plugins(reserved: dict[str, set[str]]) -> list[Found]:
    packages = []
    for distribution in metadata.distributions():
        try:
            entries = distribution.entry_points.select(group=_GROUP)
        except (OSError, ValueError, TypeError):
            # 无法解析入口点文件时，没有可靠的插件名可报告。
            continue
        packages.extend(_package_plugin(entry, reserved) for entry in entries)
    return packages


def discover(home: Home) -> list[Found]:
    reserved = _reserved_names()
    root = home.plugins_dir
    directories = []
    if root.is_dir():
        # 用主目录的实际位置定位 plugins/，以便识别被重定向的 plugins/ 本身。
        expected_root = home.root.resolve() / "plugins"
        for path in root.iterdir():
            item = _directory_plugin(path, expected_root, reserved)
            if item is not None:
                directories.append(item)
    directory_names = {item.name for item in directories}
    packages = _package_plugins(reserved)
    package_counts = Counter(item.name for item in packages)
    for index, item in enumerate(packages):
        if item.name in directory_names:
            packages[index] = replace(item, problem="被同名的目录插件遮住")
        elif package_counts[item.name] > 1:
            packages[index] = replace(item, problem="多个已安装的包声明了同名插件")
    return sorted([*directories, *packages], key=lambda item: (item.name, item.source))
