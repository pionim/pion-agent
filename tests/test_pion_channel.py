import asyncio
import hmac
import json
import re
import shlex
import time
from contextlib import asynccontextmanager, closing

import httpx
import pytest
from fakes.model_server import FakeModelServer, drop_after, reply, tool_calls
from fakes.pion_server import FakePionServer
from test_run import configure_model, configure_pion, running

from pion_agent.agent import Agent
from pion_agent.channels.base import (
    Attachment,
    Button,
    ChannelFatal,
    Command,
    InboundMessage,
    Interaction,
    Sender,
)
from pion_agent.channels.pion.channel import MAX_MESSAGE_CHARS, PionChannel
from pion_agent.channels.pion.client import BotClient
from pion_agent.channels.pion.stream import PionStream
from pion_agent.channels.registry import build_channels
from pion_agent.cli.main import build_runtime
from pion_agent.config import (
    Config,
    ModelInfo,
    PionChannelConfig,
    ProviderConfig,
    ResolvedModel,
)
from pion_agent.errors import UserFacingError
from pion_agent.gateway import COMMANDS, Gateway
from pion_agent.identity import Identity
from pion_agent.llm import ChatModel
from pion_agent.store import Store


@pytest.fixture
async def srv():
    async with FakePionServer(enforce_chat_rate=True) as server:
        yield server


class Recorder:
    def __init__(self):
        self.messages = []
        self.interactions = []

    async def on_message(self, message):
        self.messages.append(message)

    async def on_interaction(self, interaction):
        self.interactions.append(interaction)


def client(srv):
    return BotClient(srv.api_root, srv.token)


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


def state(home):
    path = home.platform_dir("pion") / "state.json"
    return json.loads(path.read_text()) if path.exists() else {}


@asynccontextmanager
async def running_channel(home, srv, handler=None):
    channel = PionChannel(home, PionChannelConfig(), client(srv))
    try:
        if handler is not None:
            await channel.start(handler)
        yield channel
    finally:
        await channel.stop()


async def test_text_event_becomes_inbound_message(home, srv):
    handler = Recorder()
    seq = srv.push_text("c", "u", "你好", user_name="用户")
    event_id = f"evt_{srv.bot_id.replace('-', '')}_{seq}"
    async with running_channel(home, srv, handler):
        await until(lambda: len(handler.messages) == 1)
    assert handler.messages == [
        InboundMessage("pion", event_id, "c", "dm", Sender("u", "用户"), "你好", "text")
    ]


@pytest.mark.parametrize("kind", ["image", "file", "voice"])
async def test_image_event_is_marked_non_text(home, srv, kind):
    handler = Recorder()
    seq = srv.push_text("c", "u", "说明", kind=kind)
    event_id = f"evt_{srv.bot_id.replace('-', '')}_{seq}"
    async with running_channel(home, srv, handler):
        await until(lambda: len(handler.messages) == 1)
    assert handler.messages == [
        InboundMessage("pion", event_id, "c", "dm", Sender("u", "小明"), "说明", kind)
    ]


async def test_own_and_unknown_events_are_skipped_but_cursor_advances(home, srv):
    handler = Recorder()
    srv.push_text("c", "u", "用户消息")
    srv.push_text("c", srv.bot_id, "机器人消息", is_bot=None)
    srv.push_text("c", srv.bot_id, "机器人消息", is_bot=True)
    srv.push_event({"event_type": "interaction.created", "seq": 9})
    async with running_channel(home, srv, handler):
        await until(lambda: state(home).get("cursor") == 10)
    assert [m.text for m in handler.messages] == ["用户消息"]


async def test_cursor_persists_across_restart(home, srv):
    handler = Recorder()
    srv.push_text("c", "u", "一")
    seq = srv.push_text("c", "u", "二")
    async with running_channel(home, srv, handler):
        await until(lambda: state(home).get("cursor") == seq + 1)
    assert [m.text for m in handler.messages] == ["一", "二"]
    assert state(home) == {"cursor": seq + 1, "bot_id": srv.bot_id}
    new_handler = Recorder()
    async with running_channel(home, srv, new_handler):
        srv.push_text("c", "u", "三")
        await until(lambda: state(home).get("cursor") == seq + 2)
    assert [m.text for m in new_handler.messages] == ["三"]


