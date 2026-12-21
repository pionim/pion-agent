import asyncio
import hashlib
import json
import logging
import sys
from base64 import b64encode
from dataclasses import replace

import httpx
import pytest
from fakes.feishu_server import FakeFeishu

from pion_agent.channels.base import Attachment, Button, Interaction, Sender
from pion_agent.channels.feishu import factory
from pion_agent.channels.feishu.cards import MAX_CARD_CHARS
from pion_agent.channels.feishu.channel import FeishuChannel
from pion_agent.channels.feishu.client import FeishuClient, FeishuError
from pion_agent.channels.feishu.source import (
    FeishuEvent,
    WebhookSource,
    WebsocketSource,
)
from pion_agent.channels.registry import registered_names
from pion_agent.config import Config, FeishuChannelConfig
from pion_agent.errors import UserFacingError


class FakeSource:
    async def start(self, on_event):
        self.emit = on_event

    async def stop(self):
        self.emit = None


class Handler:
    def __init__(self):
        self.messages = []
        self.interactions = []

    async def on_message(self, message):
        self.messages.append(message)

    async def on_interaction(self, interaction):
        self.interactions.append(interaction)


@pytest.fixture
async def connected(home):
    async with FakeFeishu() as server:
        config = FeishuChannelConfig(enabled=True, api_base=server.base_url)
        client = FeishuClient(server.app_id, server.app_secret, base_url=config.base_url)
        source = FakeSource()
        channel = FeishuChannel(home, config, client, source)
        handler = Handler()
        try:
            await channel.start(handler)
            yield channel, source, handler, server
        finally:
            await channel.stop()
        assert source.emit is None


def message_event(*, group=False, kind="text", content=None, mention=None, sender="user"):
    return FeishuEvent("delivery", "im.message.receive_v1", {
        "sender": {"sender_id": {"open_id": "ou_123456"}, "sender_type": sender},
        "message": {
            "message_id": "om_original", "chat_id": "oc_chat",
            "chat_type": "group" if group else "p2p", "message_type": kind,
            "content": json.dumps(content or {"text": "你好"}),
            "mentions": [{"key": "@_user_1", "id": {"open_id": mention}, "name": "小明"}]
            if mention else [],
        },
    })


async def test_p2p_text_becomes_inbound_dm(connected):
    channel, source, handler, server = connected
    assert len(server.calls["bot_info"]) == 1
    assert await channel.check() == "已连接 测试机器人"
    await source.emit(message_event())
    [message] = handler.messages
    assert (message.channel, message.event_id, message.chat_id, message.chat_kind) == (
        "feishu", "om_original", "oc_chat", "dm",
    )
    assert message.sender == Sender("ou_123456", "123456")
    assert (message.kind, message.text, message.addressed) == ("text", "你好", True)


async def test_group_at_bot_is_addressed_and_mention_stripped(connected):
    _, source, handler, _ = connected
    await source.emit(message_event(group=True, content={"text": "@_user_1 你好"}, mention="ou_bot"))
    [message] = handler.messages
    assert (message.chat_kind, message.addressed, message.text) == ("group", True, "你好")


async def test_group_without_at_is_not_addressed(connected):
    _, source, handler, _ = connected
    await source.emit(message_event(group=True, content={"text": "ou_bot 你好"}))
    [message] = handler.messages
    assert (message.chat_kind, message.addressed, message.text) == ("group", False, "ou_bot 你好")


async def test_group_at_other_user_not_addressed(connected):
    _, source, handler, _ = connected
    await source.emit(message_event(group=True, content={"text": "@_user_1 你好"}, mention="ou_other"))
    [message] = handler.messages
    assert (message.addressed, message.text) == (False, "@小明 你好")


@pytest.mark.parametrize("sender", ["app", "bot", "anonymous"])
async def test_message_from_bot_ignored(connected, sender):
    _, source, handler, _ = connected
    await source.emit(message_event(sender=sender))
    assert handler.messages == []


async def test_redelivered_event_has_same_event_id(connected):
    _, source, handler, _ = connected
    event = message_event()
    await source.emit(event)
    await source.emit(replace(event, event_id="another-delivery"))
    assert [message.event_id for message in handler.messages] == ["om_original", "om_original"]


