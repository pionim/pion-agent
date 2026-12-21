import sqlite3
from contextlib import closing
from stat import S_IMODE

import pytest

from pion_agent.kanban.boards import (
    DEFAULT_BOARD,
    board_dir,
    create_board,
    current_board,
    list_boards,
    open_board,
    remove_board,
    use_board,
)
from pion_agent.kanban.db import KanbanError
from pion_agent.paths import resolve_home


def test_board_lifecycle(home):
    assert current_board(home) == DEFAULT_BOARD == "default"
    assert list_boards(home) == ["default"]
    with pytest.raises(KanbanError):
        open_board(home, "missing")
    with pytest.raises(KanbanError):
        use_board(home, "missing")
    with pytest.raises(KanbanError):
        remove_board(home, "default")
    with closing(open_board(home)) as board:
        assert board.slug == "default"
    assert (board_dir(home, "default") / "board.db").is_file()
    create_board(home, "project_1")
    assert list_boards(home) == ["default", "project_1"]
    use_board(home, "project_1")
    assert current_board(home) == "project_1"
    with closing(open_board(home)) as board:
        assert board.slug == "project_1"
    remove_board(home, "project_1")
    assert current_board(home) == "default"
    assert list_boards(home) == ["default"]
    assert not board_dir(home, "project_1").exists()


@pytest.mark.parametrize("slug", ["", "../outside", "Upper", "_hidden", "a" * 65])
def test_invalid_board_name(home, slug):
    for operation in (board_dir, create_board, remove_board, open_board, use_board):
        with pytest.raises(KanbanError):
            operation(home, slug)
    assert list_boards(home) == ["default"]


def test_remove_board_rejects_running_task(home):
    create_board(home, "project")
    with closing(open_board(home, "project")) as board:
        task, _ = board.create_task("任务", created_by="owner", assignee="worker")
        board.claim_ready(1)
    with pytest.raises(KanbanError):
        remove_board(home, "project")
    with closing(open_board(home, "project")) as board:
        assert board.get(task.id).status == "running"


def test_profiles_share_board_and_private_storage(home):
    worker = resolve_home("worker", {"PION_AGENT_HOME": str(home.root)})
    create_board(home, "private")
    use_board(worker, "private")
    assert current_board(home) == "private"
    assert worker.kanban_dir == home.kanban_dir == home.root / "kanban"
    directory = board_dir(home, "private")
    assert directory == home.root / "kanban" / "boards" / "private"
    with closing(open_board(home)) as board, closing(open_board(worker)) as other:
        task, _ = board.create_task("共用任务", created_by="owner")
        assert other.get(task.id) == task
        for path in (home.kanban_dir, directory.parent, directory):
            assert S_IMODE(path.stat().st_mode) == 0o700
        for name in ("board.db", "board.db-wal", "board.db-shm"):
            assert S_IMODE((directory / name).stat().st_mode) == 0o600
        assert S_IMODE((home.kanban_dir / "current").stat().st_mode) == 0o600
        with closing(sqlite3.connect(directory / "board.db")) as db:
            assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
            assert db.execute("PRAGMA user_version").fetchone()[0] > 0


@pytest.mark.parametrize("component", ["kanban", "boards"])
def test_catalog_rejects_symlinked_storage(home, tmp_path, component):
    outside = tmp_path / "other"
    outside.mkdir()
    target = home.kanban_dir
    if component == "boards":
        target.mkdir()
        target /= "boards"
    target.symlink_to(outside, target_is_directory=True)
    with pytest.raises(KanbanError):
        open_board(home)
    assert list(outside.iterdir()) == []


def test_remove_board_cannot_unlink_an_open_database(home):
    create_board(home, "project")
    with closing(open_board(home, "project")) as board:
        with pytest.raises(KanbanError, match="正在使用"):
            remove_board(home, "project")
        task, _ = board.create_task("任务", created_by="owner")
        assert board.get(task.id) == task
    remove_board(home, "project")
    assert list_boards(home) == ["default"]