async def test_cursor_resets_when_bot_changes(home, srv):
    seq = srv.push_text("c", "u", "旧消息")
    async with running_channel(home, srv, Recorder()):
        await until(lambda: state(home).get("cursor") == seq + 1)
    async with FakePionServer() as other:
        other.bot_id = "00000000-0000-0000-0000-000000000002"
        other.push_text("c", "u", "新机器人")
        handler = Recorder()
        async with running_channel(home, other, handler):
            await until(lambda: state(home).get("bot_id") == other.bot_id)
            await until(lambda: bool(handler.messages))
        assert other.calls["events.poll"][0]["cursor"] == 0
        assert [m.text for m in handler.messages] == ["新机器人"]


async def test_cursor_waits_for_handler(home, srv):
    entered = asyncio.Event()
    release = asyncio.Event()

    class BlockingHandler:
        async def on_message(self, message):
            entered.set()
            await release.wait()

    seq = srv.push_text("c", "u", "等待")
    async with running_channel(home, srv, BlockingHandler()):
        await asyncio.wait_for(entered.wait(), 5)
        assert state(home).get("cursor", 0) == 0
        release.set()
        await until(lambda: state(home).get("cursor") == seq + 1)


@pytest.mark.parametrize("error", ["INTERNAL", "UNAVAILABLE", "PROXY_502"])
async def test_poll_survives_server_errors(home, srv, error):
    handler = Recorder()
    delays = []
    srv.fail_next("events.poll", error)
    srv.fail_next("events.poll", error)

    async def sleep(delay):
        delays.append(delay)
        if len(delays) == 2:
            srv.push_text("c", "u", "恢复了")

    async with running_channel(home, srv) as channel:
        channel._sleep = sleep
        await channel.start(handler)
        await until(lambda: bool(handler.messages))
        assert delays == [1, 2]
        srv.fail_next("events.poll", error)
        srv.push_event({"event_type": "interaction.created"})
        await until(lambda: len(delays) == 3)
    assert delays == [1, 2, 1]
    assert [m.text for m in handler.messages] == ["恢复了"]


async def test_invalid_token_is_fatal_with_guidance(home, srv):
    async with running_channel(home, srv, Recorder()) as channel:
        srv.revoke_token()
        with pytest.raises(ChannelFatal, match="重新配对"):
            await asyncio.wait_for(channel.wait_closed(), 5)


async def test_poll_preempted_is_fatal(home, srv):
    srv.fail_next("events.poll", "POLL_PREEMPTED")
    async with running_channel(home, srv, Recorder()) as channel:
        with pytest.raises(ChannelFatal, match="另一个进程"):
            await asyncio.wait_for(channel.wait_closed(), 5)


async def test_webhook_active_is_fatal(home, srv):
    srv.fail_next("events.poll", "WEBHOOK_ACTIVE")
    async with running_channel(home, srv, Recorder()) as channel:
        with pytest.raises(ChannelFatal, match="channels.pion.mode"):
            await asyncio.wait_for(channel.wait_closed(), 5)


async def test_long_text_is_split_without_loss(home, srv):
    text = "信" * (MAX_MESSAGE_CHARS - 2) + "\n" + "标" * (MAX_MESSAGE_CHARS + 11)
    assert len(text) == MAX_MESSAGE_CHARS * 2 + 10
    async with running_channel(home, srv) as channel:
        await channel.send_text("c", text)
    assert MAX_MESSAGE_CHARS == 16000
    assert len(srv.calls["messages.send"]) == len(srv.messages) == 3
    assert srv.messages[0]["text"].endswith("\n")
    assert "".join(m["text"] for m in srv.messages) == text


@asynccontextmanager
async def stream_for(srv, **kwargs):
    bot = client(srv)
    try:
        yield PionStream(bot, "c", max_chars=64000, **kwargs)
    finally:
        await bot.aclose()


async def test_stream_is_throttled(srv):
    now = 0.0
    async with stream_for(srv, clock=lambda: now) as stream:
        for letter in "甲乙丙丁戊":
            await stream.append(letter)
            now += 0.09
        assert len(srv.calls["messages.appendStream"]) == 1
        assert srv.messages[0]["text"] == "甲"
        assert not srv.messages[0]["finished"]
        await stream.finish()
    assert [call["seq"] for call in srv.calls["messages.appendStream"]] == [1, 2]
    assert srv.messages[0]["text"] == "甲乙丙丁戊"
    assert srv.messages[0]["finished"]