@pytest.mark.parametrize(("msg_type", "content", "kind", "key", "name", "text"), [
    ("post", {"content": [[{"tag": "text", "text": "图"}, {"tag": "img", "image_key": "img_post"}]]},
     "image", "img_post", "img_post", "图"),
    ("image", {"image_key": "img_direct"}, "image", "img_direct", "img_direct", ""),
    ("file", {"file_key": "file_pdf", "file_name": "报告.pdf"}, "file", "file_pdf", "报告.pdf", ""),
    ("audio", {"file_key": "file_audio"}, "voice", "file_audio", "file_audio", ""),
])
async def test_post_image_file_audio_attachments(connected, msg_type, content, kind, key, name, text):
    _, source, handler, _ = connected
    await source.emit(message_event(kind=msg_type, content=content))
    [message] = handler.messages
    assert message.text == text
    assert message.kind == ("text" if msg_type == "post" else kind)
    assert message.attachments == (Attachment(kind, f"om_original:{key}", name),)


@pytest.mark.parametrize(("kind", "resource_type"), [("voice", "file"), ("image", "image")])
async def test_download_splits_file_id(connected, tmp_path, kind, resource_type):
    channel, _, _, server = connected
    server.resources["om_original", "key", resource_type] = b"resource"
    dest = tmp_path / "download"
    await channel.download(Attachment(kind, "om_original:key", "name"), dest, max_bytes=8)
    assert dest.read_bytes() == b"resource"
    assert server.calls["download_resource"] == [("om_original", "key", resource_type)]


def card_event(token="callback-token"):
    return FeishuEvent("event-id", "card.action.trigger", {
        "operator": {"open_id": "ou_123456"},
        "token": token,
        "action": {"value": {"data": "p:prompt:yes"}},
        "context": {"open_chat_id": "oc_chat", "open_message_id": "om_card"},
    })


@pytest.mark.parametrize("token", ["callback-token", ""])
async def test_card_action_becomes_interaction_and_toast_answer(connected, token):
    channel, source, handler, _ = connected
    expected = Interaction(
        "feishu", token or "event-id", "oc_chat", "om_card",
        Sender("ou_123456", "123456"), "p:prompt:yes",
    )

    dispatched = asyncio.Event()

    async def receive(interaction):
        await Handler.on_interaction(handler, interaction)
        dispatched.set()

    handler.on_interaction = receive
    async with asyncio.TaskGroup() as tasks:
        response = tasks.create_task(source.emit(card_event(token)))
        await asyncio.wait_for(dispatched.wait(), 1)
        assert handler.interactions == [expected]
        assert not response.done()
        await channel.answer_interaction(expected.interaction_id, "已批准")
    assert response.result() == {"toast": {"type": "info", "content": "已批准"}}


async def test_card_action_unanswered_returns_empty_within_deadline(connected):
    _, source, handler, _ = connected
    async with asyncio.timeout(2.8):
        assert await source.emit(card_event()) == {}
    assert [item.interaction_id for item in handler.interactions] == ["callback-token"]


def content_of(message):
    return json.loads(message["body"]["content"])


async def test_send_text_card_and_plain_fallback(connected):
    channel, _, _, server = connected
    await channel.send_text("oc_chat", "**你好**")
    server.script_error("send_message", 230099, status=400)
    await channel.send_text("oc_chat", "<&未闭合**")
    card, plain = server.messages
    assert card["msg_type"] == "interactive"
    assert content_of(card)["elements"] == [{"tag": "markdown", "content": "**你好**"}]
    assert plain["msg_type"] == "text"
    assert content_of(plain) == {"text": "<&未闭合**"}
    assert [call["msg_type"] for call in server.calls["send_message"]] == [
        "interactive", "interactive", "text",
    ]
    server.script_error("send_message", 230028, status=400)
    with pytest.raises(FeishuError, match="230028"):
        await channel.send_text("oc_chat", "内容")
    assert len(server.calls["send_message"]) == 4


async def test_send_long_text_multiple_cards(connected):
    channel, _, _, server = connected
    text = "长" * MAX_CARD_CHARS + "续"
    await channel.send_text("oc_chat", text)
    assert [item["msg_type"] for item in server.messages] == ["interactive", "interactive"]
    assert [content_of(item)["elements"][0]["content"] for item in server.messages] == [
        text[:-1], "续",
    ]


async def test_stream_sends_card_then_updates(connected):
    channel, _, _, server = connected
    stream = await channel.start_stream("oc_chat")
    await stream.append("开头")
    await stream.append("结尾")
    assert server.updates == []
    await stream.finish()
    [sent] = server.messages
    assert sent["msg_type"] == "interactive"
    assert content_of(sent)["elements"][0]["content"] == "开头"
    [(message_id, card)] = server.updates
    assert message_id == sent["message_id"]
    assert card["elements"][0]["content"] == "开头结尾"


