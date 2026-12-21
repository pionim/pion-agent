import asyncio

from test_gateway import approve, idle, inject_hanging_turn
from test_gateway import running as gateway_running

from pion_agent.approval import SELF_MODIFY, detect
from pion_agent.gateway import CommandTable
from pion_agent.kanban.boards import open_board

__all__ = ["gateway_running"]


async def test_owner_dm_runs_command(gateway_running, home):
    gateway, channel, identity, server, *_ = gateway_running
    approve(identity, owner=True)
    assert CommandTable().get("kanban").owner_only
    await channel.inject('/kanban create "主人任务"')
    await channel.inject("/kanban")
    assert "#1 ready 未指派 主人任务" in channel.sent[-1][1]
    board = open_board(home)
    try:
        assert board.get(1).created_by == "主人@fake"
    finally:
        board.close()
    await idle(gateway)
    assert server.requests == []


async def test_restricted_and_group_refused(gateway_running, home):
    gateway, channel, identity, server, *_ = gateway_running
    approve(identity)
    approve(identity, "owner", owner=True)
    identity.approve("fake", identity.request_group_code("fake", "group", "群"))
    await channel.inject("/kanban create 受限")
    await channel.inject("/kanban create 群", user_id="owner", chat_id="group", chat_kind="group", addressed=True)
    assert channel.sent == [("c1", "看板只对主人开放"), ("group", "看板只对主人开放")]
    assert not home.kanban_dir.exists()
    await idle(gateway)
    assert server.requests == []


async def test_runs_while_turn_in_progress(gateway_running):
    gateway, channel, identity, server, *_ = gateway_running
    approve(identity, owner=True)
    await inject_hanging_turn(channel, server)
    try:
        await asyncio.wait_for(channel.inject("/kanban create 并行任务"), 1)
        assert "并行任务" in channel.sent[-1][1]
        assert len(server.requests) == 1
    finally:
        await channel.inject("/stop")
        await idle(gateway)


async def test_create_subscribes_chat(gateway_running, home):
    _, channel, identity, *_ = gateway_running
    approve(identity, owner=True)
    home.config_file.write_text("kanban:\n  subscribe_mode: both\n")
    await channel.inject("/kanban create 订阅任务")
    board = open_board(home)
    try:
        sub, = board.subscriptions(task_id=1)
        assert (sub.profile, sub.channel, sub.chat_id, sub.mode) == ("default", "fake", "c1", "both")
    finally:
        board.close()


async def test_long_output_truncated(gateway_running, home):
    _, channel, identity, *_ = gateway_running
    approve(identity, owner=True)
    board = open_board(home)
    try:
        board.create_task("长任务", body="长" * 4000, created_by="测试")
    finally:
        board.close()
    await channel.inject("/kanban show 1")
    output = channel.sent[-1][1]
    assert output.startswith("#1 ready 未指派 长任务")
    assert 3400 < len(output) <= 3500
    assert output.endswith("输出已截断。")


async def test_subscribe_and_unsubscribe(gateway_running, home):
    _, channel, identity, *_ = gateway_running
    approve(identity, owner=True)
    board = open_board(home)
    try:
        board.create_task("另一个任务", created_by="测试")
        await channel.inject("/kanban subscribe 1 --mode wake")
        assert "已订阅任务 #1" in channel.sent[-1][1]
        sub, = board.subscriptions(task_id=1)
        assert (sub.profile, sub.channel, sub.chat_id, sub.mode) == ("default", "fake", "c1", "wake")
        await channel.inject("/kanban unsubscribe 1")
        assert "已取消订阅任务 #1" in channel.sent[-1][1]
        assert board.subscriptions(task_id=1) == []
    finally:
        board.close()


def test_terminal_pion_agent_kanban_is_self_modify(home):
    assert detect("pion-agent kanban list", home=home) == SELF_MODIFY
    assert detect("pion-agent --profile default kanban archive 1", home=home) == SELF_MODIFY
