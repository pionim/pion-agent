import asyncio
import json
import time
from contextlib import asynccontextmanager
from dataclasses import replace

import httpx
import pytest
from aiohttp import web

from pion_agent.channels.base import (
    Attachment,
    Button,
    ChannelFatal,
    Command,
    InboundMessage,
    Interaction,
    Sender,
)
from pion_agent.channels.registry import build_channels
from pion_agent.channels.telegram import factory
from pion_agent.channels.telegram.channel import TelegramChannel
from pion_agent.channels.telegram.client import TelegramClient, TelegramError
from pion_agent.config import Config, TelegramChannelConfig
from pion_agent.errors import UserFacingError
from tests.fakes.telegram_server import FakeTelegram


class RecordingHandler:
    def __init__(self):
        self.messages = []
        self.interactions = []

    async def on_message(self, message):
        self.messages.append(message)

    async def on_interaction(self, interaction):
        self.interactions.append(interaction)


async def eventually(condition):
    async with asyncio.timeout(3):
        while not condition():
            await asyncio.sleep(0.005)


@pytest.fixture
async def fake():
    async with FakeTelegram() as service:
        yield service


@pytest.fixture
def make_channel(home, fake):
    @asynccontextmanager
    async def make(**settings):
        config = TelegramChannelConfig(enabled=True, api_base=fake.api_base, **settings)
        client = TelegramClient(fake.token, api_base=config.api_base)
        channel = TelegramChannel(home, config, client, webhook_secret="secret")
        try:
            yield channel
        finally:
            await channel.stop()
    return make


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.delays = []

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.delays.append(seconds)
        self.now += seconds


@pytest.fixture
def clock():
    return FakeClock()


def use_clock(channel, clock):
    channel._clock = clock
    channel._sleep = clock.sleep


async def test_private_text_becomes_inbound_dm(fake, make_channel):
    handler = RecordingHandler()
    event_id = fake.push_text(42, 7, "  你好  ", **{
        "from": {"id": 7, "first_name": "小明", "last_name": "陈", "is_bot": False},
    })
    async with make_channel() as channel:
        assert await channel.check() == "已连接 @pion_test_bot"
        await channel.start(handler)
        await eventually(lambda: handler.messages)
    assert handler.messages == [
        InboundMessage("telegram", str(event_id), "42", "dm", Sender("7", "小明 陈"), "你好"),
    ]


async def test_offset_persisted_and_resumed(fake, make_channel, home):
    first = RecordingHandler()
    fake.push_text(42, 7, "第一条")
    state = home.platform_dir("telegram") / "state.json"
    async with make_channel() as channel:
        await channel.start(first)
        await eventually(state.exists)
    assert json.loads(state.read_text())["offset"] == 2
    assert [message.text for message in first.messages] == ["第一条"]

    # 模拟服务端尚未见到上一次确认，仍保留已处理的更新。
    fake.push_update({"update_id": 1, "message": {
        "chat": {"id": 42, "type": "private"}, "from": {"id": 7}, "text": "第一条",
    }})
    fake.push_text(42, 7, "第二条")
    second = RecordingHandler()
    fake.calls["getUpdates"].clear()
    async with make_channel() as channel:
        await channel.start(second)
        await eventually(lambda: second.messages)
    assert fake.calls["getUpdates"][0]["offset"] == 2
    assert [message.text for message in second.messages] == ["第二条"]


async def test_poll_error_backs_off_and_continues(fake, make_channel, clock):
    for _ in range(7):
        fake.fail_next("getUpdates", 500)
    fake.push_text(42, 7, "恢复")
    handler = RecordingHandler()
    async with make_channel() as channel:
        use_clock(channel, clock)
        await channel.start(handler)
        await eventually(lambda: handler.messages)
    assert clock.delays == [1, 2, 4, 8, 16, 30, 30]
    assert len(fake.calls["getUpdates"]) >= 8
    assert [message.text for message in handler.messages] == ["恢复"]


