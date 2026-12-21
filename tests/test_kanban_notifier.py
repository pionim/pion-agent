import asyncio

import pytest
from fakes.model_server import reply
from fakes.pion_server import FakePionServer
from test_gateway_model import model_gateway, reload_runtime  # noqa: F401
from test_hooks import register
from test_run import configure_model, configure_pion, running, wait_until

from pion_agent.cli.main import build_runtime
from pion_agent.config import load_config
from pion_agent.kanban.boards import board_dir, create_board, open_board
from pion_agent.kanban.notifier import Notifier
from pion_agent.paths import Home


@pytest.fixture
def rig(home, model_gateway):  # noqa: F811
    gateway, channel, identity, server = model_gateway
    code = identity.request_code("fake", "other-owner", "主人", "origin")
    identity.approve("fake", code, owner=True)
    create_board(home, "jobs")
    board = open_board(home, "jobs")

    def notifier(dispatcher=False):
        return Notifier(home, lambda: load_config(home), gateway, identity,
                        is_dispatcher=lambda: dispatcher)

    try:
        yield board, notifier, gateway, channel, server
    finally:
        board.close()


def task(board, *, profile="default", mode="notify", chat="origin", channel="fake"):
    item, _ = board.create_task("任务", created_by="主人", assignee="default")
    if profile is not None:
        board.subscribe(item.id, profile, channel, chat, mode)
    return item.id


def complete(board, **kwargs):
    identifier = task(board, **kwargs)
    board.complete(identifier, "结果", actor="主人", artifacts=("报告.txt",))
    return identifier


async def test_delivers_each_kind_with_expected_text(rig):
    board, make, _, channel, _ = rig
    done = complete(board)
    blocked = task(board)
    board.block(blocked, "缺材料", actor="主人")
    abandoned = task(board)
    (_, run), = board.claim_ready(1)
    board.fail_run(run.id, "crashed", "退出", failure_limit=1)
    review = task(board)
    (_, run), = board.claim_ready(1)
    board.request_review(review, "待确认", run_id=run.id, reviewer=None)
    board.request_changes(review, "补充数据", actor="主人")
    assert await make().tick() == 5
    messages = [message for _, message in channel.sent]
    assert messages[0].splitlines() == [f"【看板 #{done} 任务】已完成：结果", "报告.txt"]
    assert messages[1:] == [
        f"【看板 #{blocked} 任务】已阻塞：缺材料",
        f"【看板 #{abandoned} 任务】已放弃（连续失败 1 次）：退出",
        f"【看板 #{review} 任务】等待评审：待确认",
        f"【看板 #{review} 任务】被要求修改：补充数据",
    ]


async def test_only_own_profile_subscriptions(rig):
    board, make, _, channel, _ = rig
    own = complete(board)
    other = complete(board, profile="other")
    assert await make(True).tick() == 1
    assert [message.splitlines()[0] for _, message in channel.sent] == [
        f"【看板 #{own} 任务】已完成：结果",
    ]
    assert board.subscriptions(task_id=other)


async def test_two_notifiers_deliver_once(rig, monkeypatch):
    board, make, _, channel, _ = rig
    a, b = make(), make()
    send = channel.send_text

    async def yield_then_send(*args):
        await asyncio.sleep(0)
        await send(*args)

    monkeypatch.setattr(channel, "send_text", yield_then_send)
    for _ in range(50):
        complete(board)
        assert sum(await asyncio.gather(a.tick(), b.tick())) == 1
    assert len({message for _, message in channel.sent}) == len(channel.sent) == 50


async def test_send_failure_rewinds_and_retries(rig, monkeypatch):
    board, make, _, channel, _ = rig
    identifier = task(board)
    board.block(identifier, "先阻塞", actor="主人")
    board.complete(identifier, "后完成", actor="主人")
    send = channel.send_text

    async def fail_completion(chat, message):
        if "已完成" in message:
            raise OSError
        await send(chat, message)

    notifier = make()
    with monkeypatch.context() as patch:
        patch.setattr(channel, "send_text", fail_completion)
        assert await notifier.tick() == 1
    blocked = next(event for event in board.events(task_id=identifier) if event.kind == "blocked")
    assert board.subscriptions(task_id=identifier)[0].last_event_id == blocked.id
    assert await notifier.tick() == 1
    assert [message.split("】")[1] for _, message in channel.sent] == ["已阻塞：先阻塞", "已完成：后完成"]


async def test_gives_up_to_home_chat_after_five_failures(rig, monkeypatch):
    board, make, _, channel, _ = rig
    complete(board)
    send = channel.send_text
    attempts = []

    async def fail_origin(chat, message):
        attempts.append(chat)
        if chat == "origin":
            raise OSError
        await send(chat, message)

    monkeypatch.setattr(channel, "send_text", fail_origin)
    notifier = make()
    assert [await notifier.tick() for _ in range(6)] == [0, 0, 0, 0, 1, 0]
    assert attempts == ["origin"] * 5 + ["u1"]
    assert len(channel.sent) == 1


@pytest.mark.parametrize("target", [("missing", "origin"), ("fake", "u2")])
async def test_invalid_target_falls_back_to_home_chat(rig, target):
    board, make, _, channel, _ = rig
    complete(board, channel=target[0], chat=target[1])
    assert await make().tick() == 1
    assert [chat for chat, _ in channel.sent] == ["u1"]


