import asyncio
import json
from dataclasses import replace

import pytest
import test_gateway
from fakes.model_server import reply, tool_calls
from test_gateway import approve, idle

from pion_agent.agent import TurnContext
from pion_agent.config import Config
from pion_agent.identity import Role
from pion_agent.prompts_io import Prompter
from pion_agent.tools.clarify import TOOLS
from pion_agent.tools.registry import ToolContext, ToolRegistry

running = test_gateway.running


@pytest.fixture
def setup(running, home):
    gateway, channel, identity, server, *_ = running
    approve(identity, owner=True)
    approve(identity, user="u2", owner=False)
    approve(identity, user="u3", owner=False)
    turn = TurnContext("fake:dm:c1", "fake", "c1", Role.OWNER, "u1", sender_id="u1")
    context = ToolContext(turn, 1, home, Config({}, None, None, approvals_timeout=5), {},
                          asyncio.Event(), {"prompter": Prompter(gateway)})
    return context, channel, server, gateway


async def call(context, questions):
    registry = ToolRegistry()
    for tool in TOOLS:
        registry.register(tool)
    return json.loads(await registry.dispatch(
        "clarify", json.dumps({"questions": questions}), context, frozenset({"clarify"}),
    ))


async def prompt(channel, count=1, *, task=None):
    async with asyncio.timeout(1):
        while len(channel.buttons) < count:
            if task is not None and task.done():
                pytest.fail(f"问题尚未投递，工具已返回 {task.result()}")
            await asyncio.sleep(0)
    chat, text, rows, message_id = channel.buttons[count - 1]
    assert chat == "c1"
    return text, rows, message_id


def answered(question, answer):
    return {"question": question, "status": "answered", "answer": answer}


async def test_choice_button_answer(setup):
    context, channel, *_ = setup
    task = asyncio.create_task(call(context, [{"question": "选哪个？", "choices": ["甲", "乙"]}]))
    text, rows, message_id = await prompt(channel)
    assert text == "选哪个？\n也可以直接回复文字。"
    assert [[button.label for button in row] for row in rows] == [["甲"], ["乙"]]
    assert rows[1][0].data != "乙"
    await channel.click(message_id, rows[1][0].data)
    assert await task == {"responses": [answered("选哪个？", "乙")], "outcome": "submitted"}


async def test_free_text_answer_with_choices(setup):
    context, channel, *_ = setup
    task = asyncio.create_task(call(context, [{"question": "选哪个？", "choices": ["甲"]}]))
    await prompt(channel)
    await channel.inject("都可以")
    assert await task == {"responses": [answered("选哪个？", "都可以")], "outcome": "submitted"}


async def test_question_without_choices_takes_text(setup):
    context, channel, *_ = setup
    task = asyncio.create_task(call(context, [{"question": "叫什么？"}]))
    text, rows, _ = await prompt(channel)
    assert text == "叫什么？"
    assert not rows
    await channel.inject("小明")
    assert await task == {"responses": [answered("叫什么？", "小明")], "outcome": "submitted"}


async def test_multiple_questions_in_order(setup):
    context, channel, *_ = setup
    task = asyncio.create_task(call(context, [{"question": "第一题"}, {"question": "第二题"}]))
    assert (await prompt(channel))[0] == "第一题"
    assert len(channel.buttons) == 1
    await channel.inject("答案一")
    assert (await prompt(channel, 2))[0] == "第二题"
    await channel.inject("答案二")
    assert await task == {
        "responses": [answered("第一题", "答案一"), answered("第二题", "答案二")],
        "outcome": "submitted",
    }


async def test_timeout_stops_remaining_questions(setup):
    context, channel, *_ = setup
    context = replace(context, config=replace(context.config, approvals_timeout=0))
    result = await call(context, [{"question": "第一题"}, {"question": "第二题"}])
    assert result["outcome"] == "timed_out"
    assert result["responses"][0] == {"question": "第一题", "status": "unanswered", "answer": None}
    assert [entry[1] for entry in channel.buttons] == ["第一题"]


async def test_stop_cancels(setup):
    context, channel, *_ = setup
    task = asyncio.create_task(call(context, [{"question": "第一题"}, {"question": "第二题"}]))
    await prompt(channel)
    await channel.inject("/stop")
    result = await task
    assert result["outcome"] == "cancelled"
    assert result["responses"][0]["status"] == "unanswered"
    assert [entry[1] for entry in channel.buttons] == ["第一题"]


@pytest.mark.parametrize("questions", [
    [{"question": "题目"}] * 6,
    [{"question": "题目", "choices": ["甲", "乙", "丙", "丁", "戊"]}],
])
async def test_too_many_questions_or_choices_is_error(setup, questions):
    context, channel, *_ = setup
    assert "error" in await call(context, questions)
    assert channel.buttons == []


async def test_answer_from_someone_else_in_restricted_chat_is_ignored(setup):
    context, channel, server, gateway = setup
    turn = replace(context.turn, role=Role.RESTRICTED, sender_name="访客", sender_id="u3")
    context = replace(context, turn=turn)
    server.script(reply("普通消息"))
    task = asyncio.create_task(call(context, [{"question": "选哪个？", "choices": ["甲"]}]))
    try:
        _, rows, message_id = await prompt(channel, task=task)
        await channel.click(message_id, rows[0][0].data, user_id="u2")
        assert channel.answers[-1][1] == "这不是问你的"
        await channel.inject("替别人答", user_id="u2")
        await idle(gateway)
        assert not task.done()
        await channel.inject("本人回答", user_id="u3")
        assert await task == {
            "responses": [answered("选哪个？", "本人回答")], "outcome": "submitted",
        }
    finally:
        if not task.done():
            context.cancel.set()
            await task


async def test_restricted_turn_uses_sender_id_and_ignores_unauthorized_stop(setup, running):
    context, channel, server, gateway = setup
    agent = running[4]
    registry = ToolRegistry()
    registry.register(TOOLS[0])
    agent._registry = registry
    agent._config = replace(context.config, restricted_toolsets=("clarify",))
    agent._services = context.services
    server.script(
        tool_calls(("clarify", '{"questions":[{"question":"请确认"}]}')),
        reply("已处理"),
    )

    await channel.inject("开始", user_id="u3")
    await prompt(channel)
    await channel.inject("/stop", user_id="u2")
    await channel.inject("本人确认", user_id="u3")
    await idle(gateway)

    tool_message = server.requests[1]["messages"][-1]
    assert tool_message["role"] == "tool"
    result = json.loads(tool_message["content"])
    assert result == {
        "responses": [answered("请确认", "本人确认")], "outcome": "submitted",
    }
    assert channel.streams[0].text == "已处理"
