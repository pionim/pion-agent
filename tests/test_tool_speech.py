import re
import stat
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from pion_agent.identity import Role
from tests import test_tool_image
from tests.test_tool_image import assert_cancels, dispatch, schemas

media_context = test_tool_image.media_context
server = test_tool_image.server

SPEECH = b"ID3example"


async def speak(ctx, registry, **args):
    return await dispatch(ctx, registry, "text_to_speech", {"text": "  你好  ", **args})


def test_hidden_when_unconfigured(media_context):
    ctx, _, registry = media_context
    assert "text_to_speech" in schemas(ctx, registry)
    assert "text_to_speech" not in schemas(replace(ctx, secrets={}), registry)
    ctx.config = replace(ctx.config, speech_model=None)
    assert "text_to_speech" not in schemas(ctx, registry)


@pytest.mark.parametrize("mode", ["chat", "cron"])
async def test_synthesizes_saves_and_sends_voice(server, media_context, mode):
    ctx, channel, registry = media_context
    ctx.turn = replace(ctx.turn, mode=mode)
    server.script_media("speech", SPEECH)
    result = await speak(ctx, registry)
    path = Path(result["path"])
    assert result["sent"] is True
    assert path.parent == ctx.home.outbox_dir / date.today().isoformat()
    assert re.fullmatch(r"[0-9a-f]+\.mp3", path.name)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_bytes() == SPEECH
    assert channel.sent_voice == [("chat", path, None)]
    assert server.media_requests["speech"] == [{
        "model": "media-model", "input": "你好", "voice": "alloy", "response_format": "mp3",
    }]


async def test_opus_uses_ogg_suffix(server, media_context):
    ctx, channel, registry = media_context
    ctx.config = replace(ctx.config, voice_format="opus")
    server.script_media("speech", b"OggSex")
    result = await speak(ctx, registry)
    path = Path(result["path"])
    assert path.suffix == ".ogg"
    assert path.read_bytes() == b"OggSex"
    assert channel.sent_voice == [("chat", path, None)]
    assert server.media_requests["speech"][0]["response_format"] == "opus"


async def test_empty_and_too_long_rejected(server, media_context):
    ctx, _, registry = media_context
    for text, reason in [(" \n ", "不能为空"), ("字" * 41, "40")]:
        result = await speak(ctx, registry, text=text)
        assert result.keys() == {"error"}
        assert reason in result["error"]
    assert server.media_requests["speech"] == []


async def test_voice_override(server, media_context):
    ctx, _, registry = media_context
    server.script_media("speech", SPEECH)
    result = await speak(ctx, registry, voice="nova")
    assert result["sent"] is True
    assert server.media_requests["speech"][0]["voice"] == "nova"


async def test_delegate_mode_does_not_send(server, media_context):
    ctx, channel, registry = media_context
    ctx.turn = replace(ctx.turn, mode="delegate")
    server.script_media("speech", SPEECH)
    result = await speak(ctx, registry)
    assert result["sent"] is False
    assert Path(result["path"]).read_bytes() == SPEECH
    assert channel.sent_voice == []


async def test_cancel(server, media_context):
    ctx, _, registry = media_context
    await assert_cancels(ctx, registry, server, "speech", "text_to_speech", {"text": "你好"})


async def test_not_in_restricted_default(media_context):
    ctx, _, registry = media_context
    assert "text_to_speech" in schemas(ctx, registry)
    ctx.turn = replace(ctx.turn, role=Role.RESTRICTED)
    assert "text_to_speech" not in schemas(ctx, registry)
    assert "error" in await speak(ctx, registry)


async def test_pion_send_voice_falls_back_to_file(home, tmp_path):
    from pion_agent.channels.pion.channel import PionChannel
    from pion_agent.channels.pion.client import BotClient
    from pion_agent.config import PionChannelConfig
    from tests.fakes.pion_server import FakePionServer

    path = tmp_path / "speech.mp3"
    path.write_bytes(SPEECH)
    async with FakePionServer() as pion:
        client = BotClient(pion.api_root, pion.token)
        try:
            channel = PionChannel(home, PionChannelConfig(), client)
            await channel.send_voice("chat", path, "语音说明")
        finally:
            await client.aclose()
        assert pion.media == [{
            "chat_id": "chat", "kind": "file", "name": "speech.mp3",
            "data": SPEECH, "caption": "语音说明",
        }]
