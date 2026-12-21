from contextlib import closing
from pathlib import Path

import pytest

from pion_agent.gitio import run_git
from pion_agent.kanban.boards import open_board
from pion_agent.kanban.db import KanbanError
from pion_agent.kanban.workspace import cleanup, prepare, save_artifacts


@pytest.fixture
def board(home):
    with closing(open_board(home)) as board:
        yield board


def task(board, workspace="scratch"):
    return board.create_task("任务", workspace=workspace, created_by="owner")[0]


def test_scratch(home, board):
    item = task(board)
    path = prepare(home, board, item)
    assert path == home.kanban_dir / "boards/default/workspaces" / str(item.id)
    assert path.is_dir() and path.stat().st_mode & 0o777 == 0o700
    cleanup(home, board, item)
    assert not path.exists()


def test_dir(home, board, tmp_path):
    item = task(board, f"dir:{tmp_path}")
    assert prepare(home, board, item) == tmp_path
    cleanup(home, board, item)
    assert tmp_path.is_dir()


@pytest.mark.parametrize("path", ["relative", "/no-such-pion-workspace"])
def test_invalid_dir(home, board, path):
    with pytest.raises(KanbanError):
        prepare(home, board, task(board, f"dir:{path}"))


def test_worktree(home, board, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(["init"], cwd=repo)
    run_git(["-c", "user.email=test@example.test", "-c", "user.name=Test",
             "commit", "--allow-empty", "-m", "initial"], cwd=repo)
    item = task(board, f"worktree:{repo}")
    path = prepare(home, board, item)
    assert path == repo / ".worktrees" / f"kanban-{item.id}"
    assert run_git(["branch", "--show-current"], cwd=path).strip() == f"kanban/default-{item.id}"
    (path / "marker").touch()
    assert prepare(home, board, item) == path
    cleanup(home, board, item)
    assert (path / "marker").is_file()


@pytest.mark.parametrize("case", ["outside", "symlink", "missing", "directory", "fifo", "count", "size"])
def test_rejects_artifacts(home, board, tmp_path, case):
    import os

    item = task(board)
    root = prepare(home, board, item)
    file = root / "file"
    file.touch()
    paths = ["file"]
    if case == "outside":
        outside = tmp_path / "outside"
        outside.touch()
        paths = [str(outside)]
    elif case == "symlink":
        (root / "link").symlink_to(file)
        paths = ["link"]
    elif case == "missing":
        paths = ["missing"]
    elif case == "directory":
        paths = ["."]
    elif case == "fifo":
        os.mkfifo(root / "pipe")
        paths = ["pipe"]
    elif case == "count":
        paths *= 21
    else:
        with file.open("wb") as stream:
            stream.truncate(50 * 1024 * 1024 + 1)
    with pytest.raises(KanbanError):
        save_artifacts(home, board, item, root, paths)


def test_saves_private_artifacts(home, board):
    item = task(board)
    root = prepare(home, board, item)
    source = root / "file"
    source.write_text("交付")
    saved, = map(Path, save_artifacts(home, board, item, root, ["file"]))
    cleanup(home, board, item)
    assert saved == home.kanban_dir / "boards/default/artifacts" / str(item.id) / "file"
    assert saved.read_text() == "交付"
    assert saved.stat().st_mode & 0o777 == 0o600
