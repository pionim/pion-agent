import errno
import os
import shutil
import stat
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml

from pion_agent.config import _read_config, _section, _write_text
from pion_agent.errors import UserFacingError
from pion_agent.lock import GatewayLock, gateway_pid
from pion_agent.paths import DEFAULT_PROFILE, Home, _mkdir_private, resolve_home

_BUILT_IN_CHANNELS = ("pion", "telegram", "feishu", "api")


@dataclass(frozen=True)
class ProfileInfo:
    name: str
    home: Home
    configured: bool
    running_pid: int | None


def base_root(env: Mapping[str, str] | None = None) -> Path:
    return resolve_home(DEFAULT_PROFILE, env).root


def _profiles_dir(env) -> Path:
    directory = base_root(env) / "profiles"
    if directory.is_symlink():
        raise UserFacingError("profiles 目录不能是符号链接")
    return directory


def _existing_home(name: str, env=None) -> Home:
    home = resolve_home(name, env)
    if name != DEFAULT_PROFILE:
        _profiles_dir(env)
    if home.root.is_symlink() or not home.root.is_dir():
        raise UserFacingError(f"profile 不存在或不是实际目录：{name}")
    return home


def _new_home(name: str, env) -> Home:
    home = resolve_home(name, env)
    if name == DEFAULT_PROFILE:
        raise UserFacingError("default 是保留的 profile 名")
    _profiles_dir(env)
    if os.path.lexists(home.root):
        raise UserFacingError(f"profile 已存在：{name}")
    return home


def _info(home: Home) -> ProfileInfo:
    try:
        models = _section(_read_config(home), "models")
        chat = _section(models, "chat") if models.get("chat") is not None else {}
        configured = all(
            isinstance(chat.get(key), str) and chat[key].strip() for key in ("provider", "model")
        )
    except UserFacingError:
        configured = False
    return ProfileInfo(home.profile, home, configured, gateway_pid(home.lock_file))


def list_profiles(env=None) -> list[ProfileInfo]:
    profiles = [_info(resolve_home(DEFAULT_PROFILE, env))]
    directory = _profiles_dir(env)
    try:
        children = sorted(directory.iterdir())
    except FileNotFoundError:
        return profiles
    except OSError:
        raise UserFacingError("无法列出 profile，请检查主目录权限") from None
    for child in children:
        if child.name == DEFAULT_PROFILE or child.is_symlink() or not child.is_dir():
            continue
        try:
            home = resolve_home(child.name, env)
        except UserFacingError:
            continue
        profiles.append(_info(home))
    return profiles


def _publish(staged: Path, home: Home) -> None:
    if os.path.lexists(home.root):
        raise UserFacingError(f"profile 已存在：{home.profile}")
    try:
        staged.rename(home.root)
    except OSError as error:
        if error.errno in (errno.EEXIST, errno.ENOTEMPTY):
            raise UserFacingError(f"profile 已存在：{home.profile}") from None
        raise


def create_profile(name: str, env=None) -> Home:
    home = _new_home(name, env)
    try:
        _mkdir_private(home.root.parent)
        with tempfile.TemporaryDirectory(prefix=".create-", dir=home.root.parent) as temporary:
            staged = Home(Path(temporary) / name, name)
            staged.ensure()
            _publish(staged.root, home)
    except OSError:
        raise UserFacingError("无法创建 profile，请检查主目录权限和磁盘空间") from None
    return home


def _copy_entry(source_fd: int, name: str, target: Path, *, skills: bool = False) -> None:
    if skills and (name == ".trash" or name.startswith((".staging-", ".create-"))):
        return
    try:
        mode = os.stat(name, dir_fd=source_fd, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return
    if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
        return
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=source_fd)
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ELOOP):
            return
        raise
    try:
        mode = os.fstat(fd).st_mode
        if stat.S_ISDIR(mode):
            target.mkdir(mode=0o700, exist_ok=True)
            for child in os.listdir(fd):
                _copy_entry(fd, child, target / child, skills=skills)
        elif stat.S_ISREG(mode):
            with os.fdopen(fd, "rb", closefd=False) as source:
                descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "wb") as destination:
                    shutil.copyfileobj(source, destination)
    finally:
        os.close(fd)


def _disable_channels(home: Home) -> None:
    if not home.config_file.is_file():
        return
    raw = _read_config(home)
    channels = _section(raw, "channels").copy()
    for name in _BUILT_IN_CHANNELS:
        channels[name] = _section(channels, name, "channels.") | {"enabled": False}
    raw["channels"] = channels
    raw.pop("home_chat", None)
    _write_text(home, home.config_file, yaml.safe_dump(raw, allow_unicode=True, sort_keys=False))


def clone_profile(source: str, target: str, *, with_memory: bool = False, env=None) -> tuple[Home, list[str]]:
    original = _existing_home(source, env)
    home = _new_home(target, env)
    try:
        _mkdir_private(home.root.parent)
        with tempfile.TemporaryDirectory(prefix=".clone-", dir=home.root.parent) as temporary:
            staged = Home(Path(temporary) / target, target)
            staged.ensure()
            source_fd = os.open(original.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                names = ["config.yaml", ".env", "SOUL.md", "skills", "plugins"]
                if with_memory:
                    names.append("memories")
                for name in names:
                    _copy_entry(source_fd, name, staged.root / name, skills=name == "skills")
            finally:
                os.close(source_fd)
            _disable_channels(staged)
            _publish(staged.root, home)
    except OSError:
        raise UserFacingError("无法克隆 profile，请检查主目录权限和磁盘空间") from None
    return home, [
        "内置渠道已关闭，两个网关不能共用同一个机器人凭据；API 入口也已关闭。",
        f"新 profile 还没有主人，请在本机运行 pion-agent --profile {target} owner add …",
    ]


def delete_profile(name: str, *, service_installed: Callable[[str], bool] = lambda name: False, env=None) -> None:
    if name == DEFAULT_PROFILE:
        raise UserFacingError("不能删除 default profile")
    home = _existing_home(name, env)
    pid = gateway_pid(home.lock_file)
    if pid is not None:
        raise UserFacingError(f"这个 profile 的网关正在运行（进程号 {pid or '未知'}）。")
    if service_installed(name):
        raise UserFacingError(f"此 profile 已安装服务，请先运行 pion-agent --profile {name} service uninstall")
    lock = GatewayLock(home.lock_file)
    try:
        with tempfile.TemporaryDirectory(prefix=".delete-", dir=home.root.parent) as temporary:
            lock.acquire()
            home.root.rename(Path(temporary) / name)
    except OSError:
        raise UserFacingError("无法删除 profile，请检查主目录权限") from None
    finally:
        lock.release()