async def test_send_buttons_and_close(connected):
    channel, _, _, server = connected
    message_id = await channel.send_buttons("oc_chat", "批准？", [[Button("是", "p:id:yes")]])
    [sent] = server.messages
    assert sent["msg_type"] == "interactive"
    assert message_id == sent["message_id"]
    [button] = content_of(sent)["elements"][1]["actions"]
    assert button["text"]["content"] == "是"
    assert button["value"] == {"data": "p:id:yes"}
    await channel.close_buttons("oc_chat", message_id, "已批准")
    assert server.updates == [(message_id, {
        "config": {"update_multi": True}, "elements": [{"tag": "markdown", "content": "已批准"}],
    })]


async def test_send_image_and_file_upload_then_send(connected, tmp_path):
    channel, _, _, server = connected
    path = tmp_path / "example.png"
    path.write_bytes(b"example")
    await channel.send_image("oc_chat", path, "图片说明")
    await channel.send_file("oc_chat", path, "文件说明")
    assert server.uploads == [
        {"image_type": "message", "image": b"example"},
        {"file_type": "stream", "file_name": "example.png", "file": b"example"},
    ]
    image, image_caption, file, file_caption = server.messages
    assert (image["msg_type"], content_of(image)) == ("image", {"image_key": "image_key_1"})
    assert (file["msg_type"], content_of(file)) == ("file", {"file_key": "file_key_2"})
    assert [content_of(item)["elements"][0]["content"] for item in (image_caption, file_caption)] == [
        "图片说明", "文件说明",
    ]


def envelope(event=None, *, token="verified"):
    event = event or message_event()
    return {
        "schema": "2.0",
        "header": {"event_id": event.event_id, "event_type": event.type, "token": token},
        "event": event.body,
    }


@pytest.fixture
async def webhook():
    sources = []

    async def start(handler, *, encrypt_key=""):
        source = WebhookSource(
            "127.0.0.1", 0, "/events", verification_token="verified", encrypt_key=encrypt_key,
        )
        await source.start(handler)
        sources.append(source)
        return f"http://127.0.0.1:{source._runner.addresses[0][1]}/events"

    async with httpx.AsyncClient(trust_env=False) as client:
        try:
            yield start, client
        finally:
            for source in sources:
                await source.stop()


async def test_webhook_url_verification(webhook):
    start, client = webhook
    received = []

    async def dispatch(event):
        received.append(event)

    url = await start(dispatch)
    response = await client.post(
        url, json={"type": "url_verification", "token": "verified", "challenge": "abc"},
    )
    assert response.status_code == 200
    assert response.json() == {"challenge": "abc"}
    assert received == []


async def test_webhook_wrong_token_403(webhook):
    start, client = webhook
    received = []

    async def dispatch(event):
        received.append(event)

    url = await start(dispatch)
    response = await client.post(url, json=envelope(token="wrong"))
    assert response.status_code == 403
    assert received == []


async def test_webhook_message_acked_before_processing(webhook):
    start, client = webhook
    started = asyncio.Event()
    finished = asyncio.Event()

    async def dispatch(event):
        assert event == message_event()
        started.set()
        await asyncio.sleep(5)
        finished.set()

    url = await start(dispatch)
    async with asyncio.timeout(1):
        response = await client.post(url, json=envelope())
        await started.wait()
    assert response.status_code == 200
    assert not finished.is_set()


def signed_request(raw, key):
    timestamp, nonce = "1740000000", "nonce"
    return {
        "X-Lark-Request-Timestamp": timestamp,
        "X-Lark-Request-Nonce": nonce,
        "X-Lark-Signature": hashlib.sha256((timestamp + nonce + key).encode() + raw).hexdigest(),
    }


async def test_webhook_encrypted_event_roundtrip(webhook):
    aes = pytest.importorskip("Crypto.Cipher.AES")
    from Crypto.Util.Padding import pad

    start, client = webhook
    received = asyncio.Queue()

    async def dispatch(event):
        await received.put(event)

    key = "encrypt-key"
    url = await start(dispatch, encrypt_key=key)
    def encrypt(payload):
        iv = bytes(range(16))
        cipher = aes.new(hashlib.sha256(key.encode()).digest(), aes.MODE_CBC, iv)
        ciphertext = cipher.encrypt(pad(json.dumps(payload).encode(), aes.block_size))
        return json.dumps({"encrypt": b64encode(iv + ciphertext).decode()}).encode()

    raw = encrypt(envelope())
    response = await client.post(url, content=raw, headers=signed_request(raw, key))
    assert response.status_code == 200
    assert await asyncio.wait_for(received.get(), 1) == message_event()

    unsigned_event = await client.post(url, content=raw)
    assert unsigned_event.status_code == 403
    assert received.empty()

    challenge = encrypt({"type": "url_verification", "token": "verified", "challenge": "probe"})
    challenge_response = await client.post(url, content=challenge)
    assert challenge_response.status_code == 200
    assert challenge_response.json() == {"challenge": "probe"}
    assert received.empty()


