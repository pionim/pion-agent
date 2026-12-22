import asyncio
import json
from dataclasses import replace

import pytest

from pion_agent.agent import TurnContext
from pion_agent.config import load_config, load_secrets
from pion_agent.identity import Role
from pion_agent.tools.registry import (
    MAX_RESULT_CHARS,
    Tool,
    ToolContext,
    ToolRegistry,
    toolsets_for,
    toolsets_for_turn,
)

ALLOWED = frozenset({"web"})


@pytest.fixture
def setup_registry(home):
    config = load_config(home)
    ctx = ToolContext(
        TurnContext("test", "local", "1", Role.OWNER, "测试"),
        1, home, config, {"TEST_KEY": "private-test-key"}, asyncio.Event(), {},
    )
    calls = []

    async def handler(args, ctx):
        calls.append(args)
        return {"result": args}

    tool = Tool("web_search", "web", "Search the web.", {
        "type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"],
    }, handler)
    registry = ToolRegistry()
    registry.register(tool)
    return registry, ctx, tool, calls


def test_duplicate_tool_name_is_rejected(setup_registry):
    registry, _, tool, _ = setup_registry
    with pytest.raises(ValueError):
        registry.register(replace(tool, toolset="file"))
    assert registry.get(tool.name) is tool
    assert registry.names() == [tool.name]


def test_schemas_only_include_allowed_toolsets_sorted(setup_registry):
    registry, ctx, tool, _ = setup_registry
    registry.register(replace(tool, name="web_extract"))
    registry.register(replace(tool, name="read_file", toolset="file"))
    assert registry.schemas(ctx, ALLOWED) == [
        {"type": "function", "function": {
            "name": name, "description": tool.description, "parameters": tool.parameters,
        }}
        for name in ("web_extract", "web_search")
    ]
    assert registry.toolsets() == ["file", "web"]


async def test_unavailable_tool_is_hidden_and_refused(setup_registry):
    registry, ctx, tool, calls = setup_registry
    registry.register(replace(tool, name="unavailable", available=lambda context: False))
    assert [entry["function"]["name"] for entry in registry.schemas(ctx, ALLOWED)] == [tool.name]
    result = await registry.dispatch("unavailable", '{"query":"test"}', ctx, ALLOWED)
    assert json.loads(result) == {"error": "Tool not available in this conversation: unavailable"}
    assert calls == []


async def test_dispatch_returns_handler_dict_as_json(setup_registry):
    registry, ctx, tool, calls = setup_registry
    assert await registry.dispatch(tool.name, '{"query":"测试"}', ctx, ALLOWED) == (
        '{"result": {"query": "测试"}}'
    )
    assert calls == [{"query": "测试"}]


async def test_unknown_tool(setup_registry):
    registry, ctx, _, calls = setup_registry
    assert json.loads(await registry.dispatch("missing", "{}", ctx, ALLOWED)) == {
        "error": "Unknown tool: missing",
    }
    assert calls == []


async def test_tool_outside_allowed_toolsets_is_refused(setup_registry):
    registry, ctx, tool, calls = setup_registry
    response = await registry.dispatch(tool.name, '{"query":"test"}', ctx, frozenset())
    assert json.loads(response) == {"error": f"Tool not available in this conversation: {tool.name}"}
    assert calls == []


@pytest.mark.parametrize("arguments", ["{", "[]", "null", '{"query":NaN}'])
async def test_invalid_json_arguments(setup_registry, arguments):
    registry, ctx, tool, calls = setup_registry
    assert json.loads(await registry.dispatch(tool.name, arguments, ctx, ALLOWED)) == {
        "error": "Arguments must be a JSON object",
    }
    assert calls == []


async def test_missing_required_argument(setup_registry):
    registry, ctx, tool, calls = setup_registry
    assert json.loads(await registry.dispatch(tool.name, "{}", ctx, ALLOWED)) == {
        "error": "Missing required argument: query",
    }
    assert calls == []


async def test_undeclared_arguments_are_dropped(setup_registry):
    registry, ctx, tool, calls = setup_registry
    response = await registry.dispatch(tool.name, '{"query":"test","extra":1}', ctx, ALLOWED)
    assert json.loads(response) == {"result": {"query": "test"}}
    assert calls == [{"query": "test"}]


