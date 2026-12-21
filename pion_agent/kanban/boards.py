import fcntl
import os
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

from pion_agent.paths import PROFILE_NAME_PATTERN, Home, _mkdir_private

from .db import Board, KanbanError

DEFAULT_BOARD = "default"


def board_dir(home: Home, slug: str) -> Path:
    if PROFILE_NAME_PATTERN.fullmatch(slug) is None:
        raise KanbanError("看板名只能包含小写字母、数字、连字符和下划线，且以字母或数字开头")
    return home.kanban_dir / "boards" / slug


def _exists(directory: Path) -> bool:
    db = directory / "board.db"
    return not directory.is_symlink() and not db.is_symlink() and db.is_file()


def list_boards(home: Home) -> list[str]:
    root = _boards_dir(home)
    names = {DEFAULT_BOARD}
    if root.is_dir():
        names.update(
            child.name for child in root.iterdir()
            if PROFILE_NAME_PATTERN.fullmatch(child.name) and _exists(child)
        )
    return sorted(names)


def create_board(home: Home, slug: str) -> None:
    directory = board_dir(home, slug)
    with _catalog_lock(home):
        if _exists(directory) or directory.is_symlink():
            raise KanbanError(f"看板已存在：{slug}")
        _mkdir_private(directory)
        with closing(Board(directory / "board.db", slug)):
            pass


def remove_board(home: Home, slug: str) -> None:
    directory = board_dir(home, slug)
    if slug == DEFAULT_BOARD:
        raise KanbanError("不能删除缺省看板")
    with _catalog_lock(home):
        if not _exists(directory):
            raise KanbanError(f"看板不存在：{slug}")
        with closing(Board(directory / "board.db", slug)) as board:
            board._remove_directory()
        if _read_current(home) == slug:
            (home.kanban_dir / "current").unlink(missing_ok=True)


def _read_current(home: Home) -> str:
    marker = home.kanban_dir / "current"
    if marker.is_symlink():
        raise KanbanError("看板选择文件不能是符号链接")
    try:
        return marker.read_text(encoding="utf-8").strip()
    except (FileNotFoundError, UnicodeError):
        return DEFAULT_BOARD


def current_board(home: Home) -> str:
    _boards_dir(home)
    slug = _read_current(home)
    if PROFILE_NAME_PATTERN.fullmatch(slug) and _exists(board_dir(home, slug)):
        return slug
    return DEFAULT_BOARD


def use_board(home: Home, slug: str) -> None:
    directory = board_dir(home, slug)
    with _catalog_lock(home):
        if slug != DEFAULT_BOARD and not _exists(directory):
            raise KanbanError(f"看板不存在：{slug}")
        marker = home.kanban_dir / "current"
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=marker.parent, delete=False,
            ) as file:
                temporary = Path(file.name)
                file.write(f"{slug}\n")
            temporary.replace(marker)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def open_board(home: Home, slug: str | None = None) -> Board:
    with _catalog_lock(home):
        if slug is None:
            slug = current_board(home)
        directory = board_dir(home, slug)
        if not _exists(directory):
            if slug != DEFAULT_BOARD or directory.is_symlink():
                raise KanbanError(f"看板不存在：{slug}")
            _mkdir_private(directory)
        return Board(directory / "board.db", slug)


def _boards_dir(home: Home) -> Path:
    root = home.kanban_dir / "boards"
    if home.kanban_dir.is_symlink() or root.is_symlink():
        raise KanbanError("看板目录不能是符号链接")
    return root


@contextmanager
def _catalog_lock(home: Home):
    _boards_dir(home)
    try:
        _mkdir_private(home.kanban_dir)
        fd = os.open(home.kanban_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)
    except OSError:
        raise KanbanError("无法访问看板目录，请检查目录权限和磁盘空间") from None