async def test_stream_rolls_over_when_too_long(home, srv):
    text = "🦜" * 64000 + "结束"
    async with running_channel(home, srv) as channel:
        stream = await channel.start_stream("c")
        await stream.append(text)
        await stream.finish()
    assert len(srv.calls["messages.startStream"]) == len(srv.messages) == 2
    assert [len(m["text"]) for m in srv.messages] == [64000, 2]
    assert "".join(m["text"] for m in srv.messages) == text
    assert all(m["finished"] and m["format"] == "markdown" for m in srv.messages)
    calls = srv.calls["messages.appendStream"]
    assert [call["seq"] for call in calls] == [*range(1, 17), 1]
    assert all(len(call["chunk"]["text"]) <= 4000 for call in calls)


async def test_stream_finish_with_note_and_idempotent(srv):
    async with stream_for(srv) as stream:
        await stream.append("回复")
        await stream.finish(note="说明")
        await stream.finish(note="忽略")
    assert len(srv.calls["messages.finishStream"]) == 1
    assert srv.messages[0]["text"] == "回复\n\n说明"
    assert srv.messages[0]["finished"]


async def test_cancelled_append_can_still_finish_in_flight_stream(srv, monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    dispatch = srv._dispatch

    async def delay_start_reply(method, params):
        result = await dispatch(method, params)
        if method == "messages.startStream":
            started.set()
            await release.wait()
        return result

    monkeypatch.setattr(srv, "_dispatch", delay_start_reply)
    async with stream_for(srv) as stream:
        append = asyncio.create_task(stream.append("前半句"))
        try:
            await asyncio.wait_for(started.wait(), 5)
            append.cancel()
            with pytest.raises(asyncio.CancelledError):
                await append
        finally:
            release.set()
        await asyncio.wait_for(stream.finish(note="（已中断）"), 5)
    assert len(srv.messages) == 1
    assert srv.messages[0]["text"] == "前半句\n\n（已中断）"
    assert srv.messages[0]["finished"]


async def test_stream_note_without_append(srv):
    async with stream_for(srv) as stream:
        await stream.finish(note="说明")
    assert len(srv.messages) == 1
    assert srv.messages[0]["text"] == "说明"
    assert srv.messages[0]["finished"]


async def test_stream_never_started_sends_nothing(srv):
    async with stream_for(srv) as stream:
        await stream.finish()
        await stream.finish()
    assert not srv.calls
    assert not srv.messages


async def test_stream_append_failure_falls_back_to_send(srv):
    async with stream_for(srv, min_interval=0) as stream:
        await stream.append("已送达")
        srv.fail_next("messages.appendStream", "INTERNAL")
        await stream.append("补发")
        await stream.append("后续")
        await stream.finish(note="说明")
    assert [m["text"] for m in srv.messages] == ["已送达", "补发", "后续\n\n说明"]
    assert len(srv.calls["messages.send"]) == 2
    assert len(srv.calls["messages.startStream"]) == len(srv.calls["messages.finishStream"]) == 1
    assert all(m["finished"] for m in srv.messages)


def test_missing_token_gives_setup_hint(home):
    assert build_channels(home, Config({}, None, None), {}) == []
    config = Config({}, None, None, pion=PionChannelConfig(enabled=True))
    with pytest.raises(UserFacingError, match="缺少 PION_BOT_TOKEN.*pion-agent setup"):
        build_channels(home, config, {"PION_API_ROOT": "http://127.0.0.1"})
    with pytest.raises(UserFacingError, match="缺少 PION_API_ROOT.*pion-agent setup"):
        build_channels(home, config, {"PION_BOT_TOKEN": "test"})


async def test_check_typing_and_commands(home, srv, caplog):
    config = Config({}, None, None, pion=PionChannelConfig(enabled=True))
    [channel] = build_channels(
        home, config, {"PION_API_ROOT": srv.api_root, "PION_BOT_TOKEN": srv.token},
    )
    try:
        assert isinstance(channel, PionChannel)
        assert await channel.check() == "Pion IM：已连接（机器人 测试机器人）"
        await channel.send_typing("c")
        assert srv.calls["chats.sendAction"] == [{"chat_id": "c", "action": "typing"}]
        srv.fail_next("chats.sendAction", "INTERNAL")
        await channel.send_typing("c")
        assert "正在输入" in caplog.text
        await channel.set_commands([Command("help", "帮助")])
        assert srv.commands == [{"command": "help", "description": "帮助"}]
    finally:
        await channel.stop()


@asynccontextmanager
async def running_gateway(home, srv, model_server, *, allow=False):
    config = Config({}, None, None)
    identity = Identity(home.pairing_dir, {"pion": ["u"]} if allow else None)
    info = ModelInfo()
    provider = ProviderConfig("假服务", model_server.base_url, "TEST_KEY", {"模型": info})
    model = ChatModel([ResolvedModel(provider, "模型", info, "test-key")])
    try:
        with closing(Store(home.state_db)) as store:
            async with running_channel(home, srv) as channel:
                agent = Agent(home, config, store, model)
                gateway = Gateway(home, config, store, identity, agent, [channel])
                await gateway.start()
                try:
                    yield identity
                finally:
                    await gateway.stop()
    finally:
        await model.aclose()


async def test_end_to_end_pair_approve_chat(home, srv):
    async with FakeModelServer() as model:
        model.script(reply("模型回复"))
        async with running_gateway(home, srv, model) as identity:
            srv.push_text("c", "u", "未批准")
            await until(lambda: bool(srv.messages))
            code = re.search(r"配对码：([A-Z2-9]{8})", srv.messages[0]["text"])
            assert code is not None
            assert not model.requests
            identity.approve("pion", code[1], owner=True)
            srv.push_text("c", "u", "已批准")
            await until(lambda: len(srv.messages) == 2 and srv.messages[1]["finished"])
        assert srv.messages[1]["text"] == "模型回复"
        assert len(srv.calls["messages.startStream"]) == 1
        assert len(model.requests) == 1
        assert "主人" in model.requests[0]["messages"][0]["content"]
        assert srv.commands == [
            {"command": command.name, "description": command.description} for command in COMMANDS
        ]


async def test_end_to_end_model_drop_closes_stream(home, srv):
    async with FakeModelServer() as model:
        model.script(drop_after("前半句"), reply("恢复了"), reply(""))
        async with running_gateway(home, srv, model, allow=True):
            srv.push_text("c", "u", "断开")
            await until(lambda: len(srv.messages) == 1 and srv.messages[0]["finished"])
            assert "前半句" in srv.messages[0]["text"]
            assert "中途中断" in srv.messages[0]["text"]
            srv.push_text("c", "u", "继续")
            await until(lambda: len(srv.messages) == 2 and srv.messages[1]["finished"])
            assert srv.messages[1]["text"] == "恢复了"
            srv.push_text("c", "u", "空回复")
            await until(lambda: len(srv.messages) == 3 and srv.messages[2]["finished"])
            assert srv.messages[2]["text"] == "（模型没有返回内容）"


async def test_end_to_end_survives_restart(home, srv):
    async with FakeModelServer() as model:
        model.script(reply("答一"), reply("答二"))
        async with running_gateway(home, srv, model, allow=True):
            seq = srv.push_text("c", "u", "问一")
            await until(lambda: len(srv.messages) == 1 and srv.messages[0]["finished"])
        assert state(home)["cursor"] == seq + 1
        await asyncio.sleep(1)
        poll_count = len(srv.calls["events.poll"])
        async with running_gateway(home, srv, model, allow=True):
            srv.push_text("c", "u", "问二")
            await until(lambda: len(srv.messages) == 2 and srv.messages[1]["finished"])
        assert srv.calls["events.poll"][poll_count]["cursor"] == seq + 1
        assert [m["text"] for m in srv.messages] == ["答一", "答二"]
        assert len(model.requests) == 2
        assert model.requests[1]["messages"][1:] == [
            {"role": "user", "content": "问一"},
            {"role": "assistant", "content": "答一"},
            {"role": "user", "content": "问二"},
        ]


async def test_new_bot_event_with_same_seq_reaches_model(home, srv):
    async with FakePionServer() as new_srv, FakeModelServer() as model:
        new_srv.bot_id = "00000000-0000-0000-0000-000000000002"
        model.script(reply("旧机器人回复"), reply("新机器人回复"))
        async with running_gateway(home, srv, model, allow=True):
            seq = srv.push_text("c", "u", "旧机器人")
            await until(lambda: state(home).get("cursor") == seq + 1)
            await until(lambda: len(srv.messages) == 1 and srv.messages[0]["finished"])
        async with running_gateway(home, new_srv, model, allow=True):
            assert new_srv.push_text("c", "u", "新机器人") == seq
            await until(lambda: state(home).get("cursor") == seq + 1)
            await until(lambda: len(new_srv.messages) == 1 and new_srv.messages[0]["finished"])
        assert len(model.requests) == 2
        assert new_srv.messages[0]["text"] == "新机器人回复"


async def test_send_buttons_uses_inline_keyboard(home, srv):
    async with running_channel(home, srv) as channel:
        assert channel.supports_buttons
        message_id = await channel.send_buttons(
            "c", "继续吗？", [[Button("允许", "yes"), Button("拒绝", "no")], [Button("返回", "back")]],
        )
    message, = srv.messages
    assert message_id == str(message["message_id"])
    assert message["text"] == "继续吗？"
    assert message["reply_markup"] == {"inline_keyboard": [
        [{"text": "允许", "callback_data": "yes"}, {"text": "拒绝", "callback_data": "no"}],
        [{"text": "返回", "callback_data": "back"}],
    ]}


async def test_interaction_event_reaches_handler(home, srv):
    handler = Recorder()
    interaction_id = srv.push_interaction("c", "u", 42, "yes")
    async with running_channel(home, srv, handler):
        await until(lambda: state(home).get("cursor") == 2)
    assert handler.interactions == [
        Interaction("pion", interaction_id, "c", "42", Sender("u", "小明"), "yes"),
    ]
    assert handler.messages == []


async def test_answer_interaction_and_close_buttons(home, srv):
    async with running_channel(home, srv) as channel:
        message_id = await channel.send_buttons("c", "待确认", [[Button("允许", "yes")]])
        assert srv.messages[0]["reply_markup"]["inline_keyboard"]
        interaction_id = srv.push_interaction("c", "u", message_id, "yes")
        await channel.answer_interaction(interaction_id, "已收到")
        await channel.close_buttons("c", message_id, "处理完成")
    assert srv.answered == [{"interaction_id": interaction_id, "text": "已收到"}]
    message, = srv.messages
    assert message["text"] == "处理完成"
    assert "reply_markup" not in message


async def test_image_event_carries_attachment_and_caption(home, srv, tmp_path):
    handler = Recorder()
    seq = srv.push_image("c", "u", b"abc", caption="图片说明")
    async with running_channel(home, srv, handler) as channel:
        await until(lambda: len(handler.messages) == 1)
        message, = handler.messages
        assert message.kind == "image"
        assert message.text == "图片说明"
        attachment, = message.attachments
        assert attachment == Attachment("image", f"file_{seq}", "image.png", "image/png", 3)
        dest = tmp_path / "image.png"
        await channel.download(attachment, dest, max_bytes=3)
    assert dest.read_bytes() == b"abc"


async def test_file_event_carries_attachment(home, srv):
    handler = Recorder()
    seq = srv.push_file("c", "u", "报告.txt", b"abcd")
    async with running_channel(home, srv, handler):
        await until(lambda: len(handler.messages) == 1)
    message, = handler.messages
    assert message.kind == "file"
    assert message.text == ""
    assert message.attachments == (
        Attachment("file", f"file_{seq}", "报告.txt", "application/octet-stream", 4),
    )


async def test_send_image_uploads_multipart(home, srv, tmp_path):
    path = tmp_path / "图片.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n")
    async with running_channel(home, srv) as channel:
        await channel.send_image("c", path, "看图")
    assert srv.media == [{
        "chat_id": "c", "kind": "image", "name": path.name,
        "data": path.read_bytes(), "caption": "看图",
    }]


