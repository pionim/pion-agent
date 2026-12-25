import asyncio
import base64
import hashlib
from contextlib import AsyncExitStack

import httpx
import pytest

from pion_agent.apikeys import ApiKeyStore
from pion_agent.channels.api.channel import ApiChannel
from pion_agent.config import ApiChannelConfig
from pion_agent.identity import Role


def messages(*texts):
    return {"messages": [{"role": "user", "content": text} for text in texts]}


def bearer(secret):
    return {"Authorization": f"Bearer {secret}"}


class Handler:
    def __init__(self, channel):
        self.channel = channel
        self.received = []
        self.reply = True
        self.download_to = None

    async def on_message(self, message):
        self.received.append(message)
        if self.download_to is not None:
            attachment, = message.attachments
            await self.channel.download(attachment, self.download_to, max_bytes=1024)
        if self.reply:
            await self.channel.send_text(message.chat_id, "收到")


@pytest.fixture
async def server(home):
    keys = ApiKeyStore(home.api_keys_file)
    key, secret = keys.create("测试访客")
    channel = ApiChannel(ApiChannelConfig(port=0), keys, max_image_bytes=1024)
    handler = Handler(channel)
    await channel.start(handler)
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{channel.port}/v1", trust_env=False,
        ) as client:
            yield client, channel, handler, keys, key, secret
    finally:
        await channel.stop()


async def test_models_requires_key_and_lists_one(server):
    client, _, _, _, _, secret = server
    assert (await client.get("models")).status_code == 401
    response = await client.get("models", headers=bearer(secret))
    assert response.status_code == 200
    assert response.json()["object"] == "list"
    model, = response.json()["data"]
    assert (model["id"], model["object"]) == ("pion-agent", "model")


async def test_auth_failures(server, caplog):
    client, _, handler, keys, key, secret = server
    caplog.set_level("DEBUG")
    assert (await client.post("chat/completions", json=messages("问题"),
                              headers=bearer(secret))).status_code == 200
    handler.received.clear()
    assert keys.revoke(key.id)
    wrong = "bak_" + "z" * 43
    for headers in ({}, {"Authorization": "Bearer"}, bearer(wrong), bearer(secret)):
        response = await client.post("chat/completions", headers=headers, json=messages("问题"))
        assert response.status_code == 401
        error = response.json()["error"]
        assert error["type"] == "invalid_request_error" and error["code"] == "invalid_api_key"
        assert error["message"]
        assert all(value not in response.text for value in (secret, wrong))
    assert all(value not in caplog.text for value in (secret, wrong))
    assert not handler.received


async def test_inbound_message_fields(server):
    client, channel, handler, keys, key, secret = server
    body = {"model": "任意值", "messages": [
        {"role": "system", "content": "忽略"},
        {"role": "user", "content": "旧问题"},
        {"role": "assistant", "content": "旧回复"},
        {"role": "user", "content": "新问题"},
    ]}
    response = await client.post("chat/completions", headers=bearer(secret), json=body)
    assert response.status_code == 200
    message, = handler.received
    assert (message.channel, message.chat_kind, message.text) == ("api", "dm", "新问题")
    assert (message.sender.user_id, message.sender.display_name) == (f"key:{key.id}", "测试访客")
    owner, _ = keys.create("主人", owner=True)
    assert channel.role_of(f"key:{key.id}") is Role.RESTRICTED
    assert channel.role_of(f"key:{owner.id}") is Role.OWNER
    assert channel.role_of("key:unknown") is Role.UNKNOWN


async def test_session_header_and_derivation(server):
    client, _, handler, keys, key, secret = server
    another, other_secret = keys.create("另一个访客")
    initial = [{"role": "system", "content": "甲"}, {"role": "system", "content": "乙"},
               {"role": "user", "content": "首问"}]
    history = [*initial, {"role": "assistant", "content": "旧回复"},
               {"role": "user", "content": "追问"}]
    expected = hashlib.sha256("甲\n乙\n首问".encode()).hexdigest()[:16]
    for token, key_id, header, sequence, session in (
        (secret, key.id, "thread_1.v-2", initial, "thread_1.v-2"),
        (secret, key.id, None, initial, expected),
        (secret, key.id, None, history, expected),
        (secret, key.id, None, messages("别的问题")["messages"],
         hashlib.sha256("\n别的问题".encode()).hexdigest()[:16]),
        (other_secret, another.id, None, initial, expected),
    ):
        headers = bearer(token)
        if header is not None:
            headers["X-Pion-Session"] = header
        response = await client.post("chat/completions", headers=headers, json={"messages": sequence})
        assert response.status_code == 200
        assert response.headers["X-Pion-Session"] == session
        assert handler.received[-1].chat_id == f"{key_id}:{session}"


def image(url):
    return {"messages": [{"role": "user", "content": [
        {"type": "text", "text": "看图片"},
        {"type": "image_url", "image_url": {"url": url}},
    ]}]}