@pytest.mark.parametrize("in_env", [False, True])
async def test_handler_exception_becomes_error_result(setup_registry, caplog, monkeypatch, in_env):
    from test_run import configure_model

    registry, ctx, tool, _ = setup_registry

    configure_model(ctx.home, "http://127.0.0.1")
    name = "TASK12_TEST_API_KEY"
    monkeypatch.delenv(name, raising=False)
    if in_env:
        ctx.home.env_file.unlink()
        monkeypatch.setenv(name, "test-model-secret")
    monkeypatch.setenv("SHLVL", "0")
    ctx = replace(ctx, config=load_config(ctx.home), secrets=load_secrets(ctx.home))

    async def fail(args, context):
        raise RuntimeError(f"failed in 2026 with {context.secrets[name]}")

    registry.register(replace(tool, name="fails", handler=fail))
    response = await registry.dispatch("fails", '{"query":"test"}', ctx, ALLOWED)
    assert json.loads(response) == {"error": "RuntimeError: failed in 2026 with ***"}
    assert "RuntimeError: failed in 2026 with ***" in caplog.text
    assert "test-model-secret" not in caplog.text
    assert "test-model-secret" not in repr(ctx)


async def test_long_result_is_truncated_with_notice(setup_registry):
    registry, ctx, tool, _ = setup_registry
    output = "测" * (MAX_RESULT_CHARS + 7)

    async def long_result(args, context):
        return output

    registry.register(replace(tool, name="long", handler=long_result))
    assert MAX_RESULT_CHARS == 100_000
    assert await registry.dispatch("long", '{"query":"test"}', ctx, ALLOWED) == (
        output[:100_000] + "\n[result truncated: 100007 chars total]"
    )


async def test_cancelled_error_propagates(setup_registry):
    registry, ctx, tool, _ = setup_registry

    async def cancelled(args, context):
        raise asyncio.CancelledError

    registry.register(replace(tool, name="cancelled", handler=cancelled))
    with pytest.raises(asyncio.CancelledError):
        await registry.dispatch("cancelled", '{"query":"test"}', ctx, ALLOWED)


@pytest.fixture
def roles_registry(setup_registry):
    registry, ctx, tool, _ = setup_registry
    registry.register(replace(tool, name="terminal", toolset="terminal"))
    return registry, ctx.config


def test_owner_gets_all_by_default(roles_registry):
    registry, config = roles_registry
    assert toolsets_for(Role.OWNER, config, registry) == frozenset({"web", "terminal"})


@pytest.mark.parametrize("configured, expected", [(("web", "unknown"), {"web"}), ((), set())])
def test_owner_can_be_narrowed_by_config(roles_registry, configured, expected):
    registry, config = roles_registry
    assert toolsets_for(Role.OWNER, replace(config, owner_toolsets=configured), registry) == (
        frozenset(expected)
    )


def test_restricted_defaults_to_web_only(roles_registry):
    registry, config = roles_registry
    assert toolsets_for(Role.RESTRICTED, config, registry) == ALLOWED
    configured = replace(config, restricted_toolsets=("terminal", "unknown"))
    assert toolsets_for(Role.RESTRICTED, configured, registry) == frozenset({"terminal"})


def test_unknown_role_gets_nothing(roles_registry):
    registry, config = roles_registry
    assert toolsets_for(Role.UNKNOWN, config, registry) == frozenset()


def test_group_default_toolsets_do_not_widen_dms(roles_registry):
    registry, base = roles_registry
    config = replace(base, has_group_defaults=True, group_default_toolsets=("terminal",))
    group = TurnContext("c:group:g", "c", "g", Role.RESTRICTED, "访客", chat_kind="group")
    dm = TurnContext("c:dm:u", "c", "u", Role.RESTRICTED, "访客")
    assert toolsets_for_turn(group, config, registry) == {"terminal"}
    assert toolsets_for_turn(dm, config, registry) == {"web"}
    assert toolsets_for_turn(replace(dm, role=Role.OWNER), config, registry) == {"web", "terminal"}
