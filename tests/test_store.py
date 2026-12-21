import sqlite3
import stat
from contextlib import closing
from pathlib import Path

import pytest

from pion_agent.store import Store

CONVERSATION = "pion:dm:123"


@pytest.fixture
def store(tmp_path: Path):
    with closing(Store(tmp_path / "state.db")) as store:
        yield store


def test_new_session_becomes_current_and_keeps_prompt(store: Store) -> None:
    assert store.current_session(CONVERSATION) is None

    session = store.new_session(CONVERSATION, "你是Pion IM助手。")

    assert store.current_session(CONVERSATION) == session
    assert session.conversation_key == CONVERSATION
    assert session.system_prompt == "你是Pion IM助手。"


def test_new_session_ends_previous_one(store: Store) -> None:
    previous = store.new_session(CONVERSATION, "旧提示")
    message = {"role": "user", "content": "旧消息"}
    store.append(previous.id, message)
    other = store.new_session("pion:group:123", "群聊提示")

    current = store.new_session(CONVERSATION, "新提示")

    assert current.id != previous.id
    assert store.current_session(CONVERSATION) == current
    assert store.current_session(other.conversation_key) == other
    assert store.messages(previous.id) == [message]
    assert store.messages(current.id) == []


def test_messages_round_trip_in_order(store: Store) -> None:
    session = store.new_session(CONVERSATION, "提示")
    first = {"role": "user", "content": "你好"}
    second = {"role": "assistant", "content": "好", "reasoning_content": "…"}
    third = {"role": "user", "content": "再见"}

    for message in (first, second, third):
        store.append(session.id, message)

    assert store.messages(session.id) == [first, second, third]


def test_survives_reopen(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    message = {"role": "user", "content": "重启前的消息"}
    with closing(Store(path)) as store:
        session = store.new_session(CONVERSATION, "固定提示")
        store.append(session.id, message)
        assert store.mark_event("pion", "42") is True

    with closing(Store(path)) as reopened:
        assert reopened.current_session(CONVERSATION) == session
        assert reopened.messages(session.id) == [message]
        assert reopened.mark_event("pion", "42") is False


def test_mark_event_is_once_only(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    with closing(Store(path)) as store, closing(Store(path)) as other:
        assert store.mark_event("pion", "42") is True
        assert other.mark_event("pion", "42") is False
        assert other.mark_event("local", "42") is True
        assert store.mark_event("local", "42") is False
        assert store.mark_event("pion", "43") is True


def test_db_file_is_private(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    with closing(Store(path)) as store:
        store.new_session(CONVERSATION, "提示")
        for file in (path, tmp_path / "state.db-wal", tmp_path / "state.db-shm"):
            assert stat.S_IMODE(file.stat().st_mode) == 0o600


def test_database_uses_wal_and_records_schema_version(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    with closing(Store(path)), closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("PRAGMA user_version").fetchone() == (3,)


def test_session_role_is_stored(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    with closing(Store(path)) as store:
        assert store.new_session(CONVERSATION, "默认").role == "owner"
        restricted = store.new_session(CONVERSATION, "受限", role="restricted")

    with closing(Store(path)) as store:
        assert store.current_session(CONVERSATION) == restricted
        assert restricted.role == "restricted"


def test_migration_from_version_1(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE sessions (
                id INTEGER PRIMARY KEY,
                conversation_key TEXT NOT NULL,
                system_prompt TEXT NOT NULL,
                created_at REAL NOT NULL,
                is_current INTEGER NOT NULL DEFAULT 1
            );
            CREATE UNIQUE INDEX current_session_per_conversation
                ON sessions (conversation_key) WHERE is_current = 1;
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY,
                session_id INTEGER NOT NULL REFERENCES sessions (id),
                message_json TEXT NOT NULL
            );
            CREATE INDEX messages_by_session ON messages (session_id, id);
            CREATE TABLE seen_events (
                channel TEXT NOT NULL,
                event_id TEXT NOT NULL,
                PRIMARY KEY (channel, event_id)
            );
            PRAGMA user_version = 1;
        """)
        with db:
            db.execute("INSERT INTO sessions VALUES (1, ?, '旧提示', 1, 1)", (CONVERSATION,))
            db.execute("""INSERT INTO messages VALUES (1, 1, '{"role":"user","content":"旧消息"}')""")
            db.execute("INSERT INTO seen_events VALUES ('pion', '42')")

    with closing(Store(path)) as store, closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (3,)
        session = store.current_session(CONVERSATION)
        assert session.role == "owner"
        assert session.system_prompt == "旧提示"
        assert store.messages(session.id) == [{"role": "user", "content": "旧消息"}]
        assert store.mark_event("pion", "42") is False
        store.set_session_data(session.id, "todo", [])
        assert store.get_session_data(session.id, "todo") == []


def test_session_data_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    value = {"任务": ["甲", False, None, 2]}
    with closing(Store(path)) as store:
        first = store.new_session(CONVERSATION, "一")
        second = store.new_session(CONVERSATION, "二")
        assert store.get_session_data(first.id, "todo") is None
        store.set_session_data(first.id, "todo", [])
        store.set_session_data(first.id, "todo", value)
        store.set_session_data(second.id, "todo", 0)

    with closing(Store(path)) as store:
        assert store.get_session_data(first.id, "todo") == value
        assert store.get_session_data(second.id, "todo") == 0


def test_resume_session_makes_it_current(store: Store) -> None:
    oldest = store.new_session(CONVERSATION, "旧提示")
    latest = store.new_session(CONVERSATION, "新提示")
    other = store.new_session("pion:dm:other", "其他提示")
    assert store.resume_session(oldest.id) == oldest
    assert store.current_session(CONVERSATION) == oldest
    assert store.current_session(other.conversation_key) == other
    assert store._db.execute(
        "SELECT id FROM sessions WHERE conversation_key = ? AND is_current = 1",
        (CONVERSATION,),
    ).fetchall() == [(oldest.id,)]
    assert store.get_session(latest.id) == latest
    with pytest.raises(KeyError):
        store.resume_session(latest.id + 100)
    assert store.current_session(CONVERSATION) == oldest


def test_stored_messages_hide_inline_command_credentials(store: Store) -> None:
    """工具调用参数和工具输出里的凭据在落盘前遮蔽。"""
    session = store.new_session(CONVERSATION, "提示")
    arguments = '{"command": "docker exec -e PGPASSWORD=\'abc123xyz\' postgres psql"}'
    store.append_messages(session.id, [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "terminal", "arguments": arguments}},
        ]},
        {"role": "tool", "tool_call_id": "c1", "content": "POSTGRES_PASSWORD=def456uvw\nDJANGO_SECRET_KEY=ghi789rst\nok"},
    ])
    text = str(store.messages(session.id))
    assert all(value not in text for value in ("abc123xyz", "def456uvw", "ghi789rst"))
    assert "PGPASSWORD=" in text and "POSTGRES_PASSWORD=" in text and "ok" in text


def test_stored_messages_keep_ordinary_text(store: Store) -> None:
    session = store.new_session(CONVERSATION, "提示")
    message = {"role": "user", "content": "PWD=/root，mkdir -p build，token 数量=12，PGPASSWORD=\"$PASS\""}
    store.append(session.id, message)
    assert store.messages(session.id) == [message]
