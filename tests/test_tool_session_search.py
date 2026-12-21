import asyncio
import json
from datetime import datetime

import pytest

from pion_agent.agent import TurnContext
from pion_agent.config import load_config
from pion_agent.identity import Role
from pion_agent.store import Store
from pion_agent.tools.registry import ToolContext, ToolRegistry, toolsets_for
from pion_agent.tools.session_search import TOOLS


@pytest.fixture
def history(home):
    store = Store(home.state_db)
    try:
        yield store
    finally:
        store.close()


@pytest.fixture
def registry():
    registry = ToolRegistry()
    for tool in TOOLS:
        registry.register(tool)
    return registry


@pytest.fixture
def context(home, history):
    def make(current, role=Role.OWNER):
        channel, chat_id = current.conversation_key.split(":", 1)
        return ToolContext(
            TurnContext(current.conversation_key, channel, chat_id, role, "测试"),
            current.id, home, load_config(home), {}, asyncio.Event(), {"store": history},
        )

    return make


def add_session(store, key, *texts, role=Role.OWNER):
    session = store.new_session(key, "系统提示", role=role.value)
    for text in texts:
        store.append(session.id, {"role": "user", "content": text})
    return session


async def dispatch(registry, ctx, **args):
    return json.loads(await registry.dispatch(
        "session_search", json.dumps(args), ctx, frozenset({"session_search"}),
    ))


def local_time(timestamp):
    return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M")


async def test_owner_finds_text_from_previous_session(history, registry, context):
    previous = add_session(history, "pion:dm:1", "把周报发给李雷")
    current = add_session(history, "pion:dm:1", "当前会话的周报")
    message, = history.stored_messages(previous.id)

    assert await dispatch(registry, context(current), query="周报") == {
        "query": "周报",
        "sessions": [{
            "session_id": previous.id,
            "date": local_time(previous.created_at),
            "channel": "pion",
            "matches": [{
                "role": "user", "time": local_time(message.created_at), "snippet": "把周报发给李雷",
            }],
        }],
    }


@pytest.mark.parametrize("args", [{"query": "部署方案"}, {}])
async def test_owner_does_not_see_restricted_sessions(history, registry, context, args):
    owner = add_session(history, "local:1", "主人的部署方案")
    add_session(history, "pion:2", "受限的部署方案", role=Role.RESTRICTED)
    current = add_session(history, "pion:3", "当前的部署方案")

    result = await dispatch(registry, context(current), **args)
    assert [session["session_id"] for session in result["sessions"]] == [owner.id]


@pytest.mark.parametrize("args", [{"query": "部署方案"}, {}])
async def test_restricted_sees_only_own_conversation(history, registry, context, args):
    own = add_session(history, "pion:1", "我的部署方案", role=Role.RESTRICTED)
    add_session(history, "pion:2", "他人的部署方案", role=Role.RESTRICTED)
    add_session(history, "pion:3", "主人的部署方案")
    current = add_session(history, "pion:1", "当前的部署方案", role=Role.RESTRICTED)

    result = await dispatch(registry, context(current, Role.RESTRICTED), **args)
    assert [session["session_id"] for session in result["sessions"]] == [own.id]


async def test_restricted_scope_ignores_arguments(history, registry, context):
    own = add_session(history, "pion:1", "我的部署方案", role=Role.RESTRICTED)
    owner = add_session(history, "pion:2", "主人的部署方案")
    current = add_session(history, "pion:1", role=Role.RESTRICTED)
    ctx = context(current, Role.RESTRICTED)

    result = await dispatch(
        registry, ctx, query="部署方案", conversation_key=owner.conversation_key, role="owner",
    )
    assert [session["session_id"] for session in result["sessions"]] == [own.id]
    assert [match["snippet"] for match in result["sessions"][0]["matches"]] == ["我的部署方案"]