@pytest.mark.parametrize("method", ["getMe", "getUpdates"])
async def test_401_is_fatal(fake, make_channel, method):
    fake.fail_next(method, 401)
    async with make_channel() as channel:
        async with asyncio.timeout(3):
            with pytest.raises(ChannelFatal, match="Token"):
                await channel.start(RecordingHandler())
                await channel.wait_closed()
    assert len(fake.calls["getMe"]) == 1
    assert len(fake.calls["getUpdates"]) == (method == "getUpdates")


async def test_409_is_fatal_with_hint(fake, make_channel):
    fake.fail_next("getUpdates", 409)
    async with make_channel() as channel:
        await channel.start(RecordingHandler())
        async with asyncio.timeout(3):
            with pytest.raises(ChannelFatal, match="Webhook"):
                await channel.wait_closed()
    assert len(fake.calls["getUpdates"]) == 1


@pytest.mark.parametrize(("text", "fields", "addressed", "cleaned"), [
    ("普通群聊", {}, False, "普通群聊"),
    ("@other_bot 帮忙", {"entities": [{"type": "mention", "offset": 0, "length": 10}]},
     False, "@other_bot 帮忙"),
    ("😀 @PION_TEST_BOT 帮忙",
     {"entities": [{"type": "mention", "offset": 3, "length": 14}]}, True, "😀  帮忙"),
    ("小助手 帮忙", {"entities": [
        {"type": "text_mention", "offset": 0, "length": 3, "user": {"id": 123456}},
    ]}, True, "小助手 帮忙"),
    ("继续", {"reply_to_message": {"from": {"id": 123456}}}, True, "继续"),
    ("继续", {"reply_to_message": {"from": {"id": 5}}}, False, "继续"),
    ("/help@pion_test_bot", {}, True, "/help"),
    ("/new@pion_test_bot", {}, True, "/new"),
    ("/no-such@pion_test_bot 参数", {}, True, "/no-such 参数"),
    ("/help@other_bot", {}, False, "/help@other_bot"),
    ("/help@pion_test_bot_extra", {}, False, "/help@pion_test_bot_extra"),
    ("@pion_test_bot", {
        "forward_origin": {"type": "user"},
        "entities": [{"type": "mention", "offset": 0, "length": 14}],
    }, False, ""),
])
async def test_group_message_addressed_cases(fake, make_channel, text, fields, addressed, cleaned):
    event_id = fake.push_text(-42, 7, text, chat_kind="supergroup", **fields)
    handler = RecordingHandler()
    async with make_channel() as channel:
        await channel.start(handler)
        await eventually(lambda: handler.messages)
    assert handler.messages == [
        InboundMessage("telegram", str(event_id), "-42", "group", Sender("7", "小明"),
                       cleaned, addressed=addressed, chat_title="测试群"),
    ]


async def test_ignores_edited_channel_and_bot_messages(webhook, fake):
    post, handler = webhook
    message = {"chat": {"id": 42, "type": "private"}, "from": {"id": 7}, "text": "忽略"}
    updates = [
        {"edited_message": message},
        {"channel_post": message},
        {"message": {**message, "chat": {"id": -42, "type": "channel"}}},
        {"message": {**message, "from": fake.bot}},
        {"message": {**message, "from": {"id": 8, "is_bot": True}}},
    ]
    for update_id, update in enumerate(updates, 1):
        assert (await post({"update_id": update_id, **update})).status_code == 200
    assert handler.messages == []
    assert handler.interactions == []


