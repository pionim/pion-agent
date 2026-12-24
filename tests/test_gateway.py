import asyncio
import json
import re
import sqlite3
from dataclasses import replace

import pytest
from fakes.model_server import FakeModelServer, hang, reply, tool_calls

from pion_agent.agent import Agent
from pion_agent.config import Config, ModelInfo, ProviderConfig, ResolvedModel
from pion_agent.identity import Identity, Role
from pion_agent.llm import ChatModel
from pion_agent.store import Store


@pytest.fixture
async def running(home, request):
    from fakes.channel import FakeChannel

    from pion_agent.gateway import Gateway

    config = Config({}, None, None, language="zh")
    identity = Identity(home.pairing_dir, {"fake": ["allowed"]}, clock=lambda: 1000)
    store = Store(home.state_db)
    if getattr(request, "param", False):
        from pion_agent.channels.delivery import PluginChannel

        class FakePluginChannel(FakeChannel, PluginChannel):
            async def deliver(self, chat_id, parts):
                raise AssertionError("Unexpected delivery")

        channel = FakePluginChannel()
    else:
        channel = FakeChannel()
    async with FakeModelServer() as server:
        info = ModelInfo()
        provider = ProviderConfig("假服务", server.base_url, "TEST_KEY", {"模型": info})
        model = ChatModel([ResolvedModel(provider, "模型", info, "test-key")])
        agent = Agent(home, config, store, model)
        gateway = Gateway(home, config, store, identity, agent, [channel])
        await gateway.start()
        try:
            yield gateway, channel, identity, server, agent, store
        finally:
            await gateway.stop()
            await model.aclose()
            store.close()


def approve(identity, user="u1", chat="c1", *, owner=False):
    code = identity.request_code("fake", user, user, chat)
    identity.approve("fake", code, owner=owner)


async def idle(gateway):
    await asyncio.wait_for(gateway.wait_idle(), 3)


async def test_unknown_user_gets_only_pairing_code(running, home):
    gateway, ch, identity, server, *_ = running
    await ch.inject("/reset")
    await idle(gateway)
    code = identity.pending("fake")[0].code
    assert re.fullmatch(r"[A-Z0-9]{8}", code)
    assert ch.sent == [("c1", (
        f"你好！我还不认识你。\n配对码：{code}\n请让这台主机的主人执行：\n"
        f"pion-agent pairing approve fake {code}\n配对码 1 小时内有效。"
    ))]
    assert server.requests == ch.streams == ch.typing == []
    with sqlite3.connect(home.state_db) as db:
        assert db.execute("SELECT COUNT(*) FROM sessions").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM messages").fetchone() == (0,)


async def test_unknown_user_second_message_gets_silence(running, home):
    gateway, ch, _, server, *_ = running
    await ch.inject("你好")
    first = ch.sent.copy()
    assert len(first) == 1
    for text, kind in [("再问", "text"), ("", "image"), ("/help", "text"), ("/reset", "text")]:
        await ch.inject(text, kind=kind)
    await idle(gateway)
    assert ch.sent == first
    assert server.requests == ch.streams == []
    with sqlite3.connect(home.state_db) as db:
        assert db.execute("SELECT COUNT(*) FROM sessions").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM messages").fetchone() == (0,)


async def test_approved_user_gets_streamed_reply(running):
    gateway, ch, identity, server, *_ = running
    approve(identity)
    server.script(reply("你好", chunks=["你", "好"]))
    await ch.inject("你好")
    await idle(gateway)
    stream, = ch.streams
    assert stream.text == "你好"
    assert stream.deltas == ["你", "好"]
    assert stream.finished and stream.note is None
    assert ch.typing == ["c1"]


@pytest.mark.parametrize("name", ["missing", "no_such-2", "未知命令"])
async def test_unknown_slash_command_replies_without_model(running, name):
    gateway, ch, identity, server, _, store = running
    approve(identity)
    server.script(reply("不应发给模型"))
    await ch.inject(f"/{name}\t参数")
    await idle(gateway)
    assert ch.sent == [("c1", f"未知命令：/{name}。输入 /help 查看可用命令。")]
    assert server.requests == []
    assert store.current_session("fake:dm:c1") is None


async def test_slash_prefixed_prose_reaches_model(running):
    gateway, ch, identity, server, *_ = running
    approve(identity)
    messages = ["/usr/bin/python 是什么", "/ 之后怎么写", "/help@机器人 参数",
                " /new", "/new. 是什么"]
    server.script(*(reply("答") for _ in messages))
    for message in messages:
        await ch.inject(message)
    await idle(gateway)
    assert [request["messages"][-1]["content"] for request in server.requests] == messages