async def test_webhook_bad_signature_403(webhook):
    start, client = webhook
    received = []

    async def dispatch(event):
        received.append(event)

    url = await start(dispatch, encrypt_key="encrypt-key")
    raw = json.dumps(envelope()).encode()
    response = await client.post(url, content=raw, headers=signed_request(raw, "wrong"))
    assert response.status_code == 403
    assert received == []


async def test_webhook_card_action_returns_dispatch_response(webhook):
    start, client = webhook

    async def dispatch(event):
        assert event == card_event()
        return {"toast": {"type": "info", "content": "收到"}}

    url = await start(dispatch)
    response = await client.post(url, json=envelope(card_event()))
    assert response.status_code == 200
    assert response.json() == {"toast": {"type": "info", "content": "收到"}}


async def test_websocket_source_without_sdk_gives_install_hint(monkeypatch):
    monkeypatch.setitem(sys.modules, "lark_oapi", None)
    source = WebsocketSource("app", "secret", domain="http://127.0.0.1")

    async def dispatch(event):
        pytest.fail(f"意外收到事件 {event.type}")

    with pytest.raises(UserFacingError, match=r"pip install 'pion-agent\[feishu\]'"):
        await source.start(dispatch)
    await source.stop()


async def test_factory_disabled_none_and_missing_credentials(home):
    config = Config(providers={}, chat=None, fallback=None)
    assert "feishu" in registered_names()
    assert factory(home, config, {}) is None
    enabled = replace(config, feishu=FeishuChannelConfig(enabled=True, domain="lark"))
    with pytest.raises(UserFacingError, match="FEISHU_APP_ID"):
        factory(home, enabled, {})
    credentials = {"FEISHU_APP_ID": "app", "FEISHU_APP_SECRET": "secret"}
    with pytest.raises(UserFacingError, match="FEISHU_APP_SECRET"):
        factory(home, enabled, {"FEISHU_APP_ID": "app"})
    webhook_config = replace(enabled, feishu=replace(enabled.feishu, mode="webhook"))
    with pytest.raises(UserFacingError, match="FEISHU_VERIFICATION_TOKEN"):
        factory(home, webhook_config, credentials)
    channel = factory(home, enabled, credentials)
    try:
        assert channel.name == "feishu" and channel.supports_buttons
        assert isinstance(channel._source, WebsocketSource)
    finally:
        await channel.stop()
    channel = factory(home, webhook_config, {**credentials, "FEISHU_VERIFICATION_TOKEN": "token"})
    try:
        assert isinstance(channel._source, WebhookSource)
    finally:
        await channel.stop()