async def test_photo_document_voice_become_attachments(fake, make_channel):
    media = [
        {"caption": "@pion_test_bot 看图片", "caption_entities": [
            {"type": "mention", "offset": 0, "length": 14},
        ], "photo": [
            {"file_id": "huge", "width": 500, "height": 500, "file_size": 400},
            {"file_id": "tiny", "width": 50, "height": 50, "file_size": 80},
        ]},
        {"document": {"file_id": "doc", "file_name": "a.txt", "mime_type": "text/plain"}},
        {"document": {"file_id": "png", "file_name": "a.png", "mime_type": "image/png"}},
        {"voice": {"file_id": "voice", "mime_type": "audio/ogg"}},
        {"audio": {"file_id": "audio", "file_name": "a.mp3", "mime_type": "audio/mpeg"}},
        {"location": {"latitude": 0, "longitude": 0}},
    ]
    for fields in media:
        fake.push_text(-42, 7, "", chat_kind="group", **fields)
    handler = RecordingHandler()
    async with make_channel() as channel:
        await channel.start(handler)
        await eventually(lambda: len(handler.messages) == len(media))
    photo, document, image, voice, audio, other = handler.messages
    assert photo.addressed and photo.text == "看图片"
    assert photo.kind == "image" and photo.attachments[0].file_id == "huge"
    assert photo.attachments[0].size == 400
    assert document.kind == "file"
    assert document.attachments == (Attachment("file", "doc", "a.txt", "text/plain"),)
    assert image.kind == "image"
    assert image.attachments == (Attachment("image", "png", "a.png", "image/png"),)
    assert voice.kind == "voice" and voice.attachments[0].file_id == "voice"
    assert audio.kind == "voice"
    assert audio.attachments == (Attachment("voice", "audio", "a.mp3", "audio/mpeg"),)
    assert other.kind == "other" and other.attachments == ()


async def test_download_uses_get_file(fake, make_channel, tmp_path):
    fake.add_file("media", "documents/example.txt", b"contents")
    dest = tmp_path / "download"
    async with make_channel() as channel:
        await channel.download(Attachment("file", "media", "example.txt"), dest, max_bytes=20)
    assert fake.calls["getFile"] == [{"file_id": "media"}]
    assert fake.calls["download"] == ["documents/example.txt"]
    assert dest.read_bytes() == b"contents"


async def test_callback_query_becomes_interaction_and_answer(fake, make_channel):
    fake.push_callback(42, 7, 55, "p:123:yes")
    handler = RecordingHandler()
    async with make_channel() as channel:
        await channel.start(handler)
        await eventually(lambda: handler.interactions)
        await channel.answer_interaction(handler.interactions[0].interaction_id, "已确认")
    assert handler.interactions == [
        Interaction("telegram", "1", "42", "55", Sender("7", "小明"), "p:123:yes"),
    ]
    assert fake.calls["answerCallbackQuery"] == [{"callback_query_id": "1", "text": "已确认"}]


async def test_send_text_html_then_plain_fallback(fake, make_channel, clock):
    fake.fail_next("sendMessage", 400)
    text = "**你好** <&"
    async with make_channel() as channel:
        use_clock(channel, clock)
        await channel.send_text("42", text)
    assert fake.calls["sendMessage"] == [
        {"chat_id": "42", "text": "<b>你好</b> &lt;&amp;", "parse_mode": "HTML"},
        {"chat_id": "42", "text": text},
    ]


async def test_send_text_splits_long_message(fake, make_channel, clock):
    text = "甲" * 9000
    async with make_channel() as channel:
        use_clock(channel, clock)
        await channel.send_text("42", text)
    calls = fake.calls["sendMessage"]
    assert [len(call["text"]) for call in calls] == [4096, 4096, 808]
    assert "".join(call["text"] for call in calls) == text
    assert all(call["parse_mode"] == "HTML" for call in calls)


async def test_stream_sends_then_edits_and_finishes_with_html(fake, make_channel, clock):
    async with make_channel() as channel:
        use_clock(channel, clock)
        stream = await channel.start_stream("42")
        await stream.append("**你好**")
        await stream.append(" <")
        assert fake.calls["editMessageText"] == []
        clock.now += 1.5
        await stream.append("&")
        await stream.finish()
    assert fake.calls["sendMessage"] == [{"chat_id": "42", "text": "**你好**"}]
    assert fake.calls["editMessageText"] == [
        {"chat_id": "42", "message_id": 1, "text": "**你好** <&"},
        {"chat_id": "42", "message_id": 1, "text": "<b>你好</b> &lt;&amp;", "parse_mode": "HTML"},
    ]