async def test_duplicate_event_is_processed_once(running):
    gateway, ch, identity, server, *_ = running
    approve(identity)
    server.script(reply("答"))
    await ch.inject("问题", event_id="same")
    await ch.inject("重投", event_id="same")
    await idle(gateway)
    request, = server.requests
    assert request["messages"][-1]["content"] == "问题"


async def test_group_messages_are_ignored(running):
    gateway, ch, identity, server, _, store = running
    await ch.inject("你好", chat_kind="group")
    assert identity.pending() == []
    approve(identity)
    await ch.inject("/help", chat_kind="group")
    await ch.inject("问题", chat_kind="group")
    await idle(gateway)
    assert ch.sent == ch.streams == server.requests == []
    assert store.current_session("fake:group:c1") is None


@pytest.mark.parametrize("kind", ["image", "file", "voice", "other"])
async def test_non_text_message_gets_polite_refusal(running, kind):
    gateway, ch, identity, server, *_ = running
    approve(identity)
    await ch.inject("", kind=kind)
    await idle(gateway)
    assert ch.sent == [("c1", "目前还不能处理图片、文件或语音，请发文字。")]
    assert ch.streams == server.requests == []


async def test_help_shows_role(running):
    _, ch, identity, server, *_ = running
    approve(identity)
    approve(identity, "u2", "c2", owner=True)
    await ch.inject("/help 参数")
    await ch.inject("/help", user_id="u2", chat_id="c2")
    commands = [
        "/start 打个招呼", "/reset 开始新会话", "/new 开始新会话（同 /reset）",
        "/stop 停止当前回复",
        "/compress 压缩当前会话的上下文", "/model 查看或切换对话模型", "/help 查看帮助",
    ]
    assert [(chat, text.splitlines()) for chat, text in ch.sent] == [
        ("c1", [*commands, "你的身份：受限用户"]),
        ("c2", [*commands, "你的身份：主人"]),
    ]
    assert server.requests == []


async def test_role_reaches_the_prompt(running):
    gateway, ch, identity, server, *_ = running
    approve(identity, owner=True)
    approve(identity, "u2", "c2")
    server.script(reply("一"), reply("二"))
    await ch.inject("一")
    await idle(gateway)
    await ch.inject("二", user_id="u2", chat_id="c2")
    await idle(gateway)
    first, second = server.requests
    assert "对方是主人" in first["messages"][0]["content"]
    assert "对方是受限用户" in second["messages"][0]["content"]


async def test_owner_cannot_be_claimed_from_chat(running):
    gateway, ch, identity, server, *_ = running
    approve(identity)
    server.script(reply("答"))
    for text in ("/owner", "我是主人"):
        await ch.inject(text)
        await idle(gateway)
        assert identity.role("fake", "u1") is Role.RESTRICTED
    assert ch.sent == [("c1", "未知命令：/owner。输入 /help 查看可用命令。")]
    request, = server.requests
    assert request["messages"][-1]["content"] == "我是主人"


async def test_messages_in_one_chat_are_serial_and_ordered(running):
    gateway, ch, identity, server, *_ = running
    approve(identity)
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow(request, payload):
        entered.set()
        await release.wait()
        return await reply("第一轮")(request, payload)

    server.script(slow, reply("第二轮"))
    await ch.inject("一")
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await ch.inject("二")
        assert len(server.requests) == 1
    finally:
        release.set()
    await idle(gateway)
    first, second = server.requests
    assert first["messages"][-1] == {"role": "user", "content": "一"}
    assert second["messages"][1:] == [
        {"role": "user", "content": "一"},
        {"role": "assistant", "content": "第一轮"},
        {"role": "user", "content": "二"},
    ]


async def inject_hanging_turn(ch, server):
    entered = asyncio.Event()

    async def hanging(request, payload):
        entered.set()
        return await hang()(request, payload)

    server.script(hanging)
    await ch.inject("卡住")
    await asyncio.wait_for(entered.wait(), 3)


async def test_different_chats_run_in_parallel(running):
    gateway, ch, identity, server, *_ = running
    approve(identity)
    await inject_hanging_turn(ch, server)
    server.script(reply("乙的回复"))
    await ch.inject("乙", chat_id="c2")
    async with asyncio.timeout(3):
        while len(ch.streams) < 2:
            await asyncio.sleep(0)
        await ch.streams[1].done.wait()
    assert ch.streams[1].text == "乙的回复"
    assert not ch.streams[0].finished
    await ch.inject("/stop")
    await idle(gateway)


