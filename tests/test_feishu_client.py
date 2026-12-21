import asyncio
import json
import logging
import traceback
from contextlib import aclosing

import pytest
from fakes.feishu_server import FakeFeishu

from pion_agent.channels.feishu.client import FeishuClient, FeishuError
from pion_agent.errors import UserFacingError


@pytest.fixture
async def server():
    async with FakeFeishu() as server:
        yield server


@pytest.fixture
async def client(server):
    async with aclosing(FeishuClient(server.app_id, server.app_secret, base_url=server.base_url)) as api:
        yield api


async def test_token_fetched_once_and_cached(server, client):
    await client.bot_info()
    await client.send_message("oc_chat", "text", {"text": "你好"})
    assert server.calls["token"] == [{"app_id": server.app_id, "app_secret": server.app_secret}]
    assert server.authorizations == [f"Bearer {server.token}"] * 2


async def test_token_refreshed_before_expiry(server):
    now = 1000
    server.token_expires_in = 900
    async with aclosing(FeishuClient(
        server.app_id, server.app_secret, base_url=server.base_url, clock=lambda: now,
    )) as api:
        await api.bot_info()
        first_token = server.token
        now += 600
        await api.bot_info()
        assert len(server.calls["token"]) == 1
        now += 1
        await api.bot_info()
        assert len(server.calls["token"]) == 2
        assert server.authorizations == [f"Bearer {first_token}"] * 2 + [f"Bearer {server.token}"]
        assert server.token != first_token


async def test_concurrent_requests_share_one_token_fetch(server, client):
    results = await asyncio.gather(*(client.bot_info() for _ in range(8)))
    assert results == [server.bot] * 8
    assert len(server.calls["token"]) == 1
    assert server.authorizations == [f"Bearer {server.token}"] * 8


async def test_invalid_token_error_refreshes_and_retries_once(server, client):
    await client.bot_info()
    first_token = server.token
    server.expire_token()
    results = await asyncio.gather(*(client.bot_info() for _ in range(5)))
    assert results == [server.bot] * 5
    assert len(server.calls["token"]) == 2
    assert server.token != first_token
    assert server.authorizations.count(f"Bearer {server.token}") == 5

    for _ in range(2):
        server.script_error("bot_info", 99991665)
    attempts = len(server.calls["bot_info"])
    with pytest.raises(FeishuError) as error:
        await client.bot_info()
    assert error.value.code == 99991665
    assert len(server.calls["bot_info"]) == attempts + 2
    assert len(server.calls["token"]) == 3


@pytest.mark.parametrize("incorrect_field", ["app_id", "app_secret"])
async def test_bad_credentials_message(server, incorrect_field):
    credentials = {"app_id": server.app_id, "app_secret": server.app_secret}
    credentials[incorrect_field] = "incorrect"
    async with aclosing(FeishuClient(**credentials, base_url=server.base_url)) as api:
        with pytest.raises(FeishuError) as error:
            await api.bot_info()
    assert isinstance(error.value, UserFacingError)
    assert error.value.code == {"app_id": 10014, "app_secret": 10015}[incorrect_field]
    assert error.value.msg == "飞书应用的 App ID 或 App Secret 无效，请重新运行 pion-agent setup"
    assert not server.calls["bot_info"]


@pytest.mark.parametrize("success", [True, False])
async def test_rate_limit_retries_then_gives_up(server, success):
    delays = []

    async def sleep(delay):
        delays.append(delay)

    server.script_error("bot_info", 99991400, headers={"X-Ogw-Ratelimit-Reset": "0.25"})
    server.script_error("bot_info", 429, status=429, headers={"Retry-After": "3"})
    server.script_error("bot_info", 99991400)
    if not success:
        server.script_error("bot_info", 99991400)
    async with aclosing(FeishuClient(
        server.app_id, server.app_secret, base_url=server.base_url, sleep=sleep,
    )) as api:
        if success:
            assert await api.bot_info() == server.bot
        else:
            with pytest.raises(FeishuError) as error:
                await api.bot_info()
            assert error.value.code == 99991400
    assert delays == [0.25, 3, 4]
    assert len(server.calls["bot_info"]) == 4
    assert len(server.calls["token"]) == 1


async def test_send_message_returns_id(server, client):
    message_id = await client.send_message("oc_chat", "text", {"text": "中文"})
    assert message_id == "om_1"
    payload, = server.calls["send_message"]
    assert payload["receive_id"] == "oc_chat"
    assert payload["msg_type"] == "text"
    assert json.loads(payload["content"]) == {"text": "中文"}


async def test_update_card(server, client):
    card = {"config": {"update_multi": True}, "elements": [{"tag": "markdown", "content": "初始"}]}
    message_id = await client.send_message("oc_chat", "interactive", card)
    updated = {**card, "elements": [{"tag": "markdown", "content": "更新"}]}
    await client.update_card(message_id, updated)
    assert server.updates == [("om_1", updated)]


async def test_upload_image_and_file(server, client, tmp_path):
    image = tmp_path / "preview.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n")
    file = tmp_path / "资料.txt"
    file.write_text("测试")
    server.expire_token()
    assert await client.upload_image(image) == "image_key_1"
    server.expire_token()
    assert await client.upload_file(file) == "file_key_2"
    assert server.uploads == [
        {"image_type": "message", "image": b"\x89PNG\r\n\x1a\n"},
        {"file_type": "stream", "file_name": "资料.txt", "file": "测试".encode()},
    ]
    assert len(server.calls["upload_file"]) == 2


async def test_download_resource_respects_max_bytes(server, client, tmp_path):
    content = b"x" * 70_000
    server.resources["om_test", "some-key", "file"] = content
    dest = tmp_path / "resource.bin"
    with pytest.raises(UserFacingError, match="超过下载上限"):
        await client.download_resource("om_test", "some-key", "file", dest, max_bytes=len(content) - 1)
    assert list(tmp_path.iterdir()) == []
    server.expire_token()
    await client.download_resource("om_test", "some-key", "file", dest, max_bytes=len(content))
    assert dest.read_bytes() == content
    assert server.calls["download_resource"] == [("om_test", "some-key", "file")] * 3


async def test_errors_never_contain_secret_or_token(server, client, caplog):
    caplog.set_level(logging.DEBUG)
    await client.bot_info()
    first_token = server.token
    server.script_error("bot_info", 99991663)
    server.script_error("bot_info", 230001, msg=f"echo {server.app_secret} {first_token}")
    with pytest.raises(FeishuError) as error:
        await client.bot_info()
    assert error.value.code == 230001
    output = "\n".join((
        str(error.value), error.value.msg, repr(error.value), repr(client), caplog.text,
        "".join(traceback.format_exception(error.value)),
    ))
    assert server.app_secret not in output
    assert first_token not in output
    assert server.token not in output


async def test_bot_info(server, client):
    result = await client.bot_info()
    assert result["app_name"] == "测试机器人"
    assert result["open_id"] == "ou_bot"
    assert server.calls["bot_info"] == [None]
