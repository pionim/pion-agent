import asyncio
from contextlib import asynccontextmanager

import pytest
from fakes.pion_server import FakePionServer

from pion_agent.channels.pion import client as client_module
from pion_agent.channels.pion.client import BotAPIError, BotClient


@asynccontextmanager
async def connected():
    async with FakePionServer() as srv:
        client = BotClient(srv.api_root, srv.token)
        try:
            yield srv, client
        finally:
            await client.aclose()


async def test_call_sends_bearer_and_returns_result():
    async with connected() as (srv, client):
        assert await client.call("me.get") == {
            "id": srv.bot_id, "name": "测试机器人", "username": "test_bot", "is_personal": True,
        }
        assert srv.authorizations == [f"Bearer {srv.token}"]


async def test_api_error_carries_code():
    async with connected() as (srv, client):
        srv.fail_next("messages.send", "INVALID_TOKEN")
        with pytest.raises(BotAPIError) as error:
            await client.send_text("chat", "你好")
        assert error.value.code == "INVALID_TOKEN"


@pytest.mark.parametrize("fails_again", [False, True])
async def test_rate_limit_waits_then_retries_once(monkeypatch, fails_again):
    delays = []

    async def sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(client_module.asyncio, "sleep", sleep)
    async with connected() as (srv, client):
        srv.fail_next("me.get", "RATE_LIMITED", retry_after=2)
        if fails_again:
            srv.fail_next("me.get", "RATE_LIMITED", retry_after=3)
            with pytest.raises(BotAPIError) as error:
                await client.get_me()
            assert error.value.retry_after == 3
        else:
            assert (await client.get_me())["id"] == srv.bot_id
        assert delays == [2]
        assert srv.calls["me.get"] == [{}, {}]


async def test_token_never_leaks():
    async with connected() as (srv, client):
        assert srv.token not in repr(client)
        srv.fail_next("me.get", "INTERNAL", message=f"凭据 {srv.token}")
        with pytest.raises(BotAPIError) as error:
            await client.get_me()
        assert srv.token not in str(error.value)
        assert "***" in error.value.message


async def test_poll_returns_events_after_cursor():
    async with connected() as (srv, client):
        first = srv.push_text("chat", "user", "第一条")
        second = srv.push_text("chat", "user", "第二条")
        assert [e["seq"] for e in await client.poll_events(first + 1, timeout=0)] == [second]
        assert await client.poll_events(second + 1, timeout=0) == []


async def test_poll_waits_for_new_event():
    async with connected() as (srv, client), asyncio.timeout(2), asyncio.TaskGroup() as group:
        poll = group.create_task(client.poll_events(0, timeout=1))
        while not srv.calls["events.poll"]:
            await asyncio.sleep(0)
        assert not poll.done()
        seq = srv.push_text("chat", "user", "后来到的消息")
        assert [event["seq"] for event in await poll] == [seq]


async def test_send_stream_and_commands_follow_wire_shapes():
    async with connected() as (srv, client):
        plain = await client.send_text("chat", "消息", format="plain")
        assert plain["content"] == {"type": "text", "text": "消息", "format": "plain"}
        stream = await client.start_stream("chat")
        message_id = stream["message_id"]
        assert stream["status"] == "streaming"
        assert await client.append_stream("chat", message_id, 1, "片段") == {
            "message_id": message_id, "seq": 1,
        }
        finished = await client.finish_stream("chat", message_id)
        assert finished["content"]["text"] == "片段"
        assert srv.messages[-1]["finished"]
        assert await client.send_action("chat", "typing") is True
        assert srv.calls["chats.sendAction"] == [{"chat_id": "chat", "action": "typing"}]
        commands = [{"command": "help", "description": "帮助"}]
        assert await client.set_commands(commands) is True
        assert srv.commands == commands


async def test_download_writes_file(tmp_path):
    async with connected() as (srv, client):
        seq = srv.push_file("c", "u", "测试.txt", b"hello")
        info = await client.get_file(f"file_{seq}")
        dest = tmp_path / "download"
        await client.download(info["url"], dest, max_bytes=5)
        assert dest.read_bytes() == b"hello"
        assert srv.download_authorizations == [None]
        assert srv.calls["files.get"] == [{"file_id": f"file_{seq}"}]


async def test_download_over_limit_is_refused_and_leaves_no_partial_file(tmp_path):
    async with connected() as (srv, client):
        seq = srv.push_file("c", "u", "测试.txt", b"x" * (80 * 1024))
        info = await client.get_file(f"file_{seq}")
        dest = tmp_path / "download"
        with pytest.raises(BotAPIError, match="超过"):
            await client.download(info["url"], dest, max_bytes=70 * 1024)
        assert list(tmp_path.iterdir()) == []


async def test_edit_message_can_keep_markup():
    async with connected() as (srv, client):
        rows = [[{"text": "确定", "callback_data": "yes"}]]
        message = await client.send_buttons("c", "旧正文", rows)
        await client.edit_message("c", message["message_id"], "新正文", remove_markup=False)
        assert srv.messages[0]["text"] == "新正文"
        assert srv.messages[0]["reply_markup"] == {"inline_keyboard": rows}


async def test_download_refuses_unissued_cross_origin_url(tmp_path):
    async with connected() as (_, client), FakePionServer() as other:
        seq = other.push_file("c", "u", "测试.txt", b"hello")
        url = f"{other.api_root}/downloads/file_{seq}?signature=file_{seq}"
        with pytest.raises(BotAPIError, match="未经Pion IM服务授权"):
            await client.download(url, tmp_path / "download", max_bytes=5)
        assert other.download_authorizations == []
        assert list(tmp_path.iterdir()) == []