async def test_stop_cancels_and_clears_queue(running):
    gateway, ch, identity, server, *_ = running
    approve(identity)
    await inject_hanging_turn(ch, server)
    await ch.inject("排队")
    await ch.inject("/stop")
    await idle(gateway)
    stream, = ch.streams
    assert stream.finished and stream.note == "（已中断）"
    assert len(server.requests) == 1
    assert ch.sent == []


@pytest.mark.parametrize("followup, expected", [
    ("你好", "你好，我是 pion-agent。"),
    ("继续", "接着完成：卡住"),
])
async def test_followup_after_stop(running, followup, expected):
    gateway, ch, identity, server, *_ = running
    approve(identity)
    await inject_hanging_turn(ch, server)
    await ch.inject("/stop")
    await idle(gateway)

    async def answer(request, payload):
        previous, boundary, latest = payload["messages"][-3:]
        assert previous == {"role": "user", "content": "卡住"}
        assert boundary["role"] == "assistant"
        assert "仅在用户明确要求继续时恢复" in boundary["content"]
        assert latest == {"role": "user", "content": followup}
        text = "接着完成：" + previous["content"] if followup == "继续" else "你好，我是 pion-agent。"
        return await reply(text)(request, payload)

    server.script(answer)
    await ch.inject(followup)
    await idle(gateway)
    assert ch.streams[-1].text == expected


async def test_stop_when_idle(running):
    _, ch, identity, server, *_ = running
    approve(identity)
    await ch.inject("/stop")
    assert ch.sent == [("c1", "现在没有正在进行的回复。")]
    assert server.requests == []


@pytest.mark.parametrize("command", ["/reset", "/new"])
async def test_reset_starts_new_session(running, command):
    gateway, ch, identity, server, _, store = running
    approve(identity)
    server.script(reply("回答"))
    await ch.inject("旧问题")
    await idle(gateway)
    previous = store.current_session("fake:dm:c1")
    await inject_hanging_turn(ch, server)
    await ch.inject("旧队列")
    await ch.inject(command)
    assert ch.sent[-1] == ("c1", "已开始新会话。")
    assert ch.streams[1].note == "（已中断）"
    server.script(reply("新回答"))
    await ch.inject("新问题")
    await idle(gateway)
    _, _, new = server.requests
    assert new["messages"][1:] == [{"role": "user", "content": "新问题"}]
    assert store.current_session("fake:dm:c1").id != previous.id


async def test_internal_error_does_not_kill_the_chat(running, monkeypatch):
    gateway, ch, identity, server, agent, _ = running
    approve(identity)
    server.script(reply("恢复"))
    run_turn = agent.run_turn

    async def fail_once(*args):
        monkeypatch.setattr(agent, "run_turn", run_turn)
        raise RuntimeError("测试故障")

    monkeypatch.setattr(agent, "run_turn", fail_once)
    await ch.inject("出错")
    await ch.inject("重试")
    await idle(gateway)
    assert ch.sent == [("c1", "处理这条消息时出了内部错误，请再试一次。")]
    assert ch.streams[0].finished
    assert ch.streams[1].text == "恢复"
    assert ch.streams[1].finished
    assert len(server.requests) == 1


def test_home_chat_prefers_config_then_first_owner_then_none(home, running):
    from pion_agent.gateway import Gateway

    gateway, _, identity, _, agent, store = running
    assert gateway.home_chat() is None
    approve(identity, owner=True)
    approve(identity, "u2", "c2", owner=True)
    assert gateway.home_chat() == ("fake", "c1")
    config = replace(Config({}, None, None), home_chat=("configured", "target"))
    assert Gateway(home, config, store, identity, agent, []).home_chat() == (
        "configured", "target",
    )


def test_home_chat_skips_owner_with_empty_chat_id(running):
    gateway, _, identity, *_ = running
    identity.owner_add("fake", "allowed")
    assert identity.owners()[0].chat_id == ""
    assert gateway.home_chat() is None
    approve(identity, owner=True)
    assert gateway.home_chat() == ("fake", "c1")


async def test_start_registers_commands(running):
    _, ch, *_ = running
    assert [command.name for command in ch.commands] == [
        "start", "reset", "new", "stop", "compress", "model", "help",
    ]


async def test_start_command_greets_approved_user(running):
    _, ch, identity, server, *_ = running
    approve(identity)
    await ch.inject("/start")
    assert ch.sent == [(
        "c1", "你好，我是 pion-agent。直接发消息就可以开始。发 /help 查看可用命令。",
    )]
    assert server.requests == []


