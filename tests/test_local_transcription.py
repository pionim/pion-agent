"""内置本地语音转写（faster-whisper）。测试用假模块代替真实依赖。"""

import sys
import types
from typing import ClassVar

import pytest
from fakes.model_server import reply
from test_gateway import idle
from test_gateway_voice import start, user_text, voice  # noqa: F401 - start 是 fixture

from pion_agent.config import update_config
from pion_agent.media_models import LOCAL_TRANSCRIPTION_PROVIDER


class FakeWhisper:
    created: ClassVar[list[tuple]] = []
    calls: ClassVar[list[tuple]] = []

    def __init__(self, size, *, device, compute_type, download_root):
        FakeWhisper.created.append((size, device, compute_type, download_root))

    def transcribe(self, path, *, language=None, vad_filter=False):
        FakeWhisper.calls.append((path, language))
        segment = types.SimpleNamespace(text=" 删除这个收藏 ")
        return iter([segment]), types.SimpleNamespace(language="zh")


@pytest.fixture
def fake_whisper(monkeypatch):
    FakeWhisper.created, FakeWhisper.calls = [], []
    module = types.ModuleType("faster_whisper")
    module.WhisperModel = FakeWhisper
    monkeypatch.setitem(sys.modules, "faster_whisper", module)
    from pion_agent import media_models
    monkeypatch.setattr(media_models, "_LOCAL_MODELS", {})
    return FakeWhisper


def use_local(home, size="small"):
    update_config(home, "models.transcription", {
        "provider": LOCAL_TRANSCRIPTION_PROVIDER, "model": size,
    })


async def test_local_transcription_loads_model_once(start, home, fake_whisper):  # noqa: F811
    use_local(home)
    update_config(home, "voice.language", "zh")
    gateway, ch, _, server = await start(transcription=False)
    server.script(reply("一"), reply("二"))
    for _ in range(2):
        await voice(ch)
        await idle(gateway)
        assert "（语音）删除这个收藏" in user_text(server)
    (size, device, compute, root), = fake_whisper.created
    assert (size, device, compute) == ("small", "cpu", "int8")
    assert root.startswith(str(home.root))
    assert [language for _, language in fake_whisper.calls] == ["zh", "zh"]
    assert server.media_requests["transcription"] == [] and ch.sent == []


async def test_local_transcription_missing_dependency(start, home, monkeypatch):  # noqa: F811
    monkeypatch.setitem(sys.modules, "faster_whisper", None)
    use_local(home)
    gateway, ch, _, server = await start(transcription=False)
    await voice(ch)
    await idle(gateway)
    (_, text), = ch.sent
    assert "语音转文字失败" in text and "pion-agent[voice]" in text
    assert server.requests == []
