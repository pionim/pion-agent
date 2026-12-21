import json
import sqlite3
from contextlib import closing

import pytest

from pion_agent import store as storage


@pytest.fixture
def store(tmp_path):
    with closing(storage.Store(tmp_path / "state.db")) as db:
        yield db


def _create_v2(path):
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE sessions (
                id INTEGER PRIMARY KEY, conversation_key TEXT NOT NULL,
                system_prompt TEXT NOT NULL, created_at REAL NOT NULL,
                is_current INTEGER NOT NULL DEFAULT 1, role TEXT NOT NULL DEFAULT 'owner'
            );
            CREATE UNIQUE INDEX current_session_per_conversation
                ON sessions (conversation_key) WHERE is_current = 1;
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL REFERENCES sessions (id),
                message_json TEXT NOT NULL
            );
            CREATE INDEX messages_by_session ON messages (session_id, id);
            CREATE TABLE seen_events (
                channel TEXT NOT NULL, event_id TEXT NOT NULL, PRIMARY KEY (channel, event_id)
            );
            CREATE TABLE session_data (
                session_id INTEGER NOT NULL REFERENCES sessions (id), key TEXT NOT NULL,
                value_json TEXT NOT NULL, PRIMARY KEY (session_id, key)
            );
            PRAGMA user_version = 2;
        """)
        messages = [
            {"role": "user", "content": "旧部署方案"},
            {"role": "assistant", "content": [{"type": "text", "text": "旧回滚方案"}]},
        ]
        with db:
            db.execute("INSERT INTO sessions VALUES (3, 'local:旧', '旧提示', 42.5, 1, 'owner')")
            db.executemany(
                "INSERT INTO messages VALUES (?, 3, ?)",
                [(index, json.dumps(message)) for index, message in enumerate(messages, 1)],
            )
            db.execute("INSERT INTO session_data VALUES (3, 'todo', '[]')")
        return messages


def _append(store, session_id, *texts):
    store.append_messages(session_id, [{"role": "user", "content": text} for text in texts])


def _search(store, query):
    return store.search_messages(query, storage.SearchScope())


def test_fresh_db_is_v3(tmp_path):
    path = tmp_path / "state.db"
    with closing(storage.Store(path)), closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (3,)
        columns = {row[1]: row[2] for row in db.execute("PRAGMA table_info(messages)")}
        assert columns["role"] == "TEXT"
        assert columns["created_at"] == "REAL"
        sql = db.execute("SELECT sql FROM sqlite_schema WHERE name = 'messages_fts'").fetchone()[0]
        assert "fts5" in sql.lower() and "trigram" in sql.lower()


def test_upgrade_from_v2_keeps_sessions_and_indexes_old_messages(tmp_path):
    path = tmp_path / "state.db"
    original = _create_v2(path)
    with closing(storage.Store(path)) as store, closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (3,)
        assert store.current_session("local:旧") == storage.Session(
            3, "local:旧", "旧提示", 42.5, "owner",
        )
        assert store.get_session_data(3, "todo") == []
        assert store.messages(3) == original
        for term, index in [("部署方案", 0), ("回滚方案", 1)]:
            assert _search(store, term) == [
                storage.SearchHit(3, index + 1, original[index]["role"], 42.5, f"旧{term}"),
            ]


def test_upgrade_failure_rolls_back(tmp_path):
    path = tmp_path / "state.db"
    original = _create_v2(path)
    with closing(sqlite3.connect(path)) as db:
        with db:
            db.execute("CREATE TABLE checkpoints (conflicting_column TEXT)")
        with pytest.raises(sqlite3.OperationalError, match="checkpoints"):
            storage.Store(path).close()
        assert db.execute("PRAGMA user_version").fetchone() == (2,)
        assert [row[1] for row in db.execute("PRAGMA table_info(messages)")] == [
            "id", "session_id", "message_json",
        ]
        assert db.execute("SELECT name FROM sqlite_schema WHERE name = 'messages_fts'").fetchall() == []
        assert [
            json.loads(row[0]) for row in db.execute("SELECT message_json FROM messages ORDER BY id")
        ] == original


def _assert_chinese_search(store, query):
    session = store.new_session("local", "")
    _append(store, session.id, "我们昨天讨论了部署方案")
    hits = _search(store, query)
    assert [(hit.session_id, hit.snippet) for hit in hits] == [
        (session.id, "我们昨天讨论了部署方案"),
    ]


def test_search_chinese_phrase(store):
    _assert_chinese_search(store, "部署方案")


def test_search_two_char_term_uses_substring(store):
    _assert_chinese_search(store, "部署")


@pytest.mark.parametrize(
    "query", ['"', 'a"b', "foo*", "AND", "(x", "NEAR(a b)", "%", "_", "\\", "z" * 3000]
)
def test_search_is_literal(store, query):
    session = store.new_session("local", "")
    _append(store, session.id, query, "foobarbaz something abc NEAR(a bb unrelated")
    assert [hit.snippet for hit in _search(store, query)] == [query]


def test_search_all_terms_required(store):
    session = store.new_session("local", "")
    _append(store, session.id, "部署方案已回滚", "有部署方案", "准备回滚")
    assert [hit.snippet for hit in _search(store, "部署方案 回滚")] == ["部署方案已回滚"]
    assert _search(store, " \t\n ") == []


def _scoped_sessions(store):
    owner = store.new_session("pion:dm:one", "")
    restricted = store.new_session("pion:dm:one", "", role="restricted")
    other = store.new_session("pion:dm:two", "", role="restricted")
    for session in (owner, restricted, other):
        _append(store, session.id, f"共同关键词 {session.id}")
    return owner, restricted, other


def test_search_scope_role(store):
    owner, _, _ = _scoped_sessions(store)
    hits = store.search_messages("关键词", storage.SearchScope(role="owner"), limit=1)
    assert [hit.session_id for hit in hits] == [owner.id]


def test_search_scope_conversation(store):
    owner, restricted, _ = _scoped_sessions(store)
    scope = storage.SearchScope(conversation_key=restricted.conversation_key)
    hits = store.search_messages("关键", scope)
    assert [hit.session_id for hit in hits] == [restricted.id, owner.id]


def test_search_scope_excludes_session(store):
    owner, restricted, _ = _scoped_sessions(store)
    scope = storage.SearchScope("owner", owner.conversation_key, restricted.id)
    assert [hit.session_id for hit in store.search_messages("关键词", scope)] == [owner.id]
    scope = storage.SearchScope("restricted", owner.conversation_key, restricted.id)
    assert store.search_messages("关键词", scope) == []


def test_tool_messages_not_indexed(store):
    session = store.new_session("local", "")
    messages = [
        {"role": "tool", "content": "工具秘密"},
        {"role": "assistant", "content": "", "reasoning_content": "推理秘密"},
        {"role": "system", "content": "系统秘密"},
        {"role": "assistant", "content": None, "tool_calls": []},
    ]
    store.append_messages(session.id, messages)
    assert _search(store, "秘密") == []
    assert _search(store, "工具秘密") == []
    assert store.messages(session.id) == messages


def test_block_content_text_indexed(store):
    session = store.new_session("local", "")
    message = {"role": "assistant", "content": [
        {"type": "text", "text": "前面的文本"},
        {"type": "image_path", "path": "/私密文件", "text": "隐藏字样"},
        {"type": "text", "text": "后面的文本"},
    ]}
    store.append(session.id, message)
    hit, = _search(store, "面的文本")
    assert hit.role == "assistant"
    assert hit.snippet == "前面的文本\n后面的文本"
    assert _search(store, "隐藏字样") == []
    assert _search(store, "私密") == []


def test_checkpoint_versions_increment(store, monkeypatch):
    session = store.new_session("local", "")
    _append(store, session.id, "一", "二")
    first, second = store.stored_messages(session.id)
    assert store.latest_checkpoint(session.id) is None
    monkeypatch.setattr(storage.time, "time", lambda: 100.0)
    one = store.add_checkpoint(session.id, first.id, "摘要一")
    two = store.add_checkpoint(session.id, second.id, "摘要二")
    assert one == storage.Checkpoint(one.id, session.id, 1, first.id, "摘要一", 100.0)
    assert two == storage.Checkpoint(two.id, session.id, 2, second.id, "摘要二", 100.0)
    assert two.id != one.id
    assert store.latest_checkpoint(session.id) == two
    assert store.stored_messages(session.id) == [first, second]


def test_checkpoint_rejects_foreign_or_backward_message_id(store):
    session = store.new_session("local", "")
    other = store.new_session("pion:dm:1", "")
    _append(store, session.id, "一", "二")
    _append(store, other.id, "别处")
    first, second = store.stored_messages(session.id)
    foreign, = store.stored_messages(other.id)
    checkpoint = store.add_checkpoint(session.id, second.id, "摘要")
    for message_id in (first.id, second.id, foreign.id, foreign.id + 1):
        with pytest.raises(ValueError):
            store.add_checkpoint(session.id, message_id, "无效")
        assert store.latest_checkpoint(session.id) == checkpoint


def test_stored_messages_after_id(store, monkeypatch):
    session = store.new_session("local", "")
    other = store.new_session("pion:dm:1", "")
    monkeypatch.setattr(storage.time, "time", lambda: 101.5)
    _append(store, session.id, "一")
    _append(store, other.id, "别处")
    monkeypatch.setattr(storage.time, "time", lambda: 102.0)
    second = {"role": "assistant", "content": "二", "tool_calls": []}
    store.append(session.id, second)
    first, last = store.stored_messages(session.id)
    assert first == storage.StoredMessage(first.id, {"role": "user", "content": "一"}, 101.5)
    assert last == storage.StoredMessage(last.id, second, 102.0)
    assert first.id < last.id
    assert store.stored_messages(session.id, after_id=first.id) == [last]
    assert store.stored_messages(session.id, after_id=last.id) == []
    assert store.messages(session.id) == [first.message, second]


def test_list_sessions_scoped_newest_first(store, monkeypatch):
    monkeypatch.setattr(storage.time, "time", lambda: 100.0)
    oldest = store.new_session("local", "旧")
    newest = store.new_session("local", "新")
    empty = store.new_session("local", "空")
    excluded = store.new_session("local", "另一个身份", role="restricted")
    store.new_session("other", "")
    store.append(oldest.id, {"role": "assistant", "content": "开场白"})
    _append(store, oldest.id, "字" * 125, "第二条")
    _append(store, newest.id, [{"type": "text", "text": "新会话"}])
    _append(store, excluded.id, "范围外的内容")

    scope = storage.SearchScope("owner", "local", empty.id)
    expected = [
        storage.SessionInfo(newest.id, "local", "owner", 100.0, 1, "新会话"),
        storage.SessionInfo(oldest.id, "local", "owner", 100.0, 3, "字" * 120),
    ]
    assert store.list_sessions(scope) == expected
    assert store.list_sessions(scope, limit=1) == expected[:1]
    assert store.list_sessions(storage.SearchScope("owner", "local"))[0] == storage.SessionInfo(
        empty.id, "local", "owner", 100.0, 0, "",
    )
    assert store.get_session(oldest.id) == oldest
    assert store.get_session(1000) is None


def test_snippet_and_search_limit(store, monkeypatch):
    session = store.new_session("local", "")
    monkeypatch.setattr(storage.time, "time", lambda: 102.0)
    _append(store, session.id, "甲" * 100 + "部署方案" + "乙" * 100)
    monkeypatch.setattr(storage.time, "time", lambda: 101.0)
    _append(store, session.id, "后来插入的部署方案")
    hit, = store.search_messages("部署方案", storage.SearchScope(), limit=1)
    assert hit.created_at == 102.0
    assert hit.snippet == "…" + "甲" * 60 + "部署方案" + "乙" * 60 + "…"


def test_append_rolls_back_messages_and_index_together(tmp_path):
    path = tmp_path / "state.db"
    with closing(storage.Store(path)) as store, closing(sqlite3.connect(path)) as db:
        session = store.new_session("local", "")
        with pytest.raises(TypeError):
            store.append_messages(session.id, [
                {"role": "user", "content": "可检索文字"},
                {"role": "user", "content": object()},
            ])
        assert store.messages(session.id) == []
        assert db.execute("SELECT rowid FROM messages_fts").fetchall() == []
        _append(store, session.id, "重试后的文字")
        assert _search(store, "重试后")[0].snippet == "重试后的文字"