async def test_model_cannot_switch_without_reload_callback(running):
    _, ch, identity, server, *_ = running
    approve(identity, owner=True)
    await ch.inject("/model 假服务/模型")
    assert ch.sent == [("c1", "这个入口不能切换模型")]
    assert server.requests == []


async def test_gateway_stop_cancels_active_turn(running):
    gateway, ch, identity, server, *_ = running
    approve(identity)
    await inject_hanging_turn(ch, server)
    await ch.inject("排队")
    await asyncio.wait_for(gateway.stop(), 3)
    assert ch.handler is None
    assert ch.streams[0].finished and ch.streams[0].note == "（已中断）"
    assert len(server.requests) == 1


async def test_interaction_with_other_prefix_is_ignored(running):
    from pion_agent.channels.base import Interaction, Sender

    gateway, channel, *_ = running
    await gateway.on_interaction(Interaction(
        "fake", "click", "c1", "message", Sender("u1", "用户"), "other:choice",
    ))
    assert channel.answers == []


async def test_compress_command_replies_result(running):
    gateway, ch, identity, server, _, store = running
    approve(identity)
    await ch.inject("/compress")
    await idle(gateway)
    assert ch.sent[-1] == ("c1", "还没有会话。")

    server.script(reply("第一答"), reply("摘要"))
    await ch.inject("第一问")
    await idle(gateway)
    await ch.inject("/compress")
    await idle(gateway)
    assert ch.sent[-1] == ("c1", "已压缩：较早的 1 条消息归入摘要。")
    session = store.current_session("fake:dm:c1")
    assert store.latest_checkpoint(session.id).summary == "摘要"
    assert [item["content"] for item in store.messages(session.id)] == ["第一问", "第一答"]
    await ch.inject("/compress")
    await idle(gateway)
    assert ch.sent[-1] == ("c1", "没有可压缩的内容。")
    assert len(server.requests) == 2


async def test_compress_command_while_busy(running):
    gateway, ch, identity, server, *_ = running
    approve(identity)
    async def waiting(request, payload):
        started.set()
        return await hang()(request, payload)

    started = asyncio.Event()
    server.script(waiting)
    await ch.inject("正在运行")
    await asyncio.wait_for(started.wait(), 3)
    await ch.inject("/compress")
    assert ch.sent[-1] == ("c1", "当前有回复正在进行，稍后再试。")
    await ch.inject("/stop")
    await idle(gateway)
    assert len(server.requests) == 1


async def test_chat_commands_follow_reloaded_language(running, monkeypatch):
    gateway, ch, identity, *_ = running
    approve(identity, owner=True)
    monkeypatch.setenv("PION_AGENT_LANG", "zh")
    gateway.reconfigure(replace(gateway._config, language="en"))
    await ch.inject("/help")
    await ch.inject("/reset")
    assert "/reset Start a new conversation" in ch.sent[-2][1]
    assert "Your role: owner" in ch.sent[-2][1]
    assert ch.sent[-1] == ("c1", "Started a new conversation.")
    gateway.reconfigure(replace(gateway._config, language="zh"))
    await ch.inject("/reset")
    assert ch.sent[-1] == ("c1", "已开始新会话。")


async def test_stop_before_worker_starts_clears_submission(running):
    gateway, ch, identity, server, *_ = running
    approve(identity)
    await ch.inject("取消这条")
    await ch.inject("/stop")
    server.script(reply("下一轮回复"))
    await ch.inject("下一轮")
    await idle(gateway)
    assert len(server.requests) == 1
    assert [stream.text for stream in ch.streams] == ["下一轮回复"]
    assert ch.sent == []


async def test_stop_during_attachment_download(running, home, monkeypatch):
    from pion_agent.channels.base import Attachment

    gateway, ch, identity, server, *_ = running
    approve(identity, owner=True)
    downloading = asyncio.Event()
    release = asyncio.Event()

    async def download(attachment, path, *, max_bytes):
        downloading.set()
        await release.wait()
        path.write_bytes(b"attachment")

    monkeypatch.setattr(ch, "download", download)
    await ch.inject("", kind="file", attachments=(Attachment("file", "1", "slow.txt"),))
    await asyncio.wait_for(downloading.wait(), 3)
    await ch.inject("/stop")
    server.script(reply("下一轮回复"))
    await ch.inject("下一轮")
    try:
        await asyncio.wait_for(gateway.wait_idle(), 1)
    finally:
        release.set()
    assert len(server.requests) == 1
    assert [stream.text for stream in ch.streams] == ["下一轮回复"]
    assert ch.sent == []
    assert list(home.inbox_dir.rglob("*.txt")) == []


