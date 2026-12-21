import asyncio

import pytest
import test_gateway
from fakes.model_server import reply
from test_gateway import approve, idle

from pion_agent.channels.base import Button, Interaction, Sender
from pion_agent.prompts_io import Answer, Prompter

running = test_gateway.running

ROWS = ((Button("甲", "a"), Button("乙", "b")),)


@pytest.fixture
def setup_prompt(running):
    gateway, channel, identity, *_ = running
    approve(identity, owner=True)
    return Prompter(gateway), channel


async def start_prompt(setup_prompt, **kwargs):
    prompter, channel = setup_prompt
    task = asyncio.create_task(prompter.ask(
        ("fake", "c1"), "请选择", ROWS, timeout=2, **kwargs,
    ))
    async with asyncio.timeout(1):
        while not channel.buttons and not channel.sent:
            await asyncio.sleep(0)
    return task


async def click(channel, index=0, **kwargs):
    _, _, rows, message_id = channel.buttons[-1]
    await channel.click(message_id, rows[0][index].data, **kwargs)


async def test_button_click_by_owner_resolves(setup_prompt):
    _, channel = setup_prompt
    task = await start_prompt(setup_prompt)
    await click(channel, 1)
    assert await task == Answer("button", "b")
    assert channel.closed == [(channel.buttons[0][3], "已选择：乙")]
    assert [text for _, text in channel.answers] == [None]


async def test_click_by_non_owner_is_refused_and_question_stays_open(setup_prompt):
    _, channel = setup_prompt
    task = await start_prompt(setup_prompt)
    await click(channel, user_id="allowed")
    assert channel.answers[-1][1] == "只有主人可以操作"
    assert not task.done()
    await click(channel, 1)
    assert await task == Answer("button", "b")


async def test_second_click_gets_expired_notice(setup_prompt):
    _, channel = setup_prompt
    task = await start_prompt(setup_prompt)
    await click(channel)
    await click(channel, 1)
    assert await task == Answer("button", "a")
    assert channel.answers[-1][1] == "这条请求已失效"


async def test_click_after_timeout_gets_expired_notice(setup_prompt):
    prompter, channel = setup_prompt
    assert await prompter.ask(("fake", "c1"), "请选择", ROWS, timeout=0) == Answer("timeout")
    assert channel.closed == [(channel.buttons[0][3], "已超时")]
    await click(channel)
    assert channel.answers[-1][1] == "这条请求已失效"


async def test_click_on_unknown_prompt_after_restart(setup_prompt):
    _, channel = setup_prompt
    await channel.handler.on_interaction(Interaction(
        "fake", "old-click", "c1", "old-message", Sender("u1", "主人"), "p:12345678:a",
    ))
    assert channel.answers == [("old-click", "这条请求已失效")]


async def test_text_answer_is_consumed_not_queued(setup_prompt, running):
    gateway, channel, _, server, *_ = running
    task = await start_prompt(setup_prompt, accept_text=True)
    await channel.inject("自由回答")
    assert await task == Answer("text", "自由回答")
    await idle(gateway)
    assert server.requests == []


async def test_text_is_queued_normally_when_not_accepting_text(setup_prompt, running):
    gateway, channel, _, server, *_ = running
    server.script(reply("正常回复"))
    task = await start_prompt(setup_prompt)
    await channel.inject("普通对话")
    await idle(gateway)
    assert server.requests[0]["messages"][-1]["content"] == "普通对话"
    await click(channel)
    assert await task == Answer("button", "a")


async def test_stop_cancels_pending_prompt(setup_prompt):
    _, channel = setup_prompt
    task = await start_prompt(setup_prompt)
    await channel.inject("/stop")
    assert await task == Answer("cancelled")
    assert channel.closed == [(channel.buttons[0][3], "已取消")]


