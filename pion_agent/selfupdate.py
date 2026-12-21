"""Git 安装的版本检查、更新与回退。"""

import fcntl
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from pion_agent import REPO_URL, gitio
from pion_agent.apikeys import redact_secrets
from pion_agent.config import (
    Config,
    load_config,
    load_env_file,
    plugin_secret_names,
    redaction_values,
    secret_environment_names,
)
from pion_agent.errors import UserFacingError
from pion_agent.paths import Home, _mkdir_private, resolve_home

_UNSUPPORTED = "这种安装方式不支持自更新"
_COMMIT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_home: ContextVar[Home | None] = ContextVar("update_home", default=None)
_expected: ContextVar[tuple[str, str] | None] = ContextVar("update_expected", default=None)


class UpdateBlocked(UserFacingError):
    pass


@dataclass(frozen=True)
class Status:
    current: str
    latest: str
    commits: tuple[str, ...]


@dataclass(frozen=True)
class Steps:
    reinstall: Callable[[Path], None]
    selfcheck: Callable[[Path], None]


def install_root() -> Path | None:
    root = Path(__file__).resolve().parent.parent
    return root if _is_checkout(root) else None


def _is_checkout(root: Path) -> bool:
    marker = root / ".git"
    return marker.is_dir() or marker.is_file()


@contextmanager
def _operation(home: Home, preview: Status | None = None) -> Iterator[None]:
    home_token = _home.set(home)
    expected_token = _expected.set((preview.current, preview.latest) if preview else None)
    try:
        yield
    finally:
        _expected.reset(expected_token)
        _home.reset(home_token)


def _active_home() -> Home:
    return _home.get() or resolve_home()


def _update_secrets(home: Home) -> tuple[set[str], frozenset[str]]:
    try:
        config = load_config(home)
    except UserFacingError:
        config = Config({}, None, None)
    plugin_env = plugin_secret_names(home, config)
    excluded = secret_environment_names(config, plugin_env) | load_env_file(home).keys()
    return excluded, redaction_values(home, config, plugin_env=plugin_env)


def _run_step(root: Path, label: str, args: list[str], timeout: float) -> None:
    home = _active_home()
    excluded, values = _update_secrets(home)
    env = {name: value for name, value in os.environ.items() if name not in excluded}
    env.update(PION_AGENT_HOME=str(home.base_root.absolute()), PION_AGENT_PROFILE=home.profile)
    try:
        result = subprocess.run(
            [sys.executable, *args], cwd=root, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
            errors="replace", timeout=timeout, umask=0o077, check=False,
        )
    except subprocess.TimeoutExpired as error:
        output = (error.output or b"").decode("utf-8", errors="replace")
        reason = "操作超时"
    except OSError:
        raise UserFacingError(f"{label}失败，无法启动 Python 子进程") from None
    else:
        if result.returncode == 0:
            return
        output = result.stdout
        reason = f"退出码 {result.returncode}"
    tail = "\n".join(redact_secrets(output, values).splitlines()[-20:])
    raise UserFacingError(f"{label}失败（{reason}）" + (f"\n{tail}" if tail else ""))


def default_steps() -> Steps:
    return Steps(
        reinstall=lambda root: _run_step(
            root, "重装依赖", ["-m", "pip", "install", "-e", str(root.absolute())], 600,
        ),
        selfcheck=lambda root: _run_step(
            root, "自检", ["-m", "pion_agent", "selfcheck"], 60,
        ),
    )


def _git(root: Path, *args: str) -> str:
    excluded, values = _update_secrets(_active_home())
    try:
        return gitio.run_git(
            ["-c", "submodule.recurse=false", *args], cwd=root, exclude_env=excluded,
        )
    except gitio.GitError as error:
        raise gitio.GitError(redact_secrets(str(error), values)) from None


def _require_checkout(root: Path) -> None:
    if not _is_checkout(root):
        raise UpdateBlocked(f"{_UNSUPPORTED}，需要 Git 检出目录")
    try:
        location = _git(root, "rev-parse", "--is-inside-work-tree", "--show-prefix")
    except gitio.GitError as error:
        raise UpdateBlocked(f"无法确认 Git 检出目录：{error}") from None
    if location.splitlines() != ["true", ""]:
        raise UpdateBlocked(f"{_UNSUPPORTED}，需要 Git 检出目录")


def _require_clean(root: Path) -> None:
    if _git(root, "status", "--porcelain", "--untracked-files=no"):
        raise UpdateBlocked("工作区有已跟踪文件的改动，请先保存或清理")


def _require_main(root: Path) -> None:
    if _git(root, "branch", "--show-current").strip() != "main":
        raise UpdateBlocked("当前分支不是 main，请先切换到 main")


def _head(root: Path) -> str:
    return _git(root, "rev-parse", "--verify", "HEAD").strip()


