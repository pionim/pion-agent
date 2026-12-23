import json
import os
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pion_agent.apikeys import redact_credentials
from pion_agent.errors import UserFacingError

_SCHEMA_VERSION = 3
_CREATE_SEARCH_INDEX = "CREATE VIRTUAL TABLE messages_fts USING fts5(text, tokenize='trigram')"
_SEARCH_INDEX_SHADOWS = ("config", "content", "data", "docsize", "idx")
_SCHEMA = (
    """
    CREATE TABLE sessions (
        id INTEGER PRIMARY KEY,
        conversation_key TEXT NOT NULL,
        system_prompt TEXT NOT NULL,
        created_at REAL NOT NULL,
        is_current INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE UNIQUE INDEX current_session_per_conversation
    ON sessions (conversation_key) WHERE is_current = 1
    """,
    """
    CREATE TABLE messages (
        id INTEGER PRIMARY KEY,
        session_id INTEGER NOT NULL REFERENCES sessions (id),
        message_json TEXT NOT NULL
    )
    """,
    "CREATE INDEX messages_by_session ON messages (session_id, id)",
    """
    CREATE TABLE seen_events (
        channel TEXT NOT NULL,
        event_id TEXT NOT NULL,
        PRIMARY KEY (channel, event_id)
    )
    """,
)


@dataclass(frozen=True)
class Session:
    id: int
    conversation_key: str
    system_prompt: str
    created_at: float
    role: str


@dataclass(frozen=True)
class StoredMessage:
    id: int
    message: dict
    created_at: float


@dataclass(frozen=True)
class Checkpoint:
    id: int
    session_id: int
    version: int
    upto_message_id: int
    summary: str
    created_at: float


@dataclass(frozen=True)
class SearchScope:
    role: str | None = None
    conversation_key: str | None = None
    exclude_session_id: int | None = None


@dataclass(frozen=True)
class SearchHit:
    session_id: int
    message_id: int
    role: str
    created_at: float
    snippet: str


@dataclass(frozen=True)
class SessionInfo:
    id: int
    conversation_key: str
    role: str
    created_at: float
    message_count: int
    first_user_text: str


def _message_text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block["text"] for block in content
            if isinstance(block, dict) and block.get("type") == "text"
            and isinstance(block.get("text"), str) and block["text"]
        )
    return ""


def _indexed_text(message: dict) -> str | None:
    if message.get("role") in ("user", "assistant"):
        return _message_text(message) or None
    return None


def _drop_search_index(db: sqlite3.Connection) -> None:
    try:
        db.execute("DROP TABLE IF EXISTS messages_fts")
    except sqlite3.DatabaseError as error:
        if (error.sqlite_errorcode & 0xff) not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_ERROR):
            raise
        # SQLite must connect to a virtual table to drop it normally. If its
        # shadow tables prevent that, remove only the known FTS schema entry.
        db.execute("PRAGMA writable_schema = ON")
        try:
            cursor = db.execute(
                "DELETE FROM sqlite_schema WHERE type = 'table' AND name = 'messages_fts' AND sql = ?",
                (_CREATE_SEARCH_INDEX,),
            )
            if cursor.rowcount != 1:
                raise
        finally:
            db.execute("PRAGMA writable_schema = RESET")

    # Also clear leftovers when the virtual table entry was already missing.
    for suffix in _SEARCH_INDEX_SHADOWS:
        db.execute(f"DROP TABLE IF EXISTS messages_fts_{suffix}")


def _search_index_matches(db: sqlite3.Connection) -> bool:
    return db.execute("""
        SELECT 1 FROM messages AS m LEFT JOIN messages_fts AS f ON f.rowid = m.id
        WHERE f.text IS NOT indexed_text(m.message_json)
           OR (f.rowid IS NOT NULL AND f.text IS NULL)
        UNION ALL
        SELECT 1 FROM messages_fts AS f LEFT JOIN messages AS m ON m.id = f.rowid
        WHERE m.id IS NULL
        LIMIT 1
    """).fetchone() is None


def _search_index_integrity(db: sqlite3.Connection) -> bool:
    if sqlite3.sqlite_version_info >= (3, 44, 0):
        return db.execute("PRAGMA integrity_check('messages_fts')").fetchall() == [("ok",)]

    # Older SQLite versions cannot check virtual tables through the read-only
    # pragma. Run the FTS5 command on a disposable copy of the shadow tables.
    with closing(sqlite3.connect("")) as scratch, scratch:
        scratch.execute(_CREATE_SEARCH_INDEX)
        for suffix in _SEARCH_INDEX_SHADOWS:
            table = f"messages_fts_{suffix}"
            rows = db.execute(f"SELECT * FROM {table}")
            placeholders = ", ".join("?" for _ in rows.description)
            scratch.execute(f"DELETE FROM {table}")
            scratch.executemany(f"INSERT INTO {table} VALUES ({placeholders})", rows)
        scratch.execute("INSERT INTO messages_fts (messages_fts) VALUES ('integrity-check')")
    return True


