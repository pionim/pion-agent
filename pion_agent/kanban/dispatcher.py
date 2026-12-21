import asyncio
import fcntl
import logging
import os
import signal
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, closing
from datetime import UTC, datetime
from pathlib import Path
from threading import Thread

from pion_agent.config import Config, load_env_file
from pion_agent.errors import UserFacingError
from pion_agent.paths import Home, _mkdir_private
from pion_agent.profiles import _existing_home

from . import workspace
from .boards import board_dir, list_boards, open_board
from .db import Board, KanbanError, Run, StaleRun, Task

Spawner = Callable[[Sequence[str], Path, Mapping[str, str], Path], int]
_LOG = logging.getLogger(__name__)


def worker_command(profile: str, board: str, task_id: int, run_id: int) -> list[str]:
    return [
        sys.executable, "-m", "pion_agent", "--profile", profile, "kanban-worker",
        "--board", board, "--task", str(task_id), "--run", str(run_id),
    ]


def worker_env(home: Home, gateway_socket: Path | None) -> dict[str, str]:
    excluded = load_env_file(home)
    env = {key: value for key, value in os.environ.items() if key not in excluded}
    env["PION_AGENT_HOME"] = str(home.base_root.absolute())
    env.pop("PION_AGENT_KANBAN_GATEWAY_SOCKET", None)
    if gateway_socket is not None:
        env["PION_AGENT_KANBAN_GATEWAY_SOCKET"] = str(gateway_socket.absolute())
    return env