async def test_undeliverable_when_channel_missing(setup_prompt):
    prompter, channel = setup_prompt
    assert await prompter.ask(("missing", "c1"), "请选择", ROWS, timeout=1) == Answer(
        "undeliverable",
    )
    assert channel.buttons == []


async def test_numbered_fallback_without_buttons(setup_prompt, monkeypatch):
    _, channel = setup_prompt
    monkeypatch.setattr(channel, "supports_buttons", False)
    task = await start_prompt(setup_prompt)
    assert channel.sent == [("c1", "请选择\n1. 甲\n2. 乙\n回复编号选择")]
    await channel.inject("2")
    assert await task == Answer("button", "b")


async def test_cancel_event_closes_prompt_with_custom_text(setup_prompt):
    _, channel = setup_prompt
    cancel = asyncio.Event()
    task = await start_prompt(
        setup_prompt, cancel=cancel, closed_text=lambda answer: f"结果 {answer.kind}",
    )
    cancel.set()
    await click(channel)
    assert await task == Answer("cancelled")
    assert channel.answers[-1][1] == "这条请求已失效"
    assert channel.closed == [(channel.buttons[0][3], "结果 cancelled")]


async def test_click_from_another_chat_does_not_resolve(setup_prompt):
    _, channel = setup_prompt
    task = await start_prompt(setup_prompt)
    _, _, rows, message_id = channel.buttons[-1]
    await channel.handler.on_interaction(Interaction(
        "fake", "wrong-chat", "c2", message_id, Sender("u1", "主人"), rows[0][0].data,
    ))
    assert channel.answers == [("wrong-chat", "这条请求已失效")]
    await click(channel, 1)
    assert await task == Answer("button", "b")


async def test_only_user_can_click(setup_prompt, running):
    approve(running[2], "u2")
    task = await start_prompt(setup_prompt, owner_only=False, only_user="u2")
    await click(setup_prompt[1], 1, user_id="u2")
    assert await task == Answer("button", "b")


async def test_only_user_rejects_other_click_and_stays_open(setup_prompt, running):
    approve(running[2], "u2")
    _, channel = setup_prompt
    task = await start_prompt(setup_prompt, owner_only=False, only_user="u2")
    await click(channel)
    assert channel.answers[-1][1] == "这不是问你的"
    await click(channel, 1, user_id="u2")
    assert await task == Answer("button", "b")


async def test_only_user_routes_other_text_normally(setup_prompt, running):
    gateway, channel, identity, server, *_ = running
    approve(identity, "u2")
    server.script(reply("正常回复"))
    task = await start_prompt(setup_prompt, accept_text=True, owner_only=False, only_user="u2")
    await channel.inject("普通对话")
    await idle(gateway)
    assert server.requests[0]["messages"][-1]["content"] == "普通对话"
    await channel.inject("本人回答", user_id="u2")
    assert await task == Answer("text", "本人回答")


@pytest.mark.parametrize("cancel_user", ["u1", "u2"])
async def test_only_user_stop_allows_owner_or_recipient(setup_prompt, running, cancel_user):
    gateway, channel, identity, *_ = running
    approve(identity, "u2")
    approve(identity, "u3")
    task = await start_prompt(setup_prompt, owner_only=False, only_user="u2")
    await channel.inject("/stop", user_id="u3")
    assert not channel.closed
    assert not task.done()
    await channel.inject("/stop", user_id=cancel_user)
    assert await task == Answer("cancelled")
    await idle(gateway)


async def test_only_user_and_owner_only_require_both_for_answers(setup_prompt, running):
    approve(running[2], "u2")
    _, channel = setup_prompt
    task = await start_prompt(setup_prompt, only_user="u2")
    await click(channel)
    assert channel.answers[-1][1] == "这不是问你的"
    await click(channel, user_id="u2")
    assert channel.answers[-1][1] == "只有主人可以操作"
    running[2].owner_add("fake", "u2")
    await click(channel, 1, user_id="u2")
    assert await task == Answer("button", "b")