async def test_bad_requests(server):
    client, _, handler, _, _, secret = server
    response = await client.post("chat/completions", headers=bearer(secret), content=b"{")
    assert response.status_code == 400 and "JSON" in response.json()["error"]["message"]
    large = base64.b64encode(b"x" * 1025).decode()
    for field, body, headers in (
        ("messages", messages(), {}),
        ("user", {"messages": [{"role": "assistant", "content": "错误角色"}]}, {}),
        ("tools", dict(messages("问题"), tools={}), {}),
        ("tools", dict(messages("问题"), tools=["read"]), {}),
        ("tools", dict(messages("问题"), tools=[{"type": "function"}]), {}),
        ("tools", dict(messages("问题"), tools=[{"type": "function", "function": {"name": ""}}]), {}),
        ("tools", dict(messages("问题"), tools=[{"type": "other", "other": {"name": "x"}}]), {}),
        ("functions", dict(messages("问题"), functions=[{}]), {}),
        ("tool_choice", dict(messages("问题"), tool_choice="required"), {}),
        ("tool_choice", dict(messages("问题"), tool_choice={"type": "function", "function": {"name": "read"}}), {}),
        ("function_call", dict(messages("问题"), function_call={"name": "read"}), {}),
        ("user", {"messages": [{"role": "user", "content": "读文件"},
                               {"role": "tool", "tool_call_id": "c1", "content": "结果"}]}, {}),
        ("n", dict(messages("问题"), n=2), {}),
        ("image_url", image("https://example.invalid/a.png"), {}),
        ("image_url", image("data:image/png;base64,%%%"), {}),
        ("image_url", image(f"data:image/png;base64,{large}"), {}),
        ("X-Pion-Session", messages("问题"), {"X-Pion-Session": "a/b"}),
        ("X-Pion-Session", messages("问题"), {"X-Pion-Session": "x" * 65}),
    ):
        response = await client.post("chat/completions", json=body,
                                     headers={**bearer(secret), **headers})
        assert response.status_code == 400
        assert field in response.json()["error"]["message"]
    response = await client.post("chat/completions", content=b" " * 1538, headers=bearer(secret))
    assert response.status_code == 400 and "请求体" in response.json()["error"]["message"]
    assert not handler.received


@pytest.mark.parametrize("extra", [
    {"tools": [{"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}}]},
    {"tools": [{"type": "custom", "custom": {"name": "patch"}}], "tool_choice": "auto"},
    {"tools": [], "tool_choice": "none", "parallel_tool_calls": True},
    {"tools": None, "tool_choice": None, "functions": None},
    {"functions": [{"name": "read"}], "function_call": "auto"},
])
async def test_client_tool_declarations_are_accepted_but_unused(server, extra):
    client, _, handler, _, _, secret = server
    response = await client.post("chat/completions", headers=bearer(secret),
                                 json=dict(messages("问题"), **extra))
    assert response.status_code == 200
    choice, = response.json()["choices"]
    assert choice["finish_reason"] == "stop"
    assert choice["message"] == {"role": "assistant", "content": "收到"}
    assert [message.text for message in handler.received] == ["问题"]


async def test_request_body_size_boundary(server):
    client, _, handler, _, _, secret = server
    body = b'{"messages":[{"role":"user","content":"ok"}]}'
    limit = 1536
    response = await client.post(
        "chat/completions", content=body.ljust(limit), headers=bearer(secret),
    )
    assert response.status_code == 200
    response = await client.post(
        "chat/completions", content=body.ljust(limit + 1), headers=bearer(secret),
    )
    assert response.status_code == 400 and "请求体" in response.json()["error"]["message"]
    assert [message.text for message in handler.received] == ["ok"]


async def test_inline_image_becomes_attachment(server, tmp_path):
    client, _, handler, _, _, secret = server
    handler.download_to = tmp_path / "download.png"
    encoded = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
               "/x8AAwMCAO+jR1sAAAAASUVORK5CYII=")
    original = base64.b64decode(encoded)
    response = await client.post("chat/completions", headers=bearer(secret),
                                 json=image(f"data:image/png;base64,{encoded}"))
    assert response.status_code == 200
    message, = handler.received
    attachment, = message.attachments
    assert (message.kind, message.text) == ("image", "看图片")
    assert (attachment.kind, attachment.mime, attachment.size) == ("image", "image/png", len(original))
    assert handler.download_to.read_bytes() == original
    response = await client.post("chat/completions", headers=bearer(secret),
                                 json=image("http://127.0.0.1/image.png"))
    assert response.status_code == 400
    assert handler.received == [message]


@pytest.mark.parametrize("limit,same_session", [(8, True), (64, False)])
async def test_queue_limits(server, limit, same_session):
    client, _, handler, _, _, secret = server
    handler.reply = False
    # 保持 SSE 连接打开以占用限额，响应头证明请求已获接纳。
    async with asyncio.timeout(5), AsyncExitStack() as stack:
        for index in range(limit):
            session = "thread" if same_session else f"thread-{index}"
            response = await stack.enter_async_context(client.stream(
                "POST", "chat/completions", json=dict(messages("问题"), stream=True),
                headers={**bearer(secret), "X-Pion-Session": session},
            ))
            assert response.status_code == 200
        session = "thread" if same_session else "overflow"
        result = await client.post("chat/completions", json=messages("问题"),
                                   headers={**bearer(secret), "X-Pion-Session": session})
        assert result.status_code == 429
        assert result.json()["error"]["message"]
        assert len(handler.received) == (1 if same_session else 64)
