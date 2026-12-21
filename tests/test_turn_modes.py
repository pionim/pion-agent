import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
import test_agent
from fakes.model_server import reply, tool_calls
from test_agent import CTX, RecordingSink

from pion_agent.agent import Agent
from pion_agent.identity import Role
from pion_agent.memory import MemoryStore
from pion_agent.tools import (
    clarify,
    files,
    memory,
    messaging,
    session_search,
    skills,
    terminal,
    todo,
    vision,
    web,
)
from pion_agent.tools.registry import Tool, ToolRegistry, toolsets_for_turn

session = test_agent.session

OWNER_TOOLSETS = {
    "terminal", "file", "web", "todo", "clarify", "vision", "messaging", "memory",
    "skills", "session_search", "cron", "delegation", "code_execution",
}
CRON_GUIDANCE = (
    "This is an unattended scheduled run. Nobody is present to answer questions. "
    "Do the task and give the final result as your reply; it will be delivered for you. "
    "If there is nothing worth reporting, reply with exactly [SILENT]."
)
DELEGATE_GUIDANCE = (
    "You are a sub-agent working on one delegated task. You cannot ask questions or message "
    "anyone. When done, reply with a concise summary of what you did, what you found, and any "
    "files you created or changed."
)


async def sample_tool(args, ctx):
    return {"called": True}


@pytest.fixture
def setup(home, session):
    _, server, store, config, model = session
    registry = ToolRegistry()
    for module in (terminal, files, web, todo, clarify, vision, messaging, memory,
                   skills, session_search):
        for tool in module.TOOLS:
            registry.register(tool)
    for name, toolset in (
        ("cronjob", "cron"), ("delegate_task", "delegation"), ("execute_code", "code_execution"),
    ):
        registry.register(Tool(
            name, toolset, "Test tool", {"type": "object", "properties": {}}, sample_tool,
        ))

    def agent(**options):
        # 让真实 clarify 工具在普通对话中可见，无需启动渠道。
        prompter = SimpleNamespace(can_prompt=lambda channel: channel == CTX.channel)
        return Agent(home, replace(config, **options), store, model, registry=registry,
                     services={"prompter": prompter, "store": store})

    return server, registry, config, agent


async def run(agent, ctx=CTX, **options):
    sink = RecordingSink()
    async with asyncio.timeout(3):
        result = await agent.run_turn(ctx, "执行任务", sink, asyncio.Event(), **options)
    return result, sink


def tool_names(request):
    return {item["function"]["name"] for item in request["tools"]}


async def test_chat_mode_unchanged(setup):
    server, registry, config, agent = setup
    server.script(reply("完成"))
    assert (await run(agent()))[0].status == "ok"
    assert toolsets_for_turn(CTX, config, registry) == OWNER_TOOLSETS
    assert {"cronjob", "delegate_task", "execute_code", "clarify"} <= tool_names(server.requests[0])
    assert CTX.mode == "chat"
    assert CTX.toolsets is None


async def test_cron_mode_excludes_cron_and_clarify(setup):
    server, _, _, agent = setup
    server.script(
        reply("普通对话"),
        tool_calls(("cronjob", "{}"), ("clarify", '{"questions": [{"question": "继续？"}]}')),
        reply("完成"),
    )
    assert (await run(agent()))[0].status == "ok"
    ctx = replace(CTX, conversation_key="cron:test", mode="cron")
    assert (await run(agent(), ctx))[0].status == "ok"
    chat, cron, continuation = server.requests
    assert {"cronjob", "clarify"} <= tool_names(chat)
    assert tool_names(cron) == tool_names(continuation) == tool_names(chat) - {"cronjob", "clarify"}
    for index, name in enumerate(("cronjob", "clarify")):
        result = continuation["messages"][-2 + index]
        assert result["role"] == "tool"
        assert result["tool_call_id"] == f"call_{index}"
        assert json.loads(result["content"]) == {
            "error": f"Tool not available in this conversation: {name}",
        }


