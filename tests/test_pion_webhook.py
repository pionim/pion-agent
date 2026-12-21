import asyncio
import hmac
import json
import time
from contextlib import closing, suppress

import httpx
import pytest
from fakes.model_server import FakeModelServer, reply
from fakes.pion_server import FakePionServer
from test_pion_channel import Recorder

from pion_agent.agent import Agent
from pion_agent.channels.base import InboundMessage, Sender
from pion_agent.channels.pion import factory
from pion_agent.config import (
    Config,
    ModelInfo,
    PionChannelConfig,
    ProviderConfig,
    ResolvedModel,
)
from pion_agent.errors import UserFacingError
from pion_agent.gateway import Gateway
from pion_agent.identity import Identity
from pion_agent.llm import ChatModel
from pion_agent.store import Store

SECRET = "test-webhook-secret"
PATH = "/test/webhook"


@pytest.fixture
async def srv():
    async with FakePionServer() as server:
        yield server


@pytest.fixture
def config():
    return Config({}, None, None, pion=PionChannelConfig(
        enabled=True, mode="webhook", webhook_port=0, webhook_path=PATH,
    ))


def secrets(srv):
    return {"PION_API_ROOT": srv.api_root, "PION_BOT_TOKEN": srv.token}


@pytest.fixture
async def channel(home, config, srv):
    channel = factory(home, config, {**secrets(srv), "PION_WEBHOOK_SECRET": SECRET})
    try:
        yield channel
    finally:
        await channel.stop()


@pytest.fixture
async def recorder(channel):
    handler = Recorder()
    await channel.start(handler)
    return handler


def envelope(srv):
    return {
        "schema": "1", "event_id": "evt_webhook", "seq": 7,
        "event_type": "message.created", "bot_id": srv.bot_id,
        "event": {"message": {
            "chat": {"id": "c", "type": "private"},
            "from": {"id": "u", "first_name": "小明", "is_bot": False},
            "content": {"type": "text", "text": "你好"},
        }},
    }


async def post(channel, payload, *, age=0, bad_signature=False, brands=("legacy",), overrides=None):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    timestamp = str(int(time.time()) - age)
    signature = hmac.new(SECRET.encode(), b"v1:" + timestamp.encode() + b":" + body, "sha256")
    headers = {"Content-Type": "application/json"}
    for brand in brands:
        if brand == "legacy":
            timestamp_header, signature_header, event_header = (
                "X-Beacon-Timestamp", "X-Beacon-Signature", "X-Beacon-Event-Id",
            )
        else:
            timestamp_header, signature_header, event_header = (
                "X-Pion-Timestamp", "X-Pion-Signature", "X-Pion-Event-Id",
            )
        headers[timestamp_header] = timestamp
        headers[signature_header] = "v1=" + (
            "0" * 64 if bad_signature else signature.hexdigest()
        )
        if isinstance(payload, dict) and "event_id" in payload:
            headers[event_header] = payload["event_id"]
    headers.update(overrides or {})
    headers = {name: value for name, value in headers.items() if value is not None}
    async with httpx.AsyncClient(trust_env=False) as http:
        return await http.post(
            f"http://127.0.0.1:{channel._webhook.port}{PATH}", content=body, headers=headers,
        )


@pytest.mark.parametrize("brands", [("Pion",), ("legacy",), ("Pion", "legacy")])
@pytest.mark.parametrize("has_event_id", [True, False])
async def test_valid_signature_delivers_event(channel, recorder, srv, has_event_id, brands):
    event = envelope(srv)
    if not has_event_id:
        del event["event_id"]
    response = await post(channel, event, brands=brands)
    assert response.status_code == 200
    event_id = "evt_webhook" if has_event_id else f"{srv.bot_id}:7"
    assert recorder.messages == [
        InboundMessage("pion", event_id, "c", "dm", Sender("u", "小明"), "你好", "text"),
    ]