def _search_index_healthy(db: sqlite3.Connection) -> bool:
    tables = {name for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}
    if "messages_fts" not in tables or any(
        f"messages_fts_{suffix}" not in tables for suffix in _SEARCH_INDEX_SHADOWS
    ):
        return False
    if db.execute("SELECT 1 FROM messages_fts_config WHERE k = 'version'").fetchone() is None:
        return False
    try:
        return _search_index_integrity(db) and _search_index_matches(db)
    except sqlite3.DatabaseError as error:
        if (error.sqlite_errorcode & 0xff) == sqlite3.SQLITE_CORRUPT or str(error) in (
            "invalid fts5 file format", "vtable constructor failed: messages_fts",
        ):
            return False
        raise


def maintain_search_index(path: Path, *, rebuild: bool = False) -> bool | None:
    # A read-only WAL snapshot keeps checks consistent while writers proceed.
    mode = "rw" if rebuild else "ro"
    with closing(sqlite3.connect(path.resolve().as_uri() + f"?mode={mode}", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE" if rebuild else "BEGIN")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version in (0, 1, 2):
            return None
        if version != _SCHEMA_VERSION:
            raise ValueError("Unsupported session database schema")
        db.create_function(
            "indexed_text", 1, lambda raw: _indexed_text(json.loads(raw)), deterministic=True,
        )
        if not rebuild:
            return _search_index_healthy(db)
        _drop_search_index(db)
        db.execute(_CREATE_SEARCH_INDEX)
        db.execute("""
            INSERT INTO messages_fts (rowid, text)
            SELECT id, indexed_text(message_json) FROM messages
            WHERE indexed_text(message_json) IS NOT NULL
        """)
        db.execute("INSERT INTO messages_fts (messages_fts) VALUES ('integrity-check')")
        if not _search_index_matches(db):
            raise ValueError("Search index verification failed")
        return True


def _scope_conditions(scope: SearchScope) -> tuple[str, list]:
    conditions, params = [], []
    for condition, value in (
        ("s.role = ?", scope.role),
        ("s.conversation_key = ?", scope.conversation_key),
        ("s.id != ?", scope.exclude_session_id),
    ):
        if value is not None:
            conditions.append(condition)
            params.append(value)
    return " AND ".join(conditions) or "1", params


def _like_pattern(term: str) -> str | None:
    pattern = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    # SQLite 的 LIKE 会在 NUL 处截断，并限制模式的字节数。
    return pattern if "\x00" not in term and len(pattern.encode()) <= 50000 else None


def _snippet(text: str, pattern: re.Pattern[str]) -> str:
    match = pattern.search(text)
    start = max(0, match.start() - 60) if match else 0
    end = min(len(text), match.end() + 60) if match else min(len(text), 120)
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


class Store:
    def __init__(self, path: Path):
        # 先设定数据库文件权限，SQLite 会沿用该权限创建 WAL 和 SHM。
        try:
            os.chmod(path, 0o600)
        except FileNotFoundError:
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                os.chmod(path, 0o600)
            else:
                os.close(fd)
                os.chmod(path, 0o600)

        self._db = sqlite3.connect(path)
        try:
            self._db.execute("PRAGMA foreign_keys = ON")
            mode = self._db.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            if mode != "wal":
                raise UserFacingError("无法启用会话数据库的 WAL 模式。")
            self._initialize_schema()
        except BaseException:
            self._db.close()
            raise

    def _initialize_schema(self) -> None:
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            if version == _SCHEMA_VERSION:
                return
            if version not in (0, 1, 2):
                raise UserFacingError(f"不支持的会话数据库版本：{version}")
            if version == 0:
                for statement in _SCHEMA:
                    self._db.execute(statement)
            if version < 2:
                self._db.execute(
                    "ALTER TABLE sessions ADD COLUMN role TEXT NOT NULL DEFAULT 'owner'"
                )
                self._db.execute("""
                    CREATE TABLE session_data (
                        session_id INTEGER NOT NULL REFERENCES sessions (id),
                        key TEXT NOT NULL,
                        value_json TEXT NOT NULL,
                        PRIMARY KEY (session_id, key)
                    )
                """)
            self._upgrade_to_v3()
            self._db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

    def _upgrade_to_v3(self) -> None:
        self._db.execute("ALTER TABLE messages ADD COLUMN role TEXT")
        self._db.execute("ALTER TABLE messages ADD COLUMN created_at REAL")
        self._db.execute("""
            CREATE TABLE checkpoints (
                id INTEGER PRIMARY KEY,
                session_id INTEGER NOT NULL REFERENCES sessions (id),
                version INTEGER NOT NULL,
                upto_message_id INTEGER NOT NULL REFERENCES messages (id),
                summary TEXT NOT NULL,
                created_at REAL NOT NULL,
                UNIQUE (session_id, version)
            )
        """)
        self._db.execute(_CREATE_SEARCH_INDEX)
        rows = self._db.execute("""
            SELECT m.id, m.message_json, s.created_at
            FROM messages AS m JOIN sessions AS s ON s.id = m.session_id
            ORDER BY m.id
        """)
        for message_id, message_json, created_at in rows:
            message = json.loads(message_json)
            self._db.execute(
                "UPDATE messages SET role = ?, created_at = ? WHERE id = ?",
                (message.get("role"), created_at, message_id),
            )
            self._index_message(message_id, message)

    def current_session(self, conversation_key: str) -> Session | None:
        row = self._db.execute(
            """
            SELECT id, conversation_key, system_prompt, created_at, role
            FROM sessions WHERE conversation_key = ? AND is_current = 1
            """,
            (conversation_key,),
        ).fetchone()
        return Session(*row) if row is not None else None

    def get_session(self, session_id: int) -> Session | None:
        row = self._db.execute(
            "SELECT id, conversation_key, system_prompt, created_at, role FROM sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        return Session(*row) if row is not None else None

    def new_session(
        self, conversation_key: str, system_prompt: str, *, role: str = "owner"
    ) -> Session:
        created_at = time.time()
        with self._db:
            self._db.execute(
                "UPDATE sessions SET is_current = 0 WHERE conversation_key = ? AND is_current = 1",
                (conversation_key,),
            )
            cursor = self._db.execute(
                """INSERT INTO sessions (conversation_key, system_prompt, created_at, role)
                VALUES (?, ?, ?, ?)""",
                (conversation_key, system_prompt, created_at, role),
            )
            return Session(cursor.lastrowid, conversation_key, system_prompt, created_at, role)

    def resume_session(self, session_id: int) -> Session:
        with self._db:
            session = self.get_session(session_id)
            if session is None:
                raise KeyError(session_id)
            self._db.execute(
                "UPDATE sessions SET is_current = 0 WHERE conversation_key = ? AND is_current = 1",
                (session.conversation_key,),
            )
            self._db.execute("UPDATE sessions SET is_current = 1 WHERE id = ?", (session.id,))
        return session

    def append(self, session_id: int, message: dict) -> None:
        self.append_messages(session_id, [message])

    def append_messages(self, session_id: int, messages: list[dict]) -> None:
        with self._db:
            for message in map(_redact_message, messages):
                cursor = self._db.execute(
                    """
                    INSERT INTO messages (session_id, message_json, role, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (session_id, json.dumps(message, ensure_ascii=False),
                     message.get("role"), time.time()),
                )
                self._index_message(cursor.lastrowid, message)

    def _index_message(self, message_id: int, message: dict) -> None:
        if text := _indexed_text(message):
            self._db.execute(
                "INSERT INTO messages_fts (rowid, text) VALUES (?, ?)", (message_id, text),
            )

    def get_session_data(self, session_id: int, key: str) -> Any | None:
        row = self._db.execute(
            "SELECT value_json FROM session_data WHERE session_id = ? AND key = ?",
            (session_id, key),
        ).fetchone()
        return json.loads(row[0]) if row is not None else None

    def set_session_data(self, session_id: int, key: str, value: Any) -> None:
        with self._db:
            self._db.execute(
                """
                INSERT INTO session_data (session_id, key, value_json) VALUES (?, ?, ?)
                ON CONFLICT (session_id, key) DO UPDATE SET value_json = excluded.value_json
                """,
                (session_id, key, json.dumps(value, ensure_ascii=False, allow_nan=False)),
            )

    def messages(self, session_id: int) -> list[dict]:
        rows = self._db.execute(
            "SELECT message_json FROM messages WHERE session_id = ? ORDER BY id",
            (session_id,),
        )
        return [json.loads(message_json) for (message_json,) in rows]

    def stored_messages(self, session_id: int, *, after_id: int = 0) -> list[StoredMessage]:
        rows = self._db.execute(
            """
            SELECT id, message_json, created_at FROM messages
            WHERE session_id = ? AND id > ? ORDER BY id
            """,
            (session_id, after_id),
        )
        return [StoredMessage(mid, json.loads(message), stamp) for mid, message, stamp in rows]

    def latest_checkpoint(self, session_id: int) -> Checkpoint | None:
        row = self._db.execute(
            """
            SELECT id, session_id, version, upto_message_id, summary, created_at
            FROM checkpoints WHERE session_id = ? ORDER BY version DESC LIMIT 1
            """,
            (session_id,),
        ).fetchone()
        return Checkpoint(*row) if row is not None else None

    def add_checkpoint(self, session_id: int, upto_message_id: int, summary: str) -> Checkpoint:
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(
                "SELECT id FROM messages WHERE session_id = ? AND id = ?",
                (session_id, upto_message_id),
            ).fetchone()
            if row is None:
                raise ValueError("检查点必须指向本会话的消息。")
            previous = self.latest_checkpoint(session_id)
            if previous is not None and upto_message_id <= previous.upto_message_id:
                raise ValueError("检查点必须晚于上一个检查点。")
            version = 1 if previous is None else previous.version + 1
            created_at = time.time()
            cursor = self._db.execute(
                """
                INSERT INTO checkpoints (session_id, version, upto_message_id, summary, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (session_id, version, upto_message_id, summary, created_at),
            )
            return Checkpoint(cursor.lastrowid, session_id, version, upto_message_id,
                              summary, created_at)

    def search_messages(
        self, query: str, scope: SearchScope, *, limit: int = 20, one_per_session: bool = False,
    ) -> list[SearchHit]:
        terms = query.split()
        if not terms or limit <= 0:
            return []
        conditions, params = _scope_conditions(scope)
        use_substring = any(len(term) < 3 or "\x00" in term for term in terms)
        if use_substring:
            # 将模式作为参数传入，避免查询词数量撑满 SQL 表达式。
            match = """
                NOT EXISTS (
                    SELECT 1 FROM json_each(?) AS term
                    WHERE CASE
                        WHEN (term.value ->> 1) IS NULL OR instr(f.text, char(0)) > 0
                        THEN instr(lower(f.text), lower(term.value ->> 0)) = 0
                        ELSE f.text NOT LIKE (term.value ->> 1) ESCAPE char(92)
                    END
                )
            """
            params.append(json.dumps([(term, _like_pattern(term)) for term in terms]))
        else:
            match = "f.text MATCH ?"
            params.append(" AND ".join('"' + term.replace('"', '""') + '"' for term in terms))
        ranking = (
            ", row_number() OVER (PARTITION BY m.session_id ORDER BY m.created_at DESC, m.id DESC)"
            " AS rank" if one_per_session else ""
        )
        matches = f"""
            SELECT m.session_id, m.id AS message_id, m.role,
                   m.created_at AS message_time, f.text{ranking}
            FROM messages_fts AS f
            JOIN messages AS m ON m.id = f.rowid
            JOIN sessions AS s ON s.id = m.session_id
            WHERE ({conditions}) AND ({match})
        """
        if one_per_session:
            matches = (
                f"SELECT session_id, message_id, role, message_time, text "
                f"FROM ({matches}) WHERE rank = 1"
            )
        rows = self._db.execute(
            f"{matches} ORDER BY message_time DESC, message_id DESC LIMIT ?", (*params, limit),
        )
        flags = re.IGNORECASE | re.ASCII if use_substring else re.IGNORECASE
        pattern = re.compile("|".join(re.escape(term) for term in terms), flags)
        return [
            SearchHit(sid, mid, role, stamp, _snippet(text, pattern))
            for sid, mid, role, stamp, text in rows
        ]

    def list_sessions(
        self, scope: SearchScope, *, limit: int = 10, session_ids: list[int] | None = None,
    ) -> list[SessionInfo]:
        if limit <= 0:
            return []
        conditions, params = _scope_conditions(scope)
        if session_ids is not None:
            conditions += " AND s.id IN (SELECT value FROM json_each(?))"
            params.append(json.dumps(session_ids))
        rows = self._db.execute(
            f"""
            SELECT s.id, s.conversation_key, s.role, s.created_at,
                   (SELECT count(*) FROM messages WHERE session_id = s.id),
                   (SELECT message_json FROM messages
                    WHERE session_id = s.id AND role = 'user' ORDER BY id LIMIT 1)
            FROM sessions AS s WHERE {conditions}
            ORDER BY s.created_at DESC, s.id DESC LIMIT ?
            """,
            (*params, limit),
        )
        return [
            SessionInfo(sid, key, role, stamp, count,
                        _message_text(json.loads(first))[:120] if first is not None else "")
            for sid, key, role, stamp, count, first in rows
        ]

    def mark_event(self, channel: str, event_id: str) -> bool:
        with self._db:
            cursor = self._db.execute(
                "INSERT OR IGNORE INTO seen_events (channel, event_id) VALUES (?, ?)",
                (channel, event_id),
            )
            return cursor.rowcount == 1

    def close(self) -> None:
        self._db.close()


def _redact_message(value: Any) -> Any:
    """落盘前遮蔽命令和输出里内联的凭据。内存中的本轮对话不受影响。"""
    if isinstance(value, str):
        return redact_credentials(value)
    if isinstance(value, dict):
        return {key: _redact_message(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_message(item) for item in value]
    return value