async def test_delegate_mode_excludes_five_toolsets(setup):
    server, registry, config, agent = setup
    server.script(reply("普通对话"), reply("完成"))
    assert (await run(agent()))[0].status == "ok"
    ctx = replace(CTX, conversation_key="delegate:test", mode="delegate")
    assert (await run(agent(), ctx))[0].status == "ok"
    assert toolsets_for_turn(ctx, config, registry) == OWNER_TOOLSETS - {
        "delegation", "cron", "memory", "messaging", "clarify",
    }
    chat, delegate = server.requests
    assert tool_names(delegate) == tool_names(chat) - {
        "delegate_task", "cronjob", "memory", "send_message", "clarify",
    }
    assert {"terminal", "read_file", "web_extract"} <= tool_names(delegate)


def test_toolsets_override_only_narrows(setup):
    _, registry, config, _ = setup

    def allowed(*toolsets, **options):
        return toolsets_for_turn(replace(CTX, toolsets=frozenset(toolsets), **options),
                                 config, registry)

    assert allowed("web", "terminal") == {"web", "terminal"}
    assert allowed("terminal", role=Role.RESTRICTED) == set()
    assert allowed("delegation", "web", mode="delegate") == {"web"}
    assert allowed() == set()


async def test_group_turn_with_mode(setup):
    server, _, _, agent = setup
    group = replace(CTX, conversation_key="pion:group:test", chat_kind="group",
                    role=Role.RESTRICTED)
    group_agent = agent(group_toolsets={f"{group.channel}:{group.chat_id}": ("cron", "web")})
    server.script(reply("普通群聊"), reply("定时任务"))
    assert (await run(group_agent, group))[0].status == "ok"
    ctx = replace(group, conversation_key="cron:group:test", mode="cron")
    assert (await run(group_agent, ctx))[0].status == "ok"
    assert [tool_names(request) for request in server.requests] == [
        {"cronjob", "web_extract"}, {"web_extract"},
    ]


async def test_prompt_mentions_mode(home, setup, monkeypatch):
    server, _, _, agent = setup
    MemoryStore(home, memory_char_limit=2200, user_char_limit=1375).add("memory", "一条主人笔记")
    snapshot = MemoryStore.snapshot
    reads = []

    def record_snapshot(store):
        reads.append(store)
        return snapshot(store)

    monkeypatch.setattr(MemoryStore, "snapshot", record_snapshot)
    server.script(reply("对话"), reply("定时任务"), reply("子代理"))
    for mode in ("chat", "cron", "delegate"):
        ctx = replace(CTX, conversation_key=f"{mode}:prompt", mode=mode)
        assert (await run(agent(), ctx))[0].status == "ok"

    chat, cron, delegate = (request["messages"][0]["content"] for request in server.requests)
    assert CRON_GUIDANCE in cron.split("\n\n")
    assert DELEGATE_GUIDANCE in delegate.split("\n\n")
    assert CRON_GUIDANCE not in chat and DELEGATE_GUIDANCE not in chat
    assert "一条主人笔记" in chat and "一条主人笔记" in cron
    assert "<memory>" not in delegate and "一条主人笔记" not in delegate
    assert "Use send_message" not in delegate
    assert len(reads) == 2


@pytest.mark.parametrize(("requested", "configured", "expected"), [(3, 5, 3), (6, 2, 2)])
async def test_max_iterations_argument(setup, session, requested, configured, expected):
    server, _, _, agent = setup
    _, _, store, _, _ = session
    server.script(*(
        tool_calls(("execute_code", "{}", f"call_{index}")) for index in range(6)
    ))
    result, sink = await run(agent(max_iterations=configured), max_iterations=requested)
    assert result.status == "error"
    assert sink.notes == [f"已达到单轮迭代上限（{expected} 次），先停在这里。"]
    assert len(server.requests) == expected
    messages = store.messages(store.current_session(CTX.conversation_key).id)
    tool_results = [message for message in messages if message["role"] == "tool"]
    assert [item["tool_call_id"] for item in tool_results] == [
        f"call_{index}" for index in range(expected)
    ]
    assert [json.loads(item["content"]) for item in tool_results] == [
        {"called": True},
    ] * expected