async def test_websocket_source_dispatches_on_main_loop_and_joins_worker(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    main_loop = asyncio.get_running_loop()
    received = asyncio.Queue()
    acks = asyncio.Queue()
    state = {}
    def unexpected_post(*args, **kwargs):
        pytest.fail("假 SDK 不应发起 HTTP 请求")

    sdk = SimpleNamespace(
        loop=main_loop,
        logger=logging.getLogger("test-feishu-sdk"),
        requests=SimpleNamespace(Session=lambda: nullcontext(SimpleNamespace(post=unexpected_post))),
    )

    class DispatcherBuilder:
        def register_p2_im_message_receive_v1(self, callback):
            self.message = callback
            return self

        def register_p2_card_action_trigger(self, callback):
            self.card = callback
            return self

        def build(self):
            return self

    class Client:
        def __init__(self, app_id, app_secret, *, domain, event_handler, log_level):
            # SDK 的构造函数会把缓存定时任务加入当前线程的事件循环。
            state["cache_task"] = asyncio.get_event_loop().create_task(asyncio.sleep(3600))
            self.handler = event_handler

        def start(self):
            async def run():
                self.handler.message(envelope())
                response = self.handler.card(envelope(card_event()))
                main_loop.call_soon_threadsafe(acks.put_nowait, response)
                await asyncio.Future()

            sdk.loop.run_until_complete(run())

        async def _disconnect(self):
            state["disconnected"] = asyncio.get_running_loop()

    ws = SimpleNamespace(Client=Client, client=sdk)
    lark = SimpleNamespace(
        ws=ws,
        EventDispatcherHandler=SimpleNamespace(builder=lambda *_: DispatcherBuilder()),
        LogLevel=SimpleNamespace(CRITICAL=50),
        JSON=SimpleNamespace(marshal=json.dumps),
    )
    modules = {
        "lark_oapi": lark,
        "lark_oapi.ws": ws,
        "lark_oapi.event.callback.model.p2_card_action_trigger": SimpleNamespace(
            P2CardActionTriggerResponse=dict,
        ),
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)

    async def dispatch(event):
        assert asyncio.get_running_loop() is main_loop
        await received.put(event)
        if event.type == "card.action.trigger":
            return {"toast": {"type": "info", "content": "收到"}}
        return None

    source = WebsocketSource("app", "secret", domain="http://127.0.0.1")
    try:
        async with asyncio.timeout(2):
            await source.start(dispatch)
            worker = source._thread
            assert await received.get() == message_event()
            assert await received.get() == card_event()
            assert await acks.get() == {"toast": {"type": "info", "content": "收到"}}
    finally:
        await source.stop()
    assert not worker.is_alive()
    assert state["cache_task"].cancelled()
    assert state["disconnected"] is state["cache_task"].get_loop()
    assert state["disconnected"].is_closed()
    assert sdk.loop is main_loop


async def test_health_reports_last_receive_failure(home):
    # 通过 SDK 适配层发出真实 HTTP 请求，用线程闸门停在两次端点发现之间。
    from threading import Event
    from types import SimpleNamespace

    from aiohttp import web

    retry = Event()
    finished = Event()
    attempted = asyncio.Event()
    recovered = asyncio.Event()
    main_loop = asyncio.get_running_loop()
    secret = "test-app-secret"
    requests_seen = []

    async def discover(request):
        requests_seen.append(await request.json())
        status = 500 if len(requests_seen) == 1 else 200
        return web.json_response({"code": int(status != 200), "msg": secret}, status=status)

    app = web.Application()
    app.router.add_post("/callback/ws/endpoint", discover)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    base_url = f"http://127.0.0.1:{runner.addresses[0][1]}"
    source = WebsocketSource("app", secret, domain=base_url)
    client = FeishuClient("app", secret, base_url=base_url)
    channel = FeishuChannel(home, FeishuChannelConfig(), client, source)

    class Session(httpx.Client):
        trust_env = False

        def post(self, url, *, timeout, **kwargs):
            return super().post(url, timeout=httpx.Timeout(timeout[1], connect=timeout[0]), **kwargs)

    sdk = SimpleNamespace(
        loop=main_loop, requests=SimpleNamespace(Session=lambda: Session(trust_env=False)),
    )

    class SDKClient:
        async def _connect(self):
            url = f"{base_url}/callback/ws/endpoint"
            payload = {"AppID": "app", "AppSecret": secret}
            sdk.requests.post(url, json=payload).raise_for_status()

        def start(self):
            with pytest.raises(httpx.HTTPStatusError) as rejected:
                sdk.loop.run_until_complete(self._connect())
            assert rejected.value.response.status_code == 500
            main_loop.call_soon_threadsafe(attempted.set)
            assert retry.wait(3)
            sdk.loop.run_until_complete(self._connect())
            main_loop.call_soon_threadsafe(recovered.set)
            assert finished.wait(3)

        async def _disconnect(self):
            pass

    def mark_ready(ok):
        pass

    worker = asyncio.create_task(asyncio.to_thread(
        source._run_client, sdk, source._client_class(SDKClient), mark_ready,
    ))
    try:
        async with asyncio.timeout(3):
            await attempted.wait()
            detail = channel.health()
            assert detail and "飞书" in detail
            assert secret not in detail and base_url not in detail
            retry.set()
            await recovered.wait()
            assert channel.health() is None
            assert len(requests_seen) == 2
    finally:
        retry.set()
        finished.set()
        try:
            await worker
        finally:
            await channel.stop()
            await runner.cleanup()


@pytest.mark.parametrize(
    ("suffix", "file_type", "msg_type"),
    [(".ogg", "opus", "audio"), (".opus", "opus", "audio"), (".mp3", "stream", "file")],
)
async def test_send_voice_upload_type_and_message(connected, tmp_path, suffix, file_type, msg_type):
    channel, _, _, server = connected
    path = tmp_path / f"message{suffix}"
    path.write_bytes(b"voice")
    await channel.send_voice("oc_chat", path, "语音说明")
    assert server.uploads == [{"file_type": file_type, "file_name": path.name, "file": b"voice"}]
    message, caption = server.messages
    assert message["chat_id"] == "oc_chat"
    assert (message["msg_type"], content_of(message)) == (msg_type, {"file_key": "file_key_1"})
    assert content_of(caption)["elements"][0]["content"] == "语音说明"