def _fetch_status(root: Path, repo_url: str, *, require_ancestor: bool = False) -> Status:
    current = _head(root)
    gitio.check_ref(repo_url)
    _git(root, "fetch", "--", repo_url, "main")
    latest = _git(root, "rev-parse", "--verify", "FETCH_HEAD^{commit}").strip()
    if current == latest:
        return Status(current, latest, ())
    if require_ancestor and _git(root, "rev-list", "--max-count=1", f"{latest}..{current}"):
        raise UpdateBlocked("本地有额外的提交，无法快进更新")
    log = _git(root, "log", "-20", "--format=%H %s", f"{current}..{latest}")
    _, values = _update_secrets(_active_home())
    commits = tuple(
        redact_secrets(f"{commit[:7]} {title}", values)
        for commit, _, title in (line.partition(" ") for line in log.split("\n") if line)
    )
    return Status(current, latest, commits)


def check(root: Path, repo_url: str = REPO_URL) -> Status:
    _require_checkout(root)
    return _fetch_status(root, repo_url)


def _preview_update(root: Path, repo_url: str) -> Status:
    _require_checkout(root)
    _require_main(root)
    _require_clean(root)
    return _fetch_status(root, repo_url, require_ancestor=True)


@contextmanager
def _exclusive(root: Path) -> Iterator[None]:
    # 锁定已有的目录 inode，避免在需要拒绝更新时创建状态文件。
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            os.close(fd)
            raise
    except BlockingIOError:
        raise UpdateBlocked("此安装目录正在更新或回退") from None
    except OSError:
        raise UpdateBlocked("无法锁定安装目录，请检查目录权限") from None
    try:
        yield
    finally:
        os.close(fd)


def _write_state(path: Path, state: dict[str, str]) -> None:
    temporary = None
    try:
        _mkdir_private(path.parent)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            os.fchmod(file.fileno(), 0o600)
            json.dump(state, file, ensure_ascii=False)
            file.write("\n")
        temporary.replace(path)
    except OSError:
        raise UserFacingError("无法保存更新记录，请检查目录权限和磁盘空间") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _read_state(path: Path) -> dict[str, str]:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise UpdateBlocked("无法读取更新记录，请检查 update.json") from None
    if not isinstance(state, dict) or not isinstance(state.get("previous"), str):
        raise UpdateBlocked("更新记录缺少原提交号")
    if not _COMMIT_ID.fullmatch(state["previous"]):
        raise UpdateBlocked("更新记录里的原提交号无效")
    return state


def update(root: Path, repo_url: str = REPO_URL, *, steps: Steps | None = None,
           state_file: Path) -> tuple[Status, bool]:
    _require_checkout(root)
    with _exclusive(root):
        _require_main(root)
        _require_clean(root)
        status = _fetch_status(root, repo_url, require_ancestor=True)
        expected = _expected.get()
        if expected is not None and (status.current, status.latest) != expected:
            raise UpdateBlocked("待更新的版本已变化，请重新运行 pion-agent update 并确认")
        if status.current == status.latest:
            return status, True

        _require_main(root)
        _require_clean(root)
        if _head(root) != status.current:
            raise UpdateBlocked("当前提交已变化，请重新检查更新")

        callbacks = steps if steps is not None else default_steps()
        _, values = _update_secrets(_active_home())
        state = {
            "previous": status.current,
            "target": status.latest,
            "time": datetime.now().astimezone().isoformat(),
        }
        _write_state(state_file, state)
        # 其他 Git 进程可能重写 FETCH_HEAD。合并已检查的提交号。
        _git(root, "merge", "--ff-only", "--no-overwrite-ignore", status.latest)
        label = "重装依赖"
        try:
            callbacks.reinstall(root)
            label = "自检"
            callbacks.selfcheck(root)
        except (Exception, KeyboardInterrupt) as error:  # noqa: BLE001
            state["failure"] = redact_secrets(f"{label}失败：{error}", values)
            _git(root, "reset", "--hard", status.current)
            try:
                callbacks.reinstall(root)
            except Exception as recovery_error:  # noqa: BLE001
                state["reinstall_failure"] = redact_secrets(
                    f"回退后重装失败：{recovery_error}", values,
                )
                logging.getLogger(__name__).warning("%s", state["reinstall_failure"])
            _write_state(state_file, state)
            return status, False
        return status, True


def rollback(root: Path, *, steps: Steps | None = None, state_file: Path) -> str:
    _require_checkout(root)
    with _exclusive(root):
        _require_clean(root)
        previous = _read_state(state_file)["previous"]
        # 先确认切换不会覆盖未跟踪文件，再按记录回退。
        _git(root, "read-tree", "-n", "-m", "-u", "HEAD", previous)
        _git(root, "reset", "--hard", previous)
        callbacks = steps if steps is not None else default_steps()
        callbacks.reinstall(root)
        return previous