async def test_stream_overflow_continues_in_new_message(fake, make_channel, clock):
    first = "**甲**" + "甲" * 3995
    async with make_channel() as channel:
        use_clock(channel, clock)
        stream = await channel.start_stream("42")
        await stream.append(first[:-1])
        await stream.append(first[-1:] + "**乙**")
        await stream.finish()
    assert [call["text"] for call in fake.calls["sendMessage"]] == [first[:-1], "**乙**"]
    assert [(call["message_id"], call["text"]) for call in fake.calls["editMessageText"]] == [
        (1, first), (1, "<b>甲</b>" + "甲" * 3995), (2, "<b>乙</b>"),
    ]


async def test_stream_finish_keeps_plain_if_html_is_rejected(fake, make_channel, clock):
    async with make_channel() as channel:
        use_clock(channel, clock)
        stream = await channel.start_stream("42")
        await stream.append("**你好**")
        fake.fail_next("editMessageText", 400)
        await stream.finish()
    assert fake.calls["editMessageText"][0]["parse_mode"] == "HTML"
    assert [message["text"] for message in fake.messages] == ["**你好**"]


async def test_send_buttons_keyboard_and_close(fake, make_channel, clock):
    async with make_channel() as channel:
        use_clock(channel, clock)
        message_id = await channel.send_buttons(
            "42", "批准？", [[Button("是", "yes"), Button("否", "no")], [Button("稍后", "later")]],
        )
        assert message_id == "1"
        assert fake.messages[0]["reply_markup"] == {"inline_keyboard": [
            [{"text": "是", "callback_data": "yes"}, {"text": "否", "callback_data": "no"}],
            [{"text": "稍后", "callback_data": "later"}],
        ]}
        await channel.close_buttons("42", message_id, "已关闭")
    assert fake.messages[0]["text"] == "已关闭"
    assert fake.messages[0].get("reply_markup", {}).get("inline_keyboard", []) == []


async def test_button_data_too_long_rejected(fake, make_channel):
    async with make_channel() as channel:
        with pytest.raises(ValueError, match="64"):
            await channel.send_buttons("42", "批准？", [[Button("是", "你" * 22)]])
    assert fake.calls["sendMessage"] == []


@pytest.mark.parametrize(("chat_id", "interval"), [("42", 1), ("-42", 3)])
async def test_writes_to_same_chat_are_spaced(fake, make_channel, clock, chat_id, interval):
    async with make_channel() as channel:
        use_clock(channel, clock)
        await asyncio.gather(
            channel.send_text(chat_id, "一"),
            channel.send_typing(chat_id),
            channel.send_text(chat_id, "二"),
        )
    assert clock.delays == [interval, interval]
    assert [call["text"] for call in fake.calls["sendMessage"]] == ["一", "二"]
    assert fake.calls["sendChatAction"] == [{"chat_id": chat_id, "action": "typing"}]


@pytest.fixture
def start_webhook(make_channel, monkeypatch):
    port = None
    start = web.TCPSite.start

    async def capture_port(site):
        nonlocal port
        await start(site)
        port = site._runner.addresses[0][1]

    monkeypatch.setattr(web.TCPSite, "start", capture_port)

    @asynccontextmanager
    async def start_server():
        handler = RecordingHandler()
        async with make_channel(
            mode="webhook", webhook_port=0, webhook_url="https://example.test/telegram/webhook",
        ) as channel:
            await channel.start(handler)
            async with httpx.AsyncClient(trust_env=False) as client:
                async def post(update, secret="secret"):
                    return await client.post(
                        f"http://127.0.0.1:{port}/telegram/webhook",
                        json=update, headers={"X-Telegram-Bot-Api-Secret-Token": secret},
                    )
                yield post, handler

    return start_server


@pytest.fixture
async def webhook(start_webhook):
    async with start_webhook() as running:
        yield running


def webhook_update(update_id):
    return {"update_id": update_id, "message": {
        "chat": {"id": 42, "type": "private"},
        "from": {"id": 7, "username": "alice", "is_bot": False},
        "text": "Webhook",
    }}


async def test_webhook_rejects_wrong_secret(webhook):
    post, handler = webhook
    assert (await post(webhook_update(3), "wrong")).status_code == 403
    assert handler.messages == []