async def test_bad_signature_is_401_and_not_delivered(channel, recorder, srv):
    assert (await post(channel, envelope(srv), bad_signature=True)).status_code == 401
    assert recorder.messages == []


@pytest.mark.parametrize("overrides", [
    {"X-Pion-Signature": "v1=" + "0" * 64},
    {"X-Pion-Signature": None},
    {"X-Pion-Timestamp": None},
    {"X-Pion-Timestamp": ""},
    {"X-Pion-Signature": ""},
])
async def test_invalid_pion_headers_do_not_fall_back(channel, recorder, srv, overrides):
    response = await post(channel, envelope(srv), brands=("Pion", "legacy"), overrides=overrides)
    assert response.status_code == 401
    assert recorder.messages == []


async def test_stale_timestamp_is_rejected(channel, recorder, srv):
    assert (await post(channel, envelope(srv), age=301)).status_code == 401
    assert recorder.messages == []
    assert (await post(channel, envelope(srv), age=290)).status_code == 200
    assert [message.event_id for message in recorder.messages] == ["evt_webhook"]


@pytest.mark.parametrize("brand", ["Pion", "legacy"])
async def test_url_verification_echoes_challenge(channel, recorder, brand):
    payload = {"schema": "1", "event_type": "url_verification", "challenge": "原样 + /"}
    response = await post(channel, payload, brands=(brand,))
    assert response.status_code == 200
    assert response.json() == {"challenge": payload["challenge"]}
    assert recorder.messages == []


@pytest.mark.parametrize("body", [b"{", b"\xff", b"[]", b'{"number":NaN}'])
async def test_malformed_body_is_400(channel, recorder, body):
    assert (await post(channel, body)).status_code == 400
    assert recorder.messages == []


async def test_duplicate_delivery_is_processed_once(channel, home, config, srv):
    async with FakeModelServer() as model_server:
        model_server.script(reply("只处理一次"), reply("重复处理"))
        info = ModelInfo()
        provider = ProviderConfig("假服务", model_server.base_url, "TEST_KEY", {"模型": info})
        model = ChatModel([ResolvedModel(provider, "模型", info, "test-key")])
        try:
            with closing(Store(home.state_db)) as store:
                identity = Identity(home.pairing_dir, {"pion": ["u"]})
                agent = Agent(home, config, store, model)
                gateway = Gateway(home, config, store, identity, agent, [channel])
                await gateway.start()
                try:
                    event = envelope(srv)
                    assert (await post(channel, event)).status_code == 200
                    await gateway.wait_idle()
                    assert (await post(channel, event)).status_code == 200
                    await gateway.wait_idle()
                    assert len(model_server.requests) == 1
                    assert [(message["text"], message["finished"]) for message in srv.messages] == [
                        ("只处理一次", True),
                    ]
                finally:
                    await gateway.stop()
        finally:
            await model.aclose()


async def test_webhook_mode_does_not_poll(channel, recorder, srv):
    assert (await post(channel, envelope(srv))).status_code == 200
    assert len(recorder.messages) == 1
    assert srv.calls["events.poll"] == []


async def test_missing_secret_gives_hint(home, config, srv):
    with pytest.raises(UserFacingError) as exc:
        channel = factory(home, config, secrets(srv))
        await channel.stop()
    assert str(exc.value) == "Webhook 模式需要 .env 里的 PION_WEBHOOK_SECRET"


async def test_webhook_wait_closed_tracks_listener(channel, recorder):
    waiter = asyncio.create_task(channel.wait_closed())
    try:
        await asyncio.sleep(0)
        assert not waiter.done()
        port = channel._webhook.port
        await channel.stop()
        await asyncio.wait_for(waiter, timeout=1)
        async with httpx.AsyncClient(trust_env=False) as http:
            with pytest.raises(httpx.ConnectError):
                await http.post(f"http://127.0.0.1:{port}{PATH}")
    finally:
        waiter.cancel()
        with suppress(asyncio.CancelledError):
            await waiter