async def test_send_file_or_documented_fallback(home, srv, tmp_path):
    path = tmp_path / "report.txt"
    path.write_text("报告", encoding="utf-8")
    async with running_channel(home, srv) as channel:
        await channel.send_file("c", path, "看报告")
    assert srv.media == [{
        "chat_id": "c", "kind": "file", "name": path.name,
        "data": path.read_bytes(), "caption": "看报告",
    }]


async def test_interaction_via_webhook(home, srv):
    secret = "webhook-test-secret"
    cfg = PionChannelConfig(mode="webhook", webhook_host="127.0.0.1", webhook_port=0)
    handler = Recorder()
    channel = PionChannel(home, cfg, client(srv), webhook_secret=secret)
    interaction_id = srv.push_interaction("c", "u", 42, "yes")
    try:
        await channel.start(handler)
        [event] = await channel._client.poll_events(0, timeout=0)
        body = json.dumps(event).encode()
        timestamp = str(int(time.time()))
        digest = hmac.digest(secret.encode(), f"v1:{timestamp}:".encode() + body, "sha256")
        async with httpx.AsyncClient(trust_env=False) as http:
            response = await http.post(
                f"http://127.0.0.1:{channel._webhook.port}{cfg.webhook_path}", content=body,
                headers={
                    "X-Beacon-Timestamp": timestamp, "X-Beacon-Signature": f"v1={digest.hex()}",
                },
            )
        assert response.status_code == 200
        assert handler.interactions == [
            Interaction("pion", interaction_id, "c", "42", Sender("u", "小明"), "yes"),
        ]
        assert handler.messages == []
    finally:
        await channel.stop()