async def test_groups_by_session_and_caps_matches(history, registry, context):
    first = add_session(history, "pion:1", "部署方案一", "部署方案二", "部署方案三")
    second = add_session(history, "pion:2", "部署方案四")
    history.append(first.id, {"role": "assistant", "content": "部署方案五"})
    current = add_session(history, "local:1")

    result = await dispatch(registry, context(current), query="部署方案", limit=2)
    assert [session["session_id"] for session in result["sessions"]] == [first.id, second.id]
    assert [[match["snippet"] for match in session["matches"]] for session in result["sessions"]] == [
        ["部署方案五", "部署方案三", "部署方案二"], ["部署方案四"],
    ]
    assert result["sessions"][0]["matches"][0]["role"] == "assistant"


@pytest.mark.parametrize("args", [{}, {"query": ""}, {"query": " \t\n　"}])
async def test_empty_query_lists_recent_sessions(history, registry, context, args):
    older = add_session(history, "local:1", "旧会话")
    recent = add_session(history, "pion:dm:1", "首次提问", "再次提问")
    history.append(recent.id, {"role": "assistant", "content": "答复"})
    current = add_session(history, "pion:dm:1", "当前会话")

    assert await dispatch(registry, context(current), **args) == {
        "sessions": [
            {
                "session_id": recent.id, "date": local_time(recent.created_at),
                "channel": "pion", "messages": 3, "first_message": "首次提问",
            },
            {
                "session_id": older.id, "date": local_time(older.created_at),
                "channel": "local", "messages": 1, "first_message": "旧会话",
            },
        ],
    }


@pytest.mark.parametrize(("limit_args", "expected"), [
    ({"limit": -5}, 1), ({"limit": 12}, 10), ({}, 5),
])
@pytest.mark.parametrize("query_args", [{}, {"query": "部署方案"}])
async def test_limit_clamped(history, registry, context, limit_args, expected, query_args):
    old_sessions = [add_session(history, "local:1", "部署方案") for _ in range(12)]
    current = add_session(history, "local:1")

    result = await dispatch(registry, context(current), **limit_args, **query_args)
    assert [session["session_id"] for session in result["sessions"]] == [
        session.id for session in old_sessions[::-1][:expected]
    ]


async def test_search_caps_raw_hits_before_grouping(history, registry, context):
    add_session(history, "local:1", "第十七条匹配")
    newer = add_session(history, "local:2", *["匹配"] * 16)
    current = add_session(history, "local:3")

    result = await dispatch(registry, context(current), query="匹配", limit=2)
    assert [session["session_id"] for session in result["sessions"]] == [newer.id]
    assert len(result["sessions"][0]["matches"]) == 3


@pytest.mark.parametrize("query", ["部署方案", '"', "AND", "测试" * 1500])
async def test_no_match_note(history, registry, context, query):
    add_session(history, "local:1", "别人的部署方案", role=Role.RESTRICTED)
    current = add_session(history, "local:1", "当前的部署方案")

    assert await dispatch(registry, context(current), query=query) == {
        "query": query, "sessions": [], "note": "No matches. Try fewer or different words.",
    }


@pytest.mark.parametrize("args", [{"query": None}, {"limit": True}, {"limit": 2.5}])
async def test_rejects_invalid_argument_types(history, registry, context, args):
    current = add_session(history, "local:1")
    result = await dispatch(registry, context(current), **args)
    assert set(result) == {"error"}
    assert next(iter(args)) in result["error"]


async def test_unavailable_without_store(history, registry, context):
    ctx = context(add_session(history, "local:1"))
    allowed = toolsets_for(Role.OWNER, ctx.config, registry)
    assert allowed == frozenset({"session_search"})
    tool = registry.get("session_search")
    assert tool.read_only
    schema, = registry.schemas(ctx, allowed)
    assert schema["function"]["name"] == tool.name

    ctx.services.clear()
    assert registry.schemas(ctx, allowed) == []
    result = await dispatch(registry, ctx)
    assert result == {"error": "Tool not available in this conversation: session_search"}


async def test_restricted_does_not_see_earlier_owner_sessions_of_same_chat(
    history, registry, context,
):
    add_session(history, "pion:1", "当主人时的部署方案")
    current = add_session(history, "pion:1", "当前的部署方案", role=Role.RESTRICTED)

    result = await dispatch(registry, context(current, Role.RESTRICTED), query="部署方案")
    assert result["sessions"] == []
