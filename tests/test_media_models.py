import base64
import re
import stat
import time
from datetime import date

import pytest

from pion_agent.config import Config, ModelRef, ProviderConfig
from pion_agent.paths import Home
from tests.fakes.model_server import FakeModelServer

API_KEY = "fake-private-media-key"


@pytest.fixture
def media():
    from pion_agent import media_models

    return media_models


def _config(base_url):
    provider = ProviderConfig("custom", base_url, "MEDIA_KEY", {})
    ref = ModelRef("custom", "media-model")
    return Config(
        {"custom": provider}, None, None,
        image_model=ref, transcription_model=ref, speech_model=ref,
    )


@pytest.fixture
async def server():
    async with FakeModelServer() as server:
        yield server


@pytest.fixture
def model(media, server):
    config = _config(server.base_url)
    resolved = media.media_model(config, {"MEDIA_KEY": API_KEY}, "image")
    assert resolved.provider == config.providers["custom"]
    assert resolved.model == "media-model"
    assert resolved.api_key == API_KEY
    return resolved


@pytest.mark.parametrize("purpose", ["image", "transcription", "speech"])
def test_media_model_unconfigured_is_none(media, purpose):
    assert media.media_model(Config({}, None, None), {}, purpose) is None


@pytest.mark.parametrize("purpose", ["image", "transcription", "speech"])
def test_media_model_missing_key_is_none(media, purpose):
    config = _config("http://127.0.0.1:1/v1")
    assert media.media_model(config, {}, purpose) is None


async def _unexpected_fetch(url):
    pytest.fail("只在服务返回 URL 时才应调用 fetch")


@pytest.mark.parametrize(("data", "suffix"), [
    (b"\x89PNG\r\n\x1a\nimage", ".png"),
    (b"\xff\xd8\xffimage", ".jpg"),
    (b"RIFF\x12\x00\x00\x00WEBPimage", ".webp"),
    (b"unrecognized", ".png"),
])
async def test_generate_image_b64(media, server, model, data, suffix):
    server.script_media("image", {"data": [{"b64_json": base64.b64encode(data).decode()}]})
    assert await media.generate_image(
        model, "draw a cat", size="512x512", timeout=2, fetch=_unexpected_fetch,
    ) == (data, suffix)
    assert server.media_requests["image"][0]["size"] == "512x512"
    assert server.media_requests["image"][0]["prompt"] == "draw a cat"
    assert server.media_requests["image"][0]["model"] == "media-model"


async def test_generate_image_url(media, server, model):
    url = f"{server.base_url}/result"
    server.script_media("image", {"data": [{"url": url}]})
    fetched = []

    async def fetch(actual_url):
        fetched.append(actual_url)
        return b"\xff\xd8\xffdownload"

    assert await media.generate_image(
        model, "draw", size="1024x1024", timeout=2, fetch=fetch,
    ) == (b"\xff\xd8\xffdownload", ".jpg")
    assert fetched == [url]


async def test_generate_image_does_not_send_response_format(media, server, model):
    server.script_media("image", {"data": [{"b64_json": "aW1hZ2U="}]})
    await media.generate_image(
        model, "draw", size="1024x1024", timeout=2, fetch=_unexpected_fetch,
    )
    request, = server.media_requests["image"]
    assert "response_format" not in request


@pytest.mark.parametrize("language", [None, "zh"])
async def test_transcribe_sends_file_with_extension(media, server, model, tmp_path, language):
    audio = tmp_path / "recording"
    audio.write_bytes(b"OggSfake audio")
    server.script_media("transcription", {"text": "听见了"})
    assert await media.transcribe(model, audio, language=language, timeout=2) == "听见了"
    request, = server.media_requests["transcription"]
    assert request["filename"] == "recording.ogg"
    assert request["file"] == audio.read_bytes()
    assert request["model"] == "media-model"
    if language is None:
        assert "language" not in request
    else:
        assert request["language"] == language


async def test_synthesize_returns_bytes(media, server, model):
    server.script_media("speech", b"fake speech")
    assert await media.synthesize(model, "你好", voice="test", fmt="opus", timeout=2) == b"fake speech"
    request, = server.media_requests["speech"]
    assert request["voice"] == "test"
    assert request["response_format"] == "opus"
    assert request["input"] == "你好"


async def test_errors_are_redacted(media, server, model, tmp_path):
    error_body = {"error": {"message": f"invalid key: {API_KEY}"}}
    audio = tmp_path / "recording.ogg"
    audio.write_bytes(b"OggSfake")
    calls = {
        "image": lambda: media.generate_image(
            model, "draw", size="1024x1024", timeout=2, fetch=_unexpected_fetch,
        ),
        "transcription": lambda: media.transcribe(model, audio, language=None, timeout=2),
        "speech": lambda: media.synthesize(model, "hello", voice="test", fmt="mp3", timeout=2),
    }
    for purpose, call in calls.items():
        server.script_media(purpose, error_body, status=401)
        with pytest.raises(media.MediaError) as error:
            await call()
        assert str(error.value)
        assert API_KEY not in str(error.value)
        assert error.value.__cause__ is None
        assert len(server.media_requests[purpose]) == 1


async def test_timeout(media, server, model):
    server.script_media("speech", b"too late", delay=2)
    start = time.monotonic()
    with pytest.raises(media.MediaError):
        await media.synthesize(model, "hello", voice="test", fmt="mp3", timeout=0.2)
    assert time.monotonic() - start < 1
    assert len(server.media_requests["speech"]) == 1


def test_save_outbox_mode(media, tmp_path):
    home = Home(tmp_path / "nested" / "home", "default")
    first = media.save_outbox(home, b"first", ".png")
    second = media.save_outbox(home, b"second", ".png")
    assert first != second
    for path, data in ((first, b"first"), (second, b"second")):
        assert path.parent == home.outbox_dir / date.today().isoformat()
        assert re.fullmatch(r"[0-9a-f]{8}\.png", path.name)
        assert path.read_bytes() == data
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(home.outbox_dir.stat().st_mode) == 0o700


async def test_send_voice_default_falls_back_to_file(tmp_path):
    from tests.fakes.channel import FakeChannel

    channel = FakeChannel()
    path = tmp_path / "voice.mp3"
    path.write_bytes(b"speech")
    await channel.send_voice("chat", path, "语音")
    assert channel.sent_files == [("chat", "file", path, "语音")]


def test_browser_state_is_secret_across_profiles(tmp_path):
    from pion_agent.paths import resolve_home
    from pion_agent.tools.files import _ProtectedPaths

    env = {"PION_AGENT_HOME": str(tmp_path)}
    home = resolve_home("default", env)
    other = resolve_home("other", env)
    home.ensure()
    other.ensure()
    assert home.browser_dir == home.root / "browser"
    assert home.browser_state_file == home.browser_dir / "state.json"
    assert not home.browser_dir.exists()
    assert not other.browser_dir.exists()
    assert _ProtectedPaths(home).classify(home.browser_state_file) == "secret"
    assert _ProtectedPaths(home).classify(other.browser_state_file) == "secret"
    assert _ProtectedPaths(other).classify(home.browser_state_file) == "secret"
    assert _ProtectedPaths(home).classify(other.browser_dir / "screenshot.png") is None