async def test_webhook_delivers_update(webhook, fake):
    post, handler = webhook
    for update_id in (3, 2, 3):
        assert (await post(webhook_update(update_id))).status_code == 200
    assert handler.messages == [
        InboundMessage("telegram", str(update_id), "42", "dm", Sender("7", "alice"), "Webhook")
        for update_id in (3, 2)
    ]
    assert fake.webhook == {
        "url": "https://example.test/telegram/webhook", "secret_token": "secret",
    }
    assert fake.calls["getUpdates"] == []


async def test_start_poll_deletes_webhook(fake, make_channel):
    fake.webhook = {"url": "https://example.test/hook"}
    fake.push_text(42, 7, "轮询")
    handler = RecordingHandler()
    async with make_channel() as channel:
        await channel.start(handler)
        await eventually(lambda: handler.messages)
    assert fake.webhook is None
    assert len(fake.calls["deleteWebhook"]) == 1
    assert [message.text for message in handler.messages] == ["轮询"]


async def test_factory_disabled_returns_none_and_missing_token_errors(home, fake):
    disabled = Config({}, None, None)
    assert factory(home, disabled, {}) is None
    enabled = replace(disabled, telegram=TelegramChannelConfig(enabled=True, api_base=fake.api_base))
    with pytest.raises(UserFacingError, match="^Telegram 渠道缺少 TELEGRAM_BOT_TOKEN，请运行 pion-agent setup$"):
        build_channels(home, enabled, {})
    channels = build_channels(home, enabled, {"TELEGRAM_BOT_TOKEN": fake.token})
    assert len(channels) == 1
    try:
        assert isinstance(channels[0], TelegramChannel)
        assert await channels[0].check() == "已连接 @pion_test_bot"
    finally:
        await channels[0].stop()
    webhook_config = replace(enabled, telegram=replace(enabled.telegram, mode="webhook"))
    with pytest.raises(
        UserFacingError, match="^Telegram 渠道缺少 TELEGRAM_WEBHOOK_SECRET，请运行 pion-agent setup$",
    ):
        factory(home, webhook_config, {"TELEGRAM_BOT_TOKEN": fake.token})


async def test_set_commands_and_upload_dispatch(fake, make_channel, tmp_path, clock):
    # 假服务沿用 aiohttp 的 1 MiB 默认上限，此处测试实际的大文件上传。
    fake._runner.app._client_max_size = 12 * 1024 * 1024
    small = tmp_path / "small.png"
    small.write_bytes(b"small")
    large = tmp_path / "large.png"
    with large.open("wb") as file:
        file.truncate(10 * 1024 * 1024 + 1)
    async with make_channel() as channel:
        use_clock(channel, clock)
        await channel.set_commands([Command("help", "帮助")])
        await channel.send_image("42", small, "小图")
        await channel.send_image("42", large)
        await channel.send_file("42", small, "文件")
    assert fake.commands == [{"command": "help", "description": "帮助"}]
    assert fake.calls["sendPhoto"][0]["photo"] == ("small.png", b"small")
    assert fake.calls["sendPhoto"][0]["caption"] == "小图"
    documents = fake.calls["sendDocument"]
    assert [call["document"][0] for call in documents] == ["large.png", "small.png"]
    assert len(documents[0]["document"][1]) == 10 * 1024 * 1024 + 1
    assert documents[1]["caption"] == "文件"


async def test_non_parse_send_error_is_propagated_once(fake, make_channel):
    fake.fail_next("sendMessage", 400, "Bad Request: chat not found")
    async with make_channel() as channel:
        with pytest.raises(TelegramError, match="400"):
            await channel.send_text("42", "原文")
    assert len(fake.calls["sendMessage"]) == 1


async def test_webhook_replay_after_restart(start_webhook):
    async with start_webhook() as (post, handler):
        assert (await post(webhook_update(2))).status_code == 200
        assert [msg.event_id for msg in handler.messages] == ["2"]
    async with start_webhook() as (post, handler):
        assert (await post(webhook_update(2))).status_code == 200
        assert (await post(webhook_update(1))).status_code == 200
        assert [msg.event_id for msg in handler.messages] == ["1"]