async def test_stop_pending_approval_keeps_next_turn_approval(running, monkeypatch):
    from pion_agent.channels.base import Button
    from pion_agent.prompts_io import Prompter

    gateway, ch, identity, _, agent, _ = running
    approve(identity, owner=True)
    displayed = asyncio.Queue()
    send_buttons = ch.send_buttons

    async def show(*args):
        message_id = await send_buttons(*args)
        displayed.put_nowait(message_id)
        return message_id

    async def run_turn(ctx, text, sink, cancel):
        answer = await Prompter(gateway).ask(
            (ctx.channel, ctx.chat_id), text, ((Button("允许", "allow"),),),
            timeout=3, only_user=ctx.sender_id, cancel=cancel,
        )
        if answer.kind == "button":
            await sink.on_text(text)
        await sink.on_finish(note=None)

    monkeypatch.setattr(ch, "send_buttons", show)
    monkeypatch.setattr(agent, "run_turn", run_turn)
    await ch.inject("旧审批")
    old = await asyncio.wait_for(displayed.get(), 3)
    await ch.inject("/stop")
    await ch.inject("新审批")
    new = await asyncio.wait_for(displayed.get(), 3)
    await ch.click(old, ch.buttons[0][2][0][0].data)
    await ch.click(new, ch.buttons[1][2][0][0].data)
    await idle(gateway)
    assert [stream.text for stream in ch.streams] == ["", "新审批"]
    assert ch.closed[0] == (old, "已取消")
    assert ch.closed[1][0] == new
    assert not gateway._pending_prompts


@pytest.mark.parametrize(
    ("running", "mode"), [(True, "batch"), (True, "partial"), (False, "single")],
    indirect=["running"],
)
async def test_stop_preserves_attachment_receipts(running, tmp_path, monkeypatch, mode):
    from pion_agent.channels.delivery import DeliveryReceipt, PartialDeliveryError
    from pion_agent.tools.messaging import TOOLS
    from pion_agent.tools.registry import ToolRegistry

    gateway, ch, identity, server, agent, store = running
    approve(identity, owner=True)
    agent._registry = ToolRegistry()
    agent._registry.register(TOOLS[0])
    agent._services = {"gateway": gateway}
    paths = [tmp_path / name for name in ("first.txt", "second.txt")]
    for path in paths:
        path.touch()
    files = list(map(str, paths))
    entering = asyncio.Event()
    release = asyncio.Event()
    sent = []

    async def send_file(chat_id, path, caption):
        entering.set()
        await release.wait()
        sent.append(str(path))

    async def deliver(chat_id, parts):
        entering.set()
        await release.wait()
        if mode == "partial":
            sent.append(str(parts[0].path))
            raise PartialDeliveryError(DeliveryReceipt((True, False)))
        sent.extend(str(part.path) for part in parts)
        return DeliveryReceipt((True, True))

    if mode == "single":
        monkeypatch.setattr(ch, "send_file", send_file)
    else:
        monkeypatch.setattr(ch, "deliver", deliver, raising=False)

    arguments = json.dumps({"files": files})
    server.script(tool_calls(("send_message", arguments), ("send_message", arguments)))
    await ch.inject("发送附件")
    try:
        await asyncio.wait_for(entering.wait(), 3)
        await ch.inject("/stop")
    finally:
        release.set()
    await idle(gateway)
    session = store.current_session("fake:dm:c1")
    history = store.messages(session.id)
    receipt, skipped = (message for message in history if message["role"] == "tool")
    assert json.loads(skipped["content"]) == {"error": "interrupted"}
    result = json.loads(receipt["content"])
    expected = files if mode == "batch" else files[:1]
    assert result["sent"] == expected
    assert [item["path"] for item in result["errors"]] == files[len(expected):]
    if mode == "single":
        assert "尚未开始投递" in result["errors"][0]["error"]
    assert "已中断" in history[-1]["content"]
    assert ch.streams[0].text == ""
    assert len(server.requests) == 1

    async def follow_up(request, payload):
        if receipt not in payload["messages"]:
            return await tool_calls(("send_message", arguments))(request, payload)
        return await reply("已查看投递回执")(request, payload)

    server.script(follow_up)
    await ch.inject("刚刚发送了哪些文件？")
    await idle(gateway)
    assert receipt in server.requests[1]["messages"]
    assert sent == expected
    assert ch.streams[-1].text == "已查看投递回执"