async def test_end_to_end_approval_by_button(home, srv, tmp_path):
    target = tmp_path / "需要批准才能删除"
    target.mkdir()
    (target / "marker").write_text("仅用于测试", encoding="utf-8")
    async with FakeModelServer() as server:
        configure_model(home, server.base_url)
        configure_pion(home, srv)
        server.script(
            tool_calls(("terminal", json.dumps({
                "command": f"rm -rf {shlex.quote(str(target))}", "workdir": str(tmp_path),
            }))),
            reply("操作完成"),
        )
        runtime = build_runtime(home)
        code = runtime.identity.request_code("pion", "u", "主人", "c")
        runtime.identity.approve("pion", code, owner=True)
        async with running(runtime):
            srv.push_text("c", "u", "删除测试目录")
            await until(lambda: any("reply_markup" in m for m in srv.messages))
            prompt, = (m for m in srv.messages if "reply_markup" in m)
            buttons = [b for row in prompt["reply_markup"]["inline_keyboard"] for b in row]
            assert len(buttons) == 4
            once, = (b for b in buttons if b["text"] == "允许一次")
            assert target.is_dir()
            assert len(server.requests) == 1
            interaction_id = srv.push_interaction(
                "c", "u", prompt["message_id"], once["callback_data"],
            )
            await until(lambda: any(m["text"] == "操作完成" and m["finished"] for m in srv.messages))
            assert srv.answered == [{"interaction_id": interaction_id}]
            assert not target.exists()
            result, = (m for m in server.requests[1]["messages"] if m["role"] == "tool")
            assert json.loads(result["content"])["exit_code"] == 0
            assert prompt["text"] == "已选择：允许一次"
            assert "reply_markup" not in prompt


async def test_voice_event_carries_attachment(home, srv):
    handler = Recorder()
    seq = srv._push_media("c", "u", "voice", "语音.ogg", "audio/ogg", b"ogg", "语音说明")
    async with running_channel(home, srv, handler):
        await until(lambda: len(handler.messages) == 1)
    message, = handler.messages
    assert message.kind == "voice"
    assert message.text == "语音说明"
    assert message.attachments == (Attachment("voice", f"file_{seq}", "语音.ogg", "audio/ogg", 3),)


async def test_health_reports_last_receive_failure(home, srv):
    handler = Recorder()
    srv.fail_next("events.poll", "INTERNAL", message=f"{srv.api_root}/{srv.token}")
    async with running_channel(home, srv, handler) as channel:
        await until(lambda: channel.health() is not None)
        assert "Pion IM" in channel.health()
        assert srv.token not in channel.health() and srv.api_root not in channel.health()
        srv.push_text("c", "u", "恢复")
        await until(lambda: bool(handler.messages))
        assert channel.health() is None
