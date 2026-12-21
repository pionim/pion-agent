import os
import shutil
import stat
import tempfile
from collections.abc import Sequence
from contextlib import ExitStack
from pathlib import Path

from pion_agent.config import load_env_file
from pion_agent.gitio import GitError, run_git
from pion_agent.paths import Home, _mkdir_private

from .boards import board_dir
from .db import Board, KanbanError, Task

_MAX_ARTIFACT_BYTES = 50 * 1024 * 1024


def _private_dir(home: Home, board: Board, category: str, name: str = "") -> Path:
    directory = home.kanban_dir
    for part in ("", "boards", board.slug, category, name):
        if part:
            directory /= part
        if directory.is_symlink():
            raise KanbanError("看板目录不能是符号链接")
        _mkdir_private(directory)
    return directory.absolute()


def prepare(home: Home, board: Board, task: Task) -> Path:
    try:
        if task.workspace == "scratch":
            return _private_dir(home, board, "workspaces", str(task.id))
        kind, _, value = task.workspace.partition(":")
        path = Path(value)
        if not path.is_absolute() or not path.is_dir():
            raise KanbanError("工作区路径必须是已存在的绝对目录")
        if kind == "dir":
            return path
        if kind == "worktree":
            target = path / ".worktrees" / f"kanban-{task.id}"
            if not target.is_dir():
                run_git(
                    ["worktree", "add", str(target), "-b", f"kanban/{board.slug}-{task.id}"],
                    cwd=path, exclude_env=load_env_file(home),
                )
            return target
        raise KanbanError("未知的工作区类型")
    except (GitError, OSError) as error:
        raise KanbanError(f"无法准备工作区：{error}") from None


def save_artifacts(home: Home, board: Board, task: Task, workspace: Path, paths: Sequence[str]) -> tuple[str, ...]:
    if len(paths) > 20:
        raise KanbanError("交付文件不能超过 20 个")
    if not paths:
        return ()
    try:
        root = workspace.resolve(strict=True)
        target = _private_dir(home, board, "artifacts", str(task.id))
        with tempfile.TemporaryDirectory(dir=target) as staging:
            staged = []
            remaining = _MAX_ARTIFACT_BYTES
            for index, value in enumerate(paths):
                source = Path(value)
                if not source.is_absolute():
                    source = root / source
                if source.is_relative_to(workspace.absolute()):
                    source = root / source.relative_to(workspace.absolute())
                relative = source.relative_to(root)
                resolved = source.resolve(strict=True)
                if not resolved.is_relative_to(root) or any(
                    root.joinpath(*relative.parts[:index]).is_symlink()
                    for index in range(1, len(relative.parts) + 1)
                ):
                    raise KanbanError("交付文件必须在工作区内，且不能经过符号链接")
                temporary = Path(staging) / str(index)
                with ExitStack() as stack:
                    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                    directory = os.open(root, flags)
                    stack.callback(os.close, directory)
                    parts = resolved.relative_to(root).parts
                    if not parts:
                        raise KanbanError("交付文件必须是普通文件")
                    for part in parts[:-1]:
                        directory = os.open(part, flags, dir_fd=directory)
                        stack.callback(os.close, directory)
                    fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                    stream = stack.enter_context(os.fdopen(fd, "rb"))
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode):
                        raise KanbanError("交付文件必须是普通文件")
                    if info.st_size > remaining:
                        raise KanbanError("交付文件合计不能超过 50 MiB")
                    with os.fdopen(_private_open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "wb") as output:
                        while chunk := stream.read(min(remaining + 1, 1024 * 1024)):
                            remaining -= len(chunk)
                            if remaining < 0:
                                raise KanbanError("交付文件合计不能超过 50 MiB")
                            output.write(chunk)
                staged.append((resolved.name, temporary))
            saved = []
            try:
                for filename, temporary in staged:
                    destination = target / filename
                    suffix = 0
                    while True:
                        try:
                            os.link(temporary, destination)
                            break
                        except FileExistsError:
                            suffix += 1
                            destination = target / f"{suffix}-{filename}"
                    saved.append(destination)
            except OSError:
                for destination in saved:
                    destination.unlink(missing_ok=True)
                raise
            return tuple(map(str, saved))
    except (ValueError, OSError, RuntimeError):
        raise KanbanError("无法保存交付文件，请检查文件路径和权限") from None


def _private_open(path: Path, flags: int) -> int:
    return os.open(path, flags, 0o600)


def cleanup(home: Home, board: Board, task: Task) -> None:
    if task.workspace == "scratch":
        directory = board_dir(home, board.slug) / "workspaces" / str(task.id)
        if any(path.is_symlink() for path in (
            home.kanban_dir, home.kanban_dir / "boards", directory.parent.parent, directory.parent, directory,
        )):
            raise KanbanError("看板目录不能是符号链接")
        try:
            shutil.rmtree(directory)
        except FileNotFoundError:
            pass
        except OSError:
            raise KanbanError("无法清理临时工作区") from None


def log_path(home: Home, board: Board, task_id: int) -> Path:
    return _private_dir(home, board, "logs") / f"{task_id}.log"
