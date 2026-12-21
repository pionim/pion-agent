import asyncio
import logging
import traceback
from contextlib import aclosing

import pytest

from pion_agent.channels.base import Command
from pion_agent.errors import UserFacingError


@pytest.fixture
def telegram():
    from fakes.telegram_server import FakeTelegram

    from pion_agent.channels.telegram.client import TelegramClient, TelegramError

    return FakeTelegram, TelegramClient, TelegramError


@pytest.fixture
async def connected(telegram, monkeypatch):
    fake, client, _ = telegram
    delays = []
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    async with fake() as server, aclosing(
        client(server.token, api_base=server.api_base, sleep=record_delays(delays))
    ) as bot:
        yield server, bot, delays


async def test_get_me(connected):
    server, bot, _ = connected
    assert await bot.get_me() == server.bot
    assert server.calls["getMe"] == [{}]


async def test_send_message_plain_and_html(connected):
    server, bot, _ = connected
    markup = {"inline_keyboard": [[{"text": "允许", "callback_data": "yes"}]]}
    plain = await bot.send_message("-123", "<b>你好</b>")
    html = await bot.send_message("-123", "<b>你好</b>", html=True, reply_markup=markup)
    assert plain["message_id"] != html["message_id"]
    assert server.calls["sendMessage"] == [
        {"chat_id": "-123", "text": "<b>你好</b>"},
        {"chat_id": "-123", "text": "<b>你好</b>", "parse_mode": "HTML", "reply_markup": markup},
    ]


async def test_edit_not_modified_is_ok(connected, telegram):
    server, bot, _ = connected
    server.fail_next("editMessageText", 400, "Bad Request: message is not modified")
    markup = {"inline_keyboard": []}
    assert await bot.edit_message_text("7", "9", "<b>改</b>", html=True, reply_markup=markup) is None
    assert server.calls["editMessageText"] == [{
        "chat_id": "7", "message_id": 9, "text": "<b>改</b>",
        "parse_mode": "HTML", "reply_markup": markup,
    }]
    server.fail_next("editMessageText", 400, "Bad Request: can't parse entities")
    with pytest.raises(telegram[2]) as error:
        await bot.edit_message_text("7", "9", "<b>改")
    assert error.value.code == 400


async def test_429_waits_retry_after_then_succeeds(connected):
    server, bot, delays = connected
    server.fail_next("getMe", 429, retry_after=7)
    assert await bot.get_me() == server.bot
    assert delays == [7]
    assert server.calls["getMe"] == [{}, {}]


async def test_429_gives_up_after_three(connected, telegram):
    server, bot, delays = connected
    for value in (1, 2, 3, 4):
        server.fail_next("getMe", 429, retry_after=value)
    with pytest.raises(telegram[2]) as error:
        await bot.get_me()
    assert (error.value.code, error.value.retry_after) == (429, 4)
    assert delays == [1, 2, 3]
    assert len(server.calls["getMe"]) == 4


@pytest.mark.parametrize(("code", "message"), [
    (401, "Telegram 的机器人 Token 无效，请重新运行 pion-agent setup"),
    (409, "另一个程序正在用同一个 Token 收消息，或这个机器人设置了 Webhook"),
])
async def test_401_and_409_messages(connected, telegram, code, message):
    server, bot, delays = connected
    server.fail_next("getUpdates", code)
    with pytest.raises(telegram[2], match=message) as error:
        await bot.get_updates(None)
    assert error.value.code == code
    assert not delays
    assert len(server.calls["getUpdates"]) == 1


async def test_error_never_contains_token(connected, telegram, caplog):
    server, bot, delays = connected
    caplog.set_level(logging.DEBUG)
    for _ in range(4):
        server.fail_next("getMe", 500, f"Internal Server Error: /bot{server.token}/getMe")
    with pytest.raises(telegram[2]) as error:
        await bot.get_me()
    assert error.value.code == 500
    assert len(server.calls["getMe"]) == 4
    assert delays == [1, 2, 4]
    assert server.token not in error.value.description
    assert server.token not in "".join(traceback.format_exception(error.value))

    fake, client, error_type = telegram
    async with fake() as stopped:
        addr = stopped.api_base
    async with aclosing(client(server.token, api_base=addr, sleep=record_delays(delays))) as dead:
        with pytest.raises(error_type) as error:
            await dead.get_me()
        assert server.token not in repr(dead)
    assert delays == [1, 2, 4, 1, 2, 4]
    assert server.token not in "".join(traceback.format_exception(error.value))
    assert server.token not in caplog.text