async def test_poll_commits_offset_only_after_whole_batch(fake, make_channel, home):
    release = asyncio.Event()
    handling_second = asyncio.Event()

    class BlockingHandler(RecordingHandler):
        async def on_message(self, message):
            if message.text == "第二条":
                handling_second.set()
                await release.wait()
            await super().on_message(message)

    fake.push_text(42, 7, "第一条")
    fake.push_text(42, 7, "第二条")
    state = home.platform_dir("telegram") / "state.json"
    handler = BlockingHandler()
    async with make_channel() as channel:
        await channel.start(handler)
        async with asyncio.timeout(3):
            await handling_second.wait()
        assert [message.text for message in handler.messages] == ["第一条"]
        assert not state.exists()
        release.set()
        await eventually(state.exists)
    assert json.loads(state.read_text())["offset"] == 3
    assert [message.text for message in handler.messages] == ["第一条", "第二条"]


async def test_unsupported_media_with_caption_remains_other(fake, make_channel):
    fake.push_text(42, 7, "", caption="视频", video={"file_id": "video"})
    fake.push_text(
        42, 7, "", caption="动画", animation={"file_id": "animation"},
        document={"file_id": "animation", "file_name": "animation.mp4"},
    )
    handler = RecordingHandler()
    async with make_channel() as channel:
        await channel.start(handler)
        await eventually(lambda: len(handler.messages) == 2)
    assert [(message.kind, message.text, message.attachments) for message in handler.messages] == [
        ("other", "视频", ()), ("other", "动画", ()),
    ]


async def test_poll_accepts_new_update_ids_after_extended_inactivity(fake, make_channel, home):
    state = home.platform_dir("telegram") / "state.json"
    state.write_text(json.dumps({
        "bot_id": fake.bot["id"], "offset": 500, "offset_at": time.time() - 8 * 86400,
    }))
    fake.push_text(42, 7, "新一轮更新编号")
    handler = RecordingHandler()
    async with make_channel() as channel:
        await channel.start(handler)
        await eventually(lambda: handler.messages)
    assert "offset" not in fake.calls["getUpdates"][0]
    assert [message.event_id for message in handler.messages] == ["1"]
    assert json.loads(state.read_text())["offset"] == 2


async def test_health_reports_last_receive_failure(fake, make_channel):
    handler = RecordingHandler()
    fake.fail_next("getUpdates", 500, f"{fake.api_base}/bot{fake.token}/getUpdates")
    async with make_channel() as channel:
        await channel.start(handler)
        await eventually(lambda: channel.health() is not None)
        assert "Telegram" in channel.health()
        assert fake.token not in channel.health() and fake.api_base not in channel.health()
        fake.push_text(42, 7, "恢复")
        await eventually(lambda: bool(handler.messages))
        assert channel.health() is None


@pytest.mark.parametrize(
    ("suffix", "method", "field"),
    [(".ogg", "sendVoice", "voice"), (".opus", "sendVoice", "voice"),
     (".mp3", "sendAudio", "audio")],
)
async def test_send_voice_uploads_with_caption(fake, make_channel, tmp_path, suffix, method, field):
    path = tmp_path / f"message{suffix}"
    path.write_bytes(b"voice")
    async with make_channel() as channel:
        await channel.send_voice("42", path, "语音说明")
    assert fake.calls[method] == [{"chat_id": "42", field: (path.name, b"voice"), "caption": "语音说明"}]
    assert fake.calls["sendDocument"] == []


async def test_send_voice_above_50_mib_sends_explanation(fake, make_channel, tmp_path):
    path = tmp_path / "large.ogg"
    with path.open("wb") as file:
        file.truncate(50 * 1024 * 1024 + 1)
    async with make_channel() as channel:
        await channel.send_voice("42", path, "语音说明")
    assert fake.calls["sendVoice"] == []
    assert fake.calls["sendAudio"] == []
    assert fake.calls["sendDocument"] == []
    message, = fake.calls["sendMessage"]
    assert message["chat_id"] == "42"
    assert "50" in message["text"]
    assert "语音说明" in message["text"]