class Dispatcher:
    _terminate_grace = 5.0

    def __init__(self, home: Home, config: Callable[[], Config], *, spawner: Spawner | None = None,
                 profile_exists: Callable[[str], bool] | None = None, gateway_socket: Path | None = None):
        self.home = home
        self._config = config
        self._spawner = spawner or self._spawn
        self._custom_spawner = spawner is not None
        self._profile_exists = profile_exists or self._has_profile
        self._gateway_socket = gateway_socket
        self._lock_fd: int | None = None
        self._loop_task: asyncio.Task | None = None
        self._stopping = asyncio.Event()
        self._tick_lock = asyncio.Lock()
        self._children: dict[int, subprocess.Popen] = {}
        self._owned: dict[int, tuple[str, int]] = {}
        self._exit_codes: dict[int, int] = {}
        self._finished: set[tuple[Path, int, int]] = set()
        self._now = lambda: datetime.now(UTC)

    def _has_profile(self, name: str) -> bool:
        try:
            _existing_home(name, {"PION_AGENT_HOME": str(self.home.base_root)})
        except UserFacingError:
            return False
        return True

    def _spawn(self, command: Sequence[str], cwd: Path, env: Mapping[str, str], log: Path) -> int:
        fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "ab") as stream:
            os.fchmod(fd, 0o600)
            process = subprocess.Popen(
                command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=stream,
                stderr=subprocess.STDOUT, start_new_session=True, umask=0o077,
            )
        self._children[process.pid] = process
        # Reap even if this dispatcher has stopped while the gateway is still alive.
        Thread(target=process.wait, daemon=True).start()
        return process.pid

    def _acquire_lock(self) -> bool:
        root = self.home.kanban_dir
        if root.is_symlink():
            raise KanbanError("看板目录不能是符号链接")
        _mkdir_private(root)
        fd = os.open(root / ".dispatcher.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        except BaseException:
            os.close(fd)
            raise
        self._lock_fd = fd
        return True

    async def run_once(self) -> dict:
        if self._lock_fd is not None or not self._acquire_lock():
            raise KanbanError("已有网关或手动调度正在调度看板。")
        try:
            return await self.tick()
        finally:
            self._release_lock()

    def _release_lock(self) -> None:
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    async def start(self) -> bool:
        if self._lock_fd is not None:
            return True
        if not self._acquire_lock():
            return False
        self._stopping.clear()
        self._loop_task = asyncio.create_task(self._loop())
        return True

    async def stop(self) -> None:
        self._stopping.set()
        if self._loop_task is not None:
            try:
                await asyncio.shield(self._loop_task)
            finally:
                if self._loop_task.done():
                    self._release_lock()
                    self._loop_task = None

    async def _loop(self) -> None:
        while not self._stopping.is_set():
            try:
                await self.tick()
            except (UserFacingError, OSError, sqlite3.Error, subprocess.SubprocessError):
                _LOG.warning("看板调度失败，将在下次节拍重试")
            try:
                await asyncio.wait_for(self._stopping.wait(), self._config().kanban_dispatch_interval)
            except TimeoutError:
                pass

    def _poll(self, pid: int) -> int | None:
        if pid in self._exit_codes:
            return self._exit_codes[pid]
        if pid in self._children:
            code = self._children[pid].poll()
        elif pid in self._owned:
            try:
                found, status = os.waitpid(pid, os.WNOHANG)
                code = os.waitstatus_to_exitcode(status) if found else None
            except ChildProcessError:
                code = None
        else:
            code = None
        if code is not None:
            self._exit_codes[pid] = code
        return code

    def _pid_exists(self, pid: int) -> bool:
        if pid <= 1:
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False

    def _alive(self, board: Board, run: Run) -> bool:
        pid = run.pid
        if pid is None or self._poll(pid) is not None or not self._pid_exists(pid):
            return False
        if pid in self._owned:
            return self._owned[pid] == (board.slug, run.id)
        if self._custom_spawner:
            return True
        # A persisted PID may have been reused while the gateway was offline.
        command = worker_command(run.profile, board.slug, run.task_id, run.id)
        result = subprocess.run(
            ["/bin/ps", "-ww", "-p", str(pid), "-o", "command="],
            capture_output=True, text=True, timeout=2, check=False,
        )
        return result.returncode == 0 and result.stdout.strip().endswith(" ".join(command[1:]))

    def _forget(self, board: Board, run_id: int, pid: int) -> None:
        if self._owned.get(pid) == (board.slug, run_id):
            self._owned.pop(pid)
            self._children.pop(pid, None)
            self._exit_codes.pop(pid, None)

    @staticmethod
    def _signal_group(pid: int, sig: int) -> bool:
        try:
            os.killpg(pid, sig)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            if sig == 0:
                return True
            raise

    async def _terminate(self, pid: int) -> None:
        if not self._signal_group(pid, signal.SIGTERM):
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._terminate_grace
        while self._signal_group(pid, 0):
            self._poll(pid)
            if loop.time() >= deadline:
                self._signal_group(pid, signal.SIGKILL)
                break
            await asyncio.sleep(min(0.02, max(0, deadline - loop.time())))
        deadline = loop.time() + 1
        while self._poll(pid) is None and self._pid_exists(pid):
            if loop.time() >= deadline:
                raise KanbanError("工作进程还未退出")
            await asyncio.sleep(0.01)

    async def _recover(self, board: Board, run: Run, config: Config, result: dict) -> None:
        task = board.get(run.task_id)
        alive = self._alive(board, run)
        try:
            if task.current_run != run.id or task.status == "archived":
                if alive and run.pid is not None:
                    await self._terminate(run.pid)
                return
            now = self._now()
            if run.pid is None and (now - run.heartbeat_at).total_seconds() <= config.kanban_heartbeat_timeout:
                # A claim can be committed while its workspace is still being prepared.
                return
            if not alive:
                code = self._poll(run.pid) if run.pid is not None else None
                if code == 78:
                    board.block(task.id, "工作进程配置不完整", actor="system", run_id=run.id)
                    result["blocked"].append(task.id)
                    result["reclaimed"].append(task.id)
                    return
                outcome, detail = (
                    ("violation", "工作进程退出前没有汇报结果") if code == 0 else
                    ("crashed", "工作进程异常退出")
                )
            elif (now - run.started_at).total_seconds() > (task.max_runtime or config.kanban_max_runtime):
                outcome, detail = "timed_out", "工作进程超过最长运行时间"
            elif (now - run.heartbeat_at).total_seconds() > config.kanban_heartbeat_timeout:
                outcome, detail = "crashed", "工作进程失去响应"
            else:
                return
            if alive and run.pid is not None:
                await self._terminate(run.pid)
            updated = board.fail_run(run.id, outcome, detail, failure_limit=config.kanban_failure_limit)
            result["reclaimed"].append(task.id)
            if updated.status == "blocked":
                result["blocked"].append(task.id)
        except StaleRun:
            pass

    async def _start_run(self, board: Board, task: Task, run: Run, config: Config, result: dict) -> bool:
        pid = None
        try:
            if not self._profile_exists(run.profile):
                board.block(task.id, f"受让的 profile 不存在：{run.profile}", actor="system", run_id=run.id)
                result["blocked"].append(task.id)
                return False
            cwd = await asyncio.to_thread(workspace.prepare, self.home, board, task)
            # A human may have reassigned the task after this tick's recovery scan.
            for previous in board.runs(task.id):
                if previous.id != run.id and previous.pid is not None and self._alive(board, previous):
                    await self._terminate(previous.pid)
            if board.get(task.id).current_run != run.id:
                return False
            pid = self._spawner(
                worker_command(run.profile, board.slug, task.id, run.id), cwd,
                worker_env(self.home, self._gateway_socket), workspace.log_path(self.home, board, task.id),
            )
            self._exit_codes.pop(pid, None)
            self._owned[pid] = (board.slug, run.id)
            board.run_started(run.id, pid)
        except Exception as error:  # noqa: BLE001 - injected spawners may raise any exception
            if pid is not None:
                await self._terminate(pid)
                self._forget(board, run.id, pid)
            if not isinstance(error, StaleRun):
                detail = str(error) if isinstance(error, KanbanError) else "无法启动工作进程"
                try:
                    updated = board.fail_run(run.id, "spawn_failed", detail, failure_limit=config.kanban_failure_limit)
                except StaleRun:
                    return False
                if updated.status == "blocked":
                    result["blocked"].append(task.id)
            return False
        result["spawned"].append(task.id)
        return True

    async def _finished_workers(self, board: Board, path: Path) -> tuple[int, bool]:
        live = 0
        busy = False
        for run in board.finished_runs_with_pid():
            if run.pid is None:
                continue
            key = (path, run.id, run.pid)
            if key in self._finished:
                continue
            if self._alive(board, run):
                if run.status == "released":
                    await self._terminate(run.pid)
                else:
                    live += 1
                    busy |= board.get(run.task_id).status in {"ready", "review"}
                    continue
            self._forget(board, run.id, run.pid)
            self._finished.add(key)
        return live, busy

    async def tick(self) -> dict:
        result = {key: [] for key in ("promoted", "spawned", "reclaimed", "blocked")}
        async with self._tick_lock:
            config = self._config()
            with ExitStack() as stack:
                boards = [
                    stack.enter_context(closing(open_board(self.home, slug))) for slug in list_boards(self.home)
                ]
                active = 0
                available_boards = []
                for board in boards:
                    result["promoted"].extend(board.promote_ready())
                    for run in board.active_runs():
                        await self._recover(board, run, config, result)
                    live, busy = await self._finished_workers(board, board_dir(self.home, board.slug))
                    active += live + len(board.active_runs())
                    if not busy:
                        available_boards.append(board)
                for board in available_boards:
                    claims = [board.claim_ready]
                    if config.kanban_auto_review:
                        claims.append(board.claim_reviews)
                    for claim in claims:
                        for task, run in claim(max(0, config.kanban_max_workers - active)):
                            active += await self._start_run(board, task, run, config, result)
                for board in boards:
                    directory = self.home.kanban_dir / "boards" / board.slug / "workspaces"
                    if directory.is_dir():
                        for entry in directory.iterdir():
                            if entry.name.isascii() and entry.name.isdecimal():
                                try:
                                    task = board.get(int(entry.name))
                                except KanbanError:
                                    continue
                                if task.status == "done":
                                    workspace.cleanup(self.home, board, task)
        return result