async def test_wake_triggers_turn(rig):
    board, make, gateway, channel, server = rig
    complete(board, mode="wake")
    server.script(reply("收到"))
    assert await make().tick() == 1
    await gateway.wait_idle()
    assert channel.sent == []
    assert channel.streams[-1].text == "收到"
    assert any(message["role"] == "user" and "[看板通知]" in str(message["content"])
               and "请查看任务并决定下一步" in str(message["content"])
               for message in server.requests[0]["messages"])


async def test_both_mode_order(rig, monkeypatch):
    board, make, gateway, channel, server = rig
    complete(board, mode="both")
    server.script(reply("收到"))
    wake = gateway.wake
    calls = []

    async def check_wake(*args):
        assert len(channel.sent) == 1
        calls.append(args)
        return await wake(*args)

    monkeypatch.setattr(gateway, "wake", check_wake)
    assert await make().tick() == 1
    await gateway.wait_idle()
    assert len(calls) == len(server.requests) == 1


async def test_review_requested_never_wakes(rig):
    board, make, gateway, channel, server = rig
    identifier = task(board, mode="wake")
    (_, run), = board.claim_ready(1)
    board.request_review(identifier, "请评审", run_id=run.id, reviewer=None)
    assert await make().tick() == 1
    await gateway.wait_idle()
    assert "等待评审：请评审" in channel.sent[0][1]
    assert not server.requests


async def test_unsubscribed_events_only_from_dispatcher(rig):
    board, make, _, channel, _ = rig
    complete(board, profile=None)
    assert await make().tick() == 0
    assert not channel.sent
    assert await make(True).tick() == 1
    assert [chat for chat, _ in channel.sent] == ["u1"]


async def test_unsubscribed_cursor_survives_restart(rig):
    board, make, _, channel, _ = rig
    complete(board, profile=None)
    assert await make(True).tick() == 1
    assert await make(True).tick() == 0
    complete(board, profile=None)
    assert await make(True).tick() == 1
    assert len(channel.sent) == 2


async def test_unsubscribed_cursor_survives_dispatcher_profile_change(home, rig):
    board, make, gateway, channel, _ = rig
    complete(board, profile=None)
    assert await make(True).tick() == 1
    other = Home(home.root / "profiles" / "other", "other")
    notifier = Notifier(other, lambda: load_config(other), gateway, gateway._identity,
                        is_dispatcher=lambda: True)
    assert await notifier.tick() == 0
    complete(board, profile=None)
    assert await notifier.tick() == 1
    assert len(channel.sent) == 2


async def test_no_writes_when_no_subscriptions(home, rig):
    board, make, _, _, _ = rig
    complete(board, profile=None)
    directory = board_dir(home, "jobs")
    before = {path.name: path.stat().st_mtime_ns for path in directory.iterdir()}
    assert await make().tick() == 0
    assert {path.name: path.stat().st_mtime_ns for path in directory.iterdir()} == before


async def test_subscription_removed_after_done_delivered(rig):
    board, make, _, channel, _ = rig
    identifier = complete(board)
    assert board.subscriptions(task_id=identifier)
    assert await make().tick() == 1
    assert not board.subscriptions(task_id=identifier)
    assert await make(True).tick() == 0
    assert len(channel.sent) == 1


async def test_wake_refused_for_non_owner_chat(rig):
    _, _, gateway, channel, server = rig
    assert not await gateway.wake("fake", "u2", "测试")
    await gateway.wait_idle()
    assert not channel.sent and not server.requests


async def test_message_goes_through_pre_send_hook(rig):
    board, make, gateway, channel, _ = rig
    complete(board)
    register(gateway._hooks, "pre_send", lambda event: "钩子：" + event.text)
    assert await make().tick() == 1
    assert channel.sent[0][1].startswith("钩子：【看板")


async def test_stop_waits_for_delivery(rig, monkeypatch):
    board, make, _, channel, _ = rig
    complete(board)
    entered, release = asyncio.Event(), asyncio.Event()
    send = channel.send_text

    async def delayed_send(*args):
        entered.set()
        await release.wait()
        await send(*args)

    monkeypatch.setattr(channel, "send_text", delayed_send)
    notifier = make()
    await notifier.start()
    await asyncio.wait_for(entered.wait(), 1)
    stop = asyncio.create_task(notifier.stop())
    try:
        await asyncio.sleep(0)
        assert not stop.done()
        assert not channel.sent
    finally:
        release.set()
        await asyncio.wait_for(stop, 1)
    assert len(channel.sent) == 1


async def test_run_gateway_dispatcher_delivers_unsubscribed_event(home):
    async with FakePionServer() as pion:
        configure_pion(home, pion)
        configure_model(home, "http://127.0.0.1:1/v1")
        runtime = build_runtime(home)
        code = runtime.identity.request_code("pion", "owner", "主人", "owner-chat")
        runtime.identity.approve("pion", code, owner=True)
        board = open_board(home)
        try:
            complete(board, profile=None)
            async with running(runtime):
                await wait_until(lambda: bool(pion.messages))
                assert len(pion.messages) == 1
                assert "已完成：结果" in pion.messages[0]["text"]
        finally:
            board.close()
