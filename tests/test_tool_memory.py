import asyncio
import json
from dataclasses import replace

import pytest

from pion_agent.agent import TurnContext
from pion_agent.config import Config
from pion_agent.identity import Role
from pion_agent.memory import MemoryStore
from pion_agent.tools.memory import TOOLS
from pion_agent.tools.registry import ToolContext, ToolRegistry

ALLOWED = frozenset({"memory"})
NOTE = (
    "Saved. The system prompt of this session is unchanged; "
    "the change is visible from the next session."
)


@pytest.fixture
def registry():
    registry = ToolRegistry()
    for tool in TOOLS:
        registry.register(tool)
    return registry


@pytest.fixture
def context(home):
    turn = TurnContext("fake:dm:c1", "fake", "c1", Role.OWNER, "主人")
    config = Config({}, None, None, memory_char_limit=50, user_char_limit=20)
    return ToolContext(turn, 1, home, config, {}, asyncio.Event(), {})


async def call(registry, context, **args):
    return json.loads(await registry.dispatch("memory", json.dumps(args), context, ALLOWED))


async def test_tool_owner_only(registry, context):
    assert [schema["function"]["name"] for schema in registry.schemas(context, ALLOWED)] == [
        "memory",
    ]
    restricted = replace(context, turn=replace(context.turn, role=Role.RESTRICTED))
    assert registry.schemas(restricted, ALLOWED) == []
    assert await call(registry, restricted, action="add", target="memory", content="blocked") == {
        "error": "Tool not available in this conversation: memory",
    }
    assert not context.home.memory_file.exists()


@pytest.mark.parametrize("service", [False, True])
async def test_tool_add_returns_entries_usage_and_note(registry, context, service):
    limit = 20
    if service:
        limit = 30
        store = MemoryStore(context.home, memory_char_limit=60, user_char_limit=limit)
        store.add("user", "旧偏好")
        context.services["memory"] = store

    result = await call(registry, context, action="add", target="user", content="偏好中文")
    assert result == {
        "ok": True,
        "target": "user",
        "entries": ["旧偏好", "偏好中文"] if service else ["偏好中文"],
        "usage": "10/30" if service else "4/20",
        "note": NOTE,
    }
    assert context.home.user_file.read_text(encoding="utf-8") == (
        "旧偏好\n§\n偏好中文" if service else "偏好中文"
    )
    assert not context.home.memory_file.exists()
    if service:
        assert store.usage("user") == (10, 30)


@pytest.mark.parametrize(("args", "missing"), [
    ({"action": "replace", "content": "new"}, "old_text"),
    ({"action": "add"}, "content"),
])
async def test_tool_missing_fields(registry, context, args, missing):
    result = await call(registry, context, target="memory", **args)
    assert set(result) == {"error"}
    assert missing in result["error"]
    assert not context.home.memory_file.exists()


async def test_tool_replace_and_remove(registry, context):
    await call(registry, context, action="add", target="memory", content="Original note")
    result = await call(
        registry, context, action="replace", target="memory", old_text="Original", content="New note"
    )
    assert result["entries"] == ["New note"]
    assert result["usage"] == "8/50"
    result = await call(registry, context, action="remove", target="memory", old_text="New")
    assert result["entries"] == []
    assert result["usage"] == "0/50"
    assert context.home.memory_file.read_text(encoding="utf-8") == ""


@pytest.mark.parametrize(("args", "field"), [
    ({"action": "get", "target": "memory"}, "action"),
    ({"action": "add", "target": ["memory"], "content": "note"}, "target"),
    ({"action": "add", "target": "user", "content": 42}, "content"),
    ({"action": "remove", "target": "memory", "old_text": " "}, "old_text"),
    ({"action": "add", "target": "memory", "content": "a§b"}, "delimiter"),
])
async def test_tool_invalid_arguments_report_error(registry, context, args, field):
    result = await call(registry, context, **args)
    assert set(result) == {"error"}
    assert field in result["error"]
    assert not list(context.home.memories_dir.iterdir())
