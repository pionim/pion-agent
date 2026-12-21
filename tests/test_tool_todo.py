import asyncio
import json
from dataclasses import replace

import pytest

from pion_agent.agent import TurnContext
from pion_agent.config import Config
from pion_agent.identity import Role
from pion_agent.store import Store
from pion_agent.tools.registry import ToolContext, ToolRegistry
from pion_agent.tools.todo import TOOLS


@pytest.fixture
def context(home):
    store = Store(home.state_db)
    turn = TurnContext("fake:dm:c1", "fake", "c1", Role.OWNER, "主人")
    session = store.new_session(turn.conversation_key, "")
    yield ToolContext(turn, session.id, home, Config({}, None, None), {}, asyncio.Event(), {
        "store": store,
    })
    store.close()


def item(id="a", content="任务", status="pending"):
    return {"id": id, "content": content, "status": status}


async def call(context, **args):
    registry = ToolRegistry()
    for tool in TOOLS:
        registry.register(tool)
    return json.loads(await registry.dispatch(
        "todo_list", json.dumps(args), context, frozenset({"todo"}),
    ))


async def test_read_empty(context):
    assert await call(context) == {
        "todos": [],
        "summary": {"total": 0, "pending": 0, "in_progress": 0, "completed": 0, "cancelled": 0},
    }


async def test_replace(context):
    await call(context, todos=[item()])
    assert (await call(context, todos=[item("b")]))["todos"] == [item("b")]
    assert (await call(context, todos=[], merge=False))["todos"] == []
    assert (await call(context))["todos"] == []


async def test_merge_updates_and_appends(context):
    await call(context, todos=[item(), item("b")])
    updated = item(content="已更新", status="completed")
    assert (await call(context, todos=[item("c"), updated], merge=True))["todos"] == [
        updated, item("b"), item("c"),
    ]


async def test_summary_counts(context):
    todos = [
        item("a"), item("b"), item("c", status="in_progress"), item("d", status="completed"),
        item("e", status="cancelled"),
    ]
    assert (await call(context, todos=todos))["summary"] == {
        "total": 5, "pending": 2, "in_progress": 1, "completed": 1, "cancelled": 1,
    }


@pytest.mark.parametrize("merge", [True, False])
async def test_duplicate_ids_rejected(context, merge):
    await call(context, todos=[item("original")])
    assert "error" in await call(context, todos=[item(), item(content="重复")], merge=merge)
    assert (await call(context))["todos"] == [item("original")]


async def test_invalid_status_rejected(context):
    await call(context, todos=[item()])
    assert "error" in await call(context, todos=[item("b", status="done")])
    assert (await call(context))["todos"] == [item()]


async def test_lists_are_per_session(context):
    await call(context, todos=[item()])
    session = context.services["store"].new_session(context.turn.conversation_key, "")
    assert (await call(replace(context, session_id=session.id)))["todos"] == []
    assert (await call(context))["todos"] == [item()]


async def test_survives_store_reopen(context):
    await call(context, todos=[item()])
    context.services["store"].close()
    reopened = Store(context.home.state_db)
    context.services["store"] = reopened
    try:
        assert (await call(context))["todos"] == [item()]
    finally:
        reopened.close()