def record_delays(delays):
    async def sleep(delay):
        delays.append(delay)

    return sleep


async def test_get_updates_passes_offset_and_timeout(connected, telegram):
    server, bot, delays = connected
    first = server.push_text(7, 8, "旧消息")
    poll = asyncio.create_task(bot.get_updates(first + 1, timeout=2, allowed_updates=("message",)))
    while not server.calls["getUpdates"] and not poll.done():
        await asyncio.sleep(0.01)
    assert not poll.done()
    second = server.push_text(-123, 8, "@pion_test_bot 你好", chat_kind="group")
    updates = await poll
    assert [(u["update_id"], u["message"]["chat"]["type"]) for u in updates] == [(second, "group")]
    assert await bot.get_updates(None, timeout=0) == updates
    assert server.calls["getUpdates"][0] == {
        "offset": first + 1, "timeout": 2, "allowed_updates": ["message"],
    }
    server.fail_next("getUpdates", 429, retry_after=5)
    with pytest.raises(telegram[2]) as error:
        await bot.get_updates(second + 1, timeout=0)
    assert error.value.retry_after == 5
    assert len(server.calls["getUpdates"]) == 3
    assert not delays


async def test_download_respects_max_bytes_and_cleans_up(connected, tmp_path):
    server, bot, _ = connected
    data = b"a" * (64 * 1024) + b"b"
    server.add_file("sample", "documents/你好 #.bin", data, chunked=True)
    info = await bot.get_file("sample")
    dest = tmp_path / "download.bin"
    with pytest.raises(UserFacingError, match="超过"):
        await bot.download_file(info["file_path"], dest, max_bytes=len(data) - 1)
    assert list(tmp_path.iterdir()) == []
    await bot.download_file(info["file_path"], dest, max_bytes=len(data))
    assert dest.read_bytes() == data


async def test_download_retry_preserves_destination(connected, tmp_path):
    server, bot, delays = connected
    server.add_file("sample", "documents/retry.bin", b"new content")
    server.fail_next("download", 429, retry_after=6)
    dest = tmp_path / "download.bin"
    dest.write_bytes(b"previous")
    with pytest.raises(UserFacingError, match="超过"):
        await bot.download_file("documents/retry.bin", dest, max_bytes=8)
    assert delays == [6]
    assert server.calls["download"] == ["documents/retry.bin", "documents/retry.bin"]
    assert list(tmp_path.iterdir()) == [dest]
    assert dest.read_bytes() == b"previous"


async def test_send_photo_and_document_upload_multipart(connected, tmp_path):
    server, bot, delays = connected
    server.fail_next("sendPhoto", 500)
    path = tmp_path / "upload.jpg"
    path.write_bytes(b"\xff\xd8payload\xff\xd9")
    assert "photo" in await bot.send_photo("7", path, "说明")
    assert "document" in await bot.send_document("7", path)
    photo = {"chat_id": "7", "caption": "说明", "photo": (path.name, path.read_bytes())}
    assert server.calls["sendPhoto"] == [photo, photo]
    assert server.calls["sendDocument"] == [{"chat_id": "7", "document": (path.name, path.read_bytes())}]
    assert delays == [1]


async def test_set_commands_payload(connected):
    server, bot, _ = connected
    await bot.set_my_commands([Command("help", "显示帮助"), Command("stop", "停止")])
    assert server.calls["setMyCommands"] == [{"commands": [
        {"command": "help", "description": "显示帮助"},
        {"command": "stop", "description": "停止"},
    ]}]


async def test_set_and_delete_webhook(connected):
    server, bot, _ = connected
    await bot.set_webhook("https://bot.example.test/telegram", "secret_123")
    assert server.webhook == {
        "url": "https://bot.example.test/telegram", "secret_token": "secret_123",
    }
    await bot.delete_webhook()
    assert server.webhook is None
    assert server.calls["deleteWebhook"] == [{}]


async def test_chat_action_and_callback(connected):
    server, bot, _ = connected
    callback = server.push_callback(7, 8, 19, "yes")
    updates = await bot.get_updates(None, timeout=0)
    assert updates[0]["update_id"] == callback
    await bot.send_chat_action("7")
    await bot.answer_callback_query(updates[0]["callback_query"]["id"], "已处理")
    assert server.calls["sendChatAction"] == [{"chat_id": "7", "action": "typing"}]
    assert server.calls["answerCallbackQuery"] == [{
        "callback_query_id": str(callback), "text": "已处理",
    }]
