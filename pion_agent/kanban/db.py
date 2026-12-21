from __future__ import annotations

import fcntl
import json
import os
import shutil
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, TypeVar

from pion_agent.errors import UserFacingError
from pion_agent.paths import _mkdir_private

_SCHEMA_VERSION = 1
_STATES = ("triage", "todo", "ready", "running", "blocked", "review", "done", "archived")
_NOTIFY = ("completed", "blocked", "gave_up", "changes_requested", "review_requested")
_MODES = ("notify", "wake", "both")
_FAILURES = ("crashed", "timed_out", "violation", "spawn_failed")
_MOVES = {
    "triage": ("todo", "ready"),
    "todo": ("triage",),
    "ready": ("triage",),
    "done": ("ready",),
    "archived": ("todo",),
}
_SCHEMA = (
    """
    CREATE TABLE tasks (
        id INTEGER PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL,
        assignee TEXT, priority INTEGER NOT NULL, tenant TEXT, workspace TEXT NOT NULL,
        idempotency_key TEXT, max_runtime INTEGER, created_by TEXT NOT NULL,
        implementer TEXT, reviewer TEXT, block_reason TEXT, failures INTEGER NOT NULL DEFAULT 0,
        current_run INTEGER REFERENCES runs(id), result TEXT, artifacts TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE UNIQUE INDEX task_idempotency ON tasks(idempotency_key)
    WHERE idempotency_key IS NOT NULL AND idempotency_key != '' AND status != 'archived'
    """,
    "CREATE INDEX task_queue ON tasks(status, priority DESC, created_at, id)",
    """
    CREATE TABLE dependencies (
        parent INTEGER NOT NULL REFERENCES tasks(id), child INTEGER NOT NULL REFERENCES tasks(id),
        PRIMARY KEY (parent, child)
    )
    """,
    "CREATE INDEX dependencies_by_child ON dependencies(child, parent)",
    """
    CREATE TABLE runs (
        id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id), kind TEXT NOT NULL,
        profile TEXT NOT NULL, pid INTEGER, status TEXT NOT NULL, started_at TEXT NOT NULL,
        heartbeat_at TEXT NOT NULL, finished_at TEXT, summary TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE UNIQUE INDEX task_active_run ON runs(task_id) WHERE status = 'running'",
    "CREATE INDEX runs_by_task ON runs(task_id, id)",
    """
    CREATE TABLE events (
        id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id),
        run_id INTEGER REFERENCES runs(id), kind TEXT NOT NULL, actor TEXT NOT NULL,
        detail TEXT NOT NULL, created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX events_by_task ON events(task_id, id)",
    """
    CREATE TABLE comments (
        id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id),
        author TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX comments_by_task ON comments(task_id, id)",
    """
    CREATE TABLE subscriptions (
        id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL REFERENCES tasks(id),
        profile TEXT NOT NULL, channel TEXT NOT NULL, chat_id TEXT NOT NULL,
        mode TEXT NOT NULL, last_event_id INTEGER NOT NULL,
        UNIQUE (task_id, profile, channel, chat_id)
    )
    """,
    "CREATE INDEX subscriptions_by_profile ON subscriptions(profile, id)",
)


class KanbanError(UserFacingError):
    pass


class StaleRun(KanbanError):
    pass


@dataclass(frozen=True)
class Task:
    id: int
    title: str
    body: str
    status: str
    assignee: str | None
    priority: int
    tenant: str | None
    workspace: str
    idempotency_key: str | None
    max_runtime: int | None
    created_by: str
    implementer: str | None
    reviewer: str | None
    block_reason: str | None
    failures: int
    current_run: int | None
    result: str | None
    artifacts: tuple[str, ...]
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class Run:
    id: int
    task_id: int
    kind: Literal["work", "review"]
    profile: str
    pid: int | None
    status: str
    started_at: datetime
    heartbeat_at: datetime
    finished_at: datetime | None
    summary: str


@dataclass(frozen=True)
class Event:
    id: int
    task_id: int
    run_id: int | None
    kind: str
    actor: str
    detail: str
    created_at: datetime


@dataclass(frozen=True)
class Comment:
    id: int
    task_id: int
    author: str
    body: str
    created_at: datetime


@dataclass(frozen=True)
class Subscription:
    id: int
    task_id: int
    profile: str
    channel: str
    chat_id: str
    mode: Literal["notify", "wake", "both"]
    last_event_id: int


_Record = TypeVar("_Record", Task, Run, Event, Comment, Subscription)


def _record(cls: type[_Record], row: sqlite3.Row) -> _Record:
    values = dict(row)
    for field in fields(cls):
        if field.name.endswith("_at") and values[field.name] is not None:
            values[field.name] = datetime.fromisoformat(values[field.name])
    if cls is Task:
        values["artifacts"] = tuple(json.loads(values["artifacts"]))
    return cls(**values)


def _require_status(task: Task, *allowed: str) -> None:
    if task.status not in allowed:
        raise KanbanError(f"任务 #{task.id} 的状态 {task.status} 不支持此操作")


class Board:
    slug: str

    def __init__(self, path: Path, slug: str, *, clock: Callable[[], datetime] | None = None):
        self.slug = slug
        self._clock = clock or (lambda: datetime.now(UTC))
        self._directory = path.parent
        self._directory_fd = None
        self._db = None
        try:
            _mkdir_private(path.parent)
            self._directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            # 打开的连接持共享锁，防止删除后 SQLite 仍持有旧文件。
            fcntl.flock(self._directory_fd, fcntl.LOCK_SH)
            init_fd = os.open(path.parent.absolute().parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                # 串行启用 WAL，避免第一次打开时竞争日志模式。
                fcntl.flock(init_fd, fcntl.LOCK_EX)
                fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                try:
                    os.fchmod(fd, 0o600)
                finally:
                    os.close(fd)
                self._db = sqlite3.connect(path, timeout=5, isolation_level=None)
                self._db.row_factory = sqlite3.Row
                self._db.execute("PRAGMA foreign_keys = ON")
                if self._db.execute("PRAGMA journal_mode = WAL").fetchone()[0] != "wal":
                    raise KanbanError("无法启用看板数据库的 WAL 模式")
                with self._write():
                    self._init_schema()
            finally:
                os.close(init_fd)
        except (OSError, sqlite3.Error):
            self.close()
            raise KanbanError("无法打开看板数据库，请检查目录权限或稍后重试") from None
        except BaseException:
            self.close()
            raise

    def _init_schema(self) -> None:
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            for statement in _SCHEMA:
                self._db.execute(statement)
            self._db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
        elif version != _SCHEMA_VERSION:
            raise KanbanError(f"不支持的看板数据库版本：{version}")

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None
        if self._directory_fd is not None:
            os.close(self._directory_fd)
            self._directory_fd = None

    def _remove_directory(self) -> None:
        if self.active_runs():
            raise KanbanError("看板上有运行中的任务，无法删除")
        try:
            fcntl.flock(self._directory_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise KanbanError("看板正在使用，关闭其他连接后才能删除") from None
        if self.active_runs():
            raise KanbanError("看板上有运行中的任务，无法删除")
        self._db.close()
        self._db = None
        shutil.rmtree(self._directory)

    @contextmanager
    def _write(self):
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._db.commit()
        except BaseException:
            self._db.rollback()
            raise

    def _now(self) -> str:
        now = self._clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        return now.astimezone(UTC).isoformat(timespec="microseconds")

    def _get(self, cls, table, identifier):
        row = self._db.execute(f"SELECT * FROM {table} WHERE id = ?", (identifier,)).fetchone()
        if row is None:
            name = {Task: "任务", Run: "运行", Subscription: "订阅", Comment: "评论"}[cls]
            raise KanbanError(f"{name}不存在：#{identifier}")
        return _record(cls, row)

    def _select(self, cls, sql, args=()):
        return [_record(cls, row) for row in self._db.execute(sql, args)]

    def _event(
        self, task_id: int, kind: str, actor: str, detail: str = "", run_id: int | None = None,
    ) -> int:
        return self._db.execute(
            "INSERT INTO events(task_id, run_id, kind, actor, detail, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (task_id, run_id, kind, actor, detail, self._now()),
        ).lastrowid

    def _update_task(self, task_id: int, **values) -> Task:
        values["updated_at"] = self._now()
        assignments = ", ".join(f"{name} = ?" for name in values)
        self._db.execute(f"UPDATE tasks SET {assignments} WHERE id = ?", (*values.values(), task_id))
        return self.get(task_id)

    def _dependencies_done(self, task_id: int) -> bool:
        return self._db.execute(
            "SELECT 1 FROM dependencies JOIN tasks ON tasks.id = parent "
            "WHERE child = ? AND status NOT IN ('done', 'archived') LIMIT 1",
            (task_id,),
        ).fetchone() is None

    def create_task(self, title: str, *, created_by: str, body: str = "", assignee: str | None = None,
                    parents: Sequence[int] = (), priority: int = 0, tenant: str | None = None,
                    workspace: str = "scratch", triage: bool = False, idempotency_key: str | None = None,
                    max_runtime: int | None = None,
                    subscriptions: Sequence[tuple[str, str, str, str]] = ()) -> tuple[Task, bool]:
        if not title.strip() or len(title) > 200:
            raise KanbanError("任务标题不能为空且最多 200 个字符")
        if len(body) > 20000:
            raise KanbanError("任务正文最多 20000 个字符")
        workspace_kind, separator, workspace_path = workspace.partition(":")
        if workspace != "scratch" and (
            not separator or workspace_kind not in ("dir", "worktree")
            or not Path(workspace_path).is_absolute()
        ):
            raise KanbanError("工作区必须是 scratch、dir:<绝对路径> 或 worktree:<绝对路径>")
        with self._write():
            if idempotency_key:
                row = self._db.execute(
                    "SELECT * FROM tasks WHERE idempotency_key = ? AND status != 'archived'",
                    (idempotency_key,),
                ).fetchone()
                if row is not None:
                    task = _record(Task, row)
                    for subscription in subscriptions:
                        self._subscribe(task.id, *subscription)
                    return task, False
            parents = tuple(dict.fromkeys(parents))
            parent_tasks = [self.get(parent) for parent in parents]
            status = "ready"
            if triage:
                status = "triage"
            elif any(parent.status != "done" for parent in parent_tasks):
                status = "todo"
            now = self._now()
            task_id = self._db.execute(
                "INSERT INTO tasks(title, body, status, assignee, priority, tenant, workspace, "
                "idempotency_key, max_runtime, created_by, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (title, body, status, assignee, priority, tenant, workspace,
                 idempotency_key, max_runtime, created_by, now, now),
            ).lastrowid
            self._db.executemany(
                "INSERT INTO dependencies(parent, child) VALUES (?, ?)",
                ((parent, task_id) for parent in parents),
            )
            created_event = self._event(task_id, "created", created_by)
            for subscription in subscriptions:
                self._subscribe(task_id, *subscription, last_event_id=created_event)
            return self.get(task_id), True

    def get(self, task_id: int) -> Task:
        return self._get(Task, "tasks", task_id)

    def list(self, *, status: str | None = None, assignee: str | None = None, tenant: str | None = None,
             include_archived: bool = False, limit: int = 200) -> list[Task]:
        clauses = ["1 = 1"]
        args = []
        if status is None and not include_archived:
            clauses.append("status != 'archived'")
        for column, value in (("status", status), ("assignee", assignee), ("tenant", tenant)):
            if value is not None:
                clauses.append(f"{column} = ?")
                args.append(value)
        where = " AND ".join(clauses)
        return self._select(
            Task, f"SELECT * FROM tasks WHERE {where} ORDER BY id LIMIT ?", (*args, max(0, limit)),
        )

    def stats(self) -> dict[str, int]:
        counts = dict.fromkeys(_STATES, 0)
        counts.update(dict(self._db.execute("SELECT status, COUNT(*) FROM tasks GROUP BY status")))
        return counts

    def parents(self, task_id: int) -> list[Task]:
        self.get(task_id)
        return self._select(
            Task, "SELECT tasks.* FROM dependencies JOIN tasks ON tasks.id = parent "
            "WHERE child = ? ORDER BY tasks.id", (task_id,),
        )

    def children(self, task_id: int) -> list[Task]:
        self.get(task_id)
        return self._select(
            Task, "SELECT tasks.* FROM dependencies JOIN tasks ON tasks.id = child "
            "WHERE parent = ? ORDER BY tasks.id", (task_id,),
        )

    def link(self, parent: int, child: int, *, actor: str) -> None:
        with self._write():
            parent_task, child_task = self.get(parent), self.get(child)
            cyclic = self._db.execute(
                """
                WITH RECURSIVE descendants(id) AS (
                    VALUES (?) UNION SELECT child FROM dependencies JOIN descendants ON parent = id
                )
                SELECT 1 FROM descendants WHERE id = ?
                """,
                (child, parent),
            ).fetchone()
            if cyclic:
                raise KanbanError("不能关联任务自身或形成循环依赖")
            inserted = self._db.execute(
                "INSERT OR IGNORE INTO dependencies(parent, child) VALUES (?, ?)", (parent, child),
            ).rowcount
            if inserted:
                if child_task.status == "ready" and parent_task.status not in ("done", "archived"):
                    self._update_task(child, status="todo")
                else:
                    self._update_task(child)
                self._event(child, "linked", actor, f"添加依赖 #{parent}")

    def unlink(self, parent: int, child: int, *, actor: str) -> None:
        with self._write():
            self.get(parent)
            self.get(child)
            removed = self._db.execute(
                "DELETE FROM dependencies WHERE parent = ? AND child = ?", (parent, child),
            ).rowcount
            if removed:
                self._update_task(child)
                self._event(child, "linked", actor, f"移除依赖 #{parent}")

    def _finish_run(self, run_id: int | None, status: str, summary: str) -> None:
        if run_id is not None:
            self._db.execute(
                "UPDATE runs SET status = ?, summary = ?, finished_at = ? WHERE id = ?",
                (status, summary, self._now(), run_id),
            )

    def _transition(self, task: Task, kind: str, status: str, *, actor: str, detail: str = "",
                    run_status: str = "released", **values) -> Task:
        self._finish_run(task.current_run, run_status, detail)
        updated = self._update_task(task.id, status=status, current_run=None, **values)
        self._event(task.id, kind, actor, detail, task.current_run)
        return updated

    def assign(self, task_id: int, profile: str | None, *, actor: str) -> Task:
        with self._write():
            task = self.get(task_id)
            if task.assignee == profile:
                return task
            if task.status == "running":
                return self._transition(
                    task, "assigned", "ready", actor=actor, detail=profile or "",
                    assignee=profile, failures=0,
                )
            updated = self._update_task(task_id, assignee=profile, failures=0)
            self._event(task_id, "assigned", actor, profile or "")
            return updated

    def _add_comment(self, task_id: int, author: str, body: str) -> Comment:
        comment_id = self._db.execute(
            "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
            (task_id, author, body, self._now()),
        ).lastrowid
        return self._get(Comment, "comments", comment_id)

    def comment(self, task_id: int, author: str, body: str) -> Comment:
        with self._write():
            self.get(task_id)
            comment = self._add_comment(task_id, author, body)
            self._event(task_id, "commented", author, body)
            return comment

    def comments(self, task_id: int) -> list[Comment]:
        self.get(task_id)
        return self._select(Comment, "SELECT * FROM comments WHERE task_id = ? ORDER BY id", (task_id,))

    def move(self, task_id: int, status: str, *, actor: str) -> Task:
        with self._write():
            task = self.get(task_id)
            if status not in _MOVES.get(task.status, ()):
                raise KanbanError(f"不能将任务 #{task_id} 从 {task.status} 移到 {status}")
            if task.status == "archived" and task.idempotency_key:
                # 恢复历史任务时，若键已被新任务使用，保留新任务的幂等身份。
                existing = self._db.execute(
                    "SELECT 1 FROM tasks WHERE idempotency_key = ? AND status != 'archived'",
                    (task.idempotency_key,),
                ).fetchone()
                if existing:
                    return self._transition(
                        task, "moved", status, actor=actor, detail=status, idempotency_key=None,
                    )
            return self._transition(task, "moved", status, actor=actor, detail=status)

    def _validate_report(self, task: Task, run_id: int | None) -> Run | None:
        if run_id is None:
            return None
        if task.current_run != run_id:
            raise StaleRun(f"运行 #{run_id} 已失效，无法汇报任务 #{task.id}")
        return self.get_run(run_id)

    def block(self, task_id: int, reason: str, *, actor: str, run_id: int | None = None) -> Task:
        with self._write():
            task = self.get(task_id)
            self._validate_report(task, run_id)
            _require_status(task, "running", "ready", "todo", "review")
            if not reason.strip():
                raise KanbanError("阻塞原因不能为空")
            return self._transition(
                task, "blocked", "blocked", actor=actor, detail=reason, block_reason=reason,
                run_status="blocked" if run_id is not None else "released",
            )

    def unblock(self, task_id: int, *, actor: str) -> Task:
        with self._write():
            task = self.get(task_id)
            _require_status(task, "blocked")
            status = "ready" if self._dependencies_done(task_id) else "todo"
            return self._transition(
                task, "unblocked", status, actor=actor, failures=0, block_reason=None,
            )

    def approve(self, task_id: int, *, actor: str) -> Task:
        with self._write():
            task = self.get(task_id)
            _require_status(task, "review")
            return self._transition(
                task, "approved", "done", actor=actor, failures=0, block_reason=None,
            )

    def archive(self, task_id: int, *, actor: str) -> Task:
        with self._write():
            task = self.get(task_id)
            if task.status == "archived":
                return task
            return self._transition(task, "archived", "archived", actor=actor)

    def complete(self, task_id: int, summary: str, *, actor: str, run_id: int | None = None,
                 artifacts: Sequence[str] = ()) -> Task:
        with self._write():
            task = self.get(task_id)
            self._validate_report(task, run_id)
            if run_id is None:
                _require_status(task, "ready", "blocked", "review")
            else:
                _require_status(task, "running", "review")
            return self._transition(
                task, "completed", "done", actor=actor, detail=summary,
                run_status="completed" if run_id is not None else "released",
                result=summary, artifacts=json.dumps(tuple(artifacts)), failures=0, block_reason=None,
            )

    def request_review(self, task_id: int, summary: str, *, run_id: int, reviewer: str | None,
                       artifacts: Sequence[str] = ()) -> Task:
        with self._write():
            task = self.get(task_id)
            run = self._validate_report(task, run_id)
            _require_status(task, "running")
            if run is None:
                raise KanbanError("请求评审需要当前运行编号")
            return self._transition(
                task, "review_requested", "review", actor=run.profile, detail=summary,
                run_status="completed", implementer=task.assignee, reviewer=reviewer,
                result=summary, artifacts=json.dumps(tuple(artifacts)),
            )

    def request_changes(self, task_id: int, reason: str, *, actor: str, run_id: int | None = None) -> Task:
        with self._write():
            task = self.get(task_id)
            self._validate_report(task, run_id)
            _require_status(task, "review")
            self._add_comment(task_id, actor, reason)
            status = "ready" if self._dependencies_done(task_id) else "todo"
            return self._transition(
                task, "changes_requested", status, actor=actor, detail=reason,
                run_status="completed" if run_id is not None else "released",
                assignee=task.implementer,
            )

    def promote_ready(self) -> list[int]:
        with self._write():
            tasks = self._select(Task, "SELECT * FROM tasks WHERE status = 'todo' ORDER BY id")
            promoted = []
            for task in tasks:
                if self._dependencies_done(task.id):
                    self._transition(task, "promoted", "ready", actor="system")
                    promoted.append(task.id)
            return promoted

    def _claim(self, limit: int, kind: Literal["work", "review"]) -> list[tuple[Task, Run]]:
        status, profile_field = ("ready", "assignee") if kind == "work" else ("review", "reviewer")
        with self._write():
            tasks = self._select(
                Task, f"SELECT * FROM tasks WHERE status = ? AND current_run IS NULL "
                f"AND {profile_field} IS NOT NULL AND {profile_field} != '' "
                "ORDER BY priority DESC, created_at, id LIMIT ?",
                (status, max(limit, 0)),
            )
            claimed = []
            for task in tasks:
                profile = getattr(task, profile_field)
                now = self._now()
                run_id = self._db.execute(
                    "INSERT INTO runs(task_id, kind, profile, status, started_at, heartbeat_at) "
                    "VALUES (?, ?, ?, 'running', ?, ?)", (task.id, kind, profile, now, now),
                ).lastrowid
                updated = self._update_task(
                    task.id, status="running" if kind == "work" else "review", current_run=run_id,
                )
                self._event(task.id, "claimed", profile, run_id=run_id)
                claimed.append((updated, self.get_run(run_id)))
            return claimed

    def claim_ready(self, limit: int) -> list[tuple[Task, Run]]:
        return self._claim(limit, "work")

    def claim_reviews(self, limit: int) -> list[tuple[Task, Run]]:
        # 自动评审由调用方的调度配置决定。
        return self._claim(limit, "review")

    def _current_run(self, run_id: int) -> tuple[Task, Run]:
        try:
            run = self.get_run(run_id)
        except KanbanError:
            raise StaleRun(f"运行 #{run_id} 不存在或已失效") from None
        task = self.get(run.task_id)
        if task.current_run != run_id or run.status != "running":
            raise StaleRun(f"运行 #{run_id} 已失效")
        return task, run

    def run_started(self, run_id: int, pid: int) -> None:
        with self._write():
            task, run = self._current_run(run_id)
            if run.pid == pid:
                return
            if run.pid is not None:
                raise KanbanError(f"运行 #{run_id} 已记录进程号")
            self._db.execute("UPDATE runs SET pid = ? WHERE id = ?", (pid, run_id))
            self._event(task.id, "spawned", run.profile, str(pid), run_id)

    def heartbeat(self, run_id: int) -> None:
        with self._write():
            self._current_run(run_id)
            self._db.execute("UPDATE runs SET heartbeat_at = ? WHERE id = ?", (self._now(), run_id))

    def fail_run(self, run_id: int, outcome: str, detail: str, *, failure_limit: int) -> Task:
        with self._write():
            task, run = self._current_run(run_id)
            if outcome not in _FAILURES:
                raise KanbanError("无效的运行失败类型")
            failures = task.failures + 1
            gave_up = failures >= failure_limit
            status = "blocked" if gave_up else ("review" if run.kind == "review" else "ready")
            return self._transition(
                task, "gave_up" if gave_up else outcome, status, actor="system", detail=detail,
                run_status=outcome, failures=failures,
                block_reason=(detail or "运行连续失败") if gave_up else None,
            )

    def release_run(self, run_id: int, detail: str) -> Task:
        with self._write():
            task, _ = self._current_run(run_id)
            _require_status(task, "running")
            return self._transition(task, "released", "ready", actor="system", detail=detail)

    def get_run(self, run_id: int) -> Run:
        return self._get(Run, "runs", run_id)

    def runs(self, task_id: int) -> list[Run]:
        self.get(task_id)
        return self._select(Run, "SELECT * FROM runs WHERE task_id = ? ORDER BY id", (task_id,))

    def active_runs(self) -> list[Run]:
        return self._select(Run, "SELECT * FROM runs WHERE status = 'running' ORDER BY id")

    def events(self, *, task_id: int | None = None, after: int = 0, limit: int = 500,
               newest_first: bool = False) -> list[Event]:
        sql = "SELECT * FROM events WHERE id > ?"
        args = [after]
        if task_id is not None:
            sql += " AND task_id = ?"
            args.append(task_id)
        order = "DESC" if newest_first else "ASC"
        return self._select(Event, f"{sql} ORDER BY id {order} LIMIT ?", (*args, max(0, limit)))

    def _subscribe(self, task_id: int, profile: str, channel: str, chat_id: str, mode: str, *,
                   last_event_id: int | None = None) -> Subscription:
        if mode not in _MODES:
            raise KanbanError("订阅方式必须是 notify、wake 或 both")
        row = self._db.execute(
            """
            INSERT INTO subscriptions(task_id, profile, channel, chat_id, mode, last_event_id)
            VALUES (?, ?, ?, ?, ?, COALESCE(?, (SELECT COALESCE(MAX(id), 0) FROM events)))
            ON CONFLICT(task_id, profile, channel, chat_id) DO UPDATE SET mode = excluded.mode
            RETURNING *
            """,
            (task_id, profile, channel, chat_id, mode, last_event_id),
        ).fetchone()
        return _record(Subscription, row)

    def subscribe(self, task_id: int, profile: str, channel: str, chat_id: str, mode: str) -> Subscription:
        with self._write():
            self.get(task_id)
            return self._subscribe(task_id, profile, channel, chat_id, mode)

    def unsubscribe(self, task_id: int, profile: str, channel: str, chat_id: str) -> bool:
        with self._write():
            return self._db.execute(
                "DELETE FROM subscriptions WHERE task_id = ? AND profile = ? AND channel = ? AND chat_id = ?",
                (task_id, profile, channel, chat_id),
            ).rowcount > 0

    def subscriptions(self, *, profile: str | None = None, task_id: int | None = None) -> list[Subscription]:
        query = "SELECT * FROM subscriptions WHERE 1 = 1"
        args = []
        for column, value in (("profile", profile), ("task_id", task_id)):
            if value is not None:
                query += f" AND {column} = ?"
                args.append(value)
        return self._select(Subscription, query + " ORDER BY id", args)

    def claim_events(self, subscription_id: int) -> list[Event]:
        with self._write():
            subscription = self._get(Subscription, "subscriptions", subscription_id)
            placeholders = ", ".join("?" for _ in _NOTIFY)
            events = self._select(
                Event, f"SELECT * FROM events WHERE task_id = ? AND id > ? "
                f"AND kind IN ({placeholders}) ORDER BY id",
                (subscription.task_id, subscription.last_event_id, *_NOTIFY),
            )
            if events:
                self._db.execute(
                    "UPDATE subscriptions SET last_event_id = ? WHERE id = ?",
                    (events[-1].id, subscription_id),
                )
            return events

    def rewind(self, subscription_id: int, to_event_id: int) -> None:
        with self._write():
            subscription = self._get(Subscription, "subscriptions", subscription_id)
            if not 0 <= to_event_id <= subscription.last_event_id:
                raise KanbanError("只能将订阅游标退回到已读取的事件范围内")
            self._db.execute(
                "UPDATE subscriptions SET last_event_id = ? WHERE id = ?",
                (to_event_id, subscription_id),
            )

    def unsubscribed_events(self, after: int) -> list[Event]:
        placeholders = ", ".join("?" for _ in _NOTIFY)
        return self._select(
            Event, f"SELECT * FROM events WHERE id > ? AND kind IN ({placeholders}) "
            "AND NOT EXISTS (SELECT 1 FROM subscriptions WHERE subscriptions.task_id = events.task_id) "
            "ORDER BY id",
            (after, *_NOTIFY),
        )

    def finished_runs_with_pid(self) -> list[Run]:
        return self._select(
            Run, "SELECT * FROM runs WHERE pid IS NOT NULL AND status != 'running' ORDER BY id",
        )
