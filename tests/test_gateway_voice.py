import asyncio

import pytest
from fakes.channel import FakeChannel
from fakes.model_server import FakeModelServer, _chunk_writer, _start_stream, reply
from test_gateway import approve, idle
from test_run import configure_model

from pion_agent.agent import TurnContext
from pion_agent.channels.base import Attachment, Button
from pion_agent.cli.main import build_runtime
from pion_agent.config import update_config
from pion_agent.hooks import DROP
from pion_agent.identity import Role
from pion_agent.prompts_io import Prompter

VOICE = (Attachment("voice", "audio", "message.ogg"),)
AUDIO = b"OggS fake audio"


class VoiceChannel(FakeChannel):
    def __init__(self):
        super().__init__()
        self.files["audio"] = AUDIO
        self.voices = []
        self.voice_sent = asyncio.Event()

    async def send_voice(self, chat_id, path, caption=None):
        self.voices.append((chat_id, path, [s.text for s in self.streams if s.finished]))
        self.voice_sent.set()


@pytest.fixture
async def start(home):
    async with FakeModelServer() as server:
        configure_model(home, server.base_url)
        channel = VoiceChannel()
        runtime = gateway = None

        async def begin(*, transcription=True, speech=True, mode=None, max_chars=None, fmt=None):
            nonlocal runtime, gateway
            for enabled, purpose in [(transcription, "transcription"), (speech, "speech")]:
                if enabled:
                    update_config(home, f"models.{purpose}", {"provider": "local", "model": "test"})
            if mode is not None:
                update_config(home, "voice.auto_reply", mode)
            if max_chars is not None:
                update_config(home, "voice.max_speech_chars", max_chars)
            if fmt is not None:
                update_config(home, "voice.speech_format", fmt)
            runtime = build_runtime(home)
            gateway = runtime.build_gateway([channel])
            approve(runtime.identity, owner=True)
            await gateway.start()
            return gateway, channel, runtime, server

        try:
            yield begin
        finally:
            if gateway is not None:
                await gateway.stop()
                await runtime.aclose()
                runtime.store.close()


async def voice(channel, **kwargs):
    await channel.inject("", kind="voice", attachments=VOICE, **kwargs)


def user_text(server):
    return server.requests[-1]["messages"][-1]["content"]


def approve_group(runtime):
    code = runtime.identity.request_group_code("fake", "g1", "测试群")
    runtime.identity.approve("fake", code)


async def until(predicate):
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(0.005)


def transcription(server, text="你好", **kwargs):
    server.script_media("transcription", {"text": text}, **kwargs)


def speech(server, **kwargs):
    server.script_media("speech", AUDIO, **kwargs)


def assert_no_speech(gateway, channel, server):
    assert not gateway._speech_tasks
    assert server.media_requests["speech"] == channel.voices == []


async def test_voice_transcribed_into_turn(start):
    gateway, ch, _, server = await start()
    transcription(server)
    server.script(reply("收到"))
    await voice(ch)
    await idle(gateway)
    assert "（语音）你好" in user_text(server)
    assert "[收到语音：" in user_text(server)
    request, = server.media_requests["transcription"]
    assert request["file"] == AUDIO and request["filename"].endswith(".ogg")


async def test_unconfigured_voice_gets_setup_hint_without_turn(start):
    """没配转写时不把音频交给 Agent 现场搭环境，直接提示配置。"""
    gateway, ch, _, server = await start(transcription=False)
    await voice(ch)
    await idle(gateway)
    (_, text), = ch.sent
    assert "语音转写还没有配置" in text and "pion-agent model use transcription" in text
    assert server.requests == server.media_requests["transcription"] == []
    assert ch.streams == []


async def test_transcription_failure_replies_without_turn(start, caplog):
    gateway, ch, _, server = await start()
    transcription(server, "test-model-secret", status=500)
    await voice(ch)
    await idle(gateway)
    (_, text), = ch.sent
    assert text.startswith("语音转文字失败")
    assert server.requests == [] and ch.streams == []
    assert "语音转写失败" in caplog.text
    assert "test-model-secret" not in caplog.text + text


async def test_empty_transcript(start):
    gateway, ch, _, server = await start()
    transcription(server, " \n\t")
    server.script(reply("收到"))
    await voice(ch)
    await idle(gateway)
    assert "（语音，没有识别出文字）" in user_text(server)
    assert "[收到语音：" in user_text(server)


async def test_long_transcript_truncated(start):
    gateway, ch, _, server = await start()
    transcription(server, "音" * 8000 + "尾巴")
    server.script(reply("收到"))
    await voice(ch)
    await idle(gateway)
    assert "（语音）" + "音" * 8000 in user_text(server)
    assert "尾巴" not in user_text(server)
    assert "截断" in user_text(server)
    assert "[收到语音：" in user_text(server)


async def test_transcript_is_not_a_command(start):
    gateway, ch, runtime, server = await start()
    server.script(reply("第一轮"), reply("第二轮"), reply("第三轮"))
    await ch.inject("开始")
    await idle(gateway)
    session = runtime.store.current_session("fake:dm:c1")
    transcription(server, "/reset")
    await voice(ch)
    await idle(gateway)
    assert runtime.store.current_session("fake:dm:c1").id == session.id
    assert "（语音）/reset" in user_text(server)

    prompt = asyncio.create_task(Prompter(gateway).ask(
        ("fake", "c1"), "批准吗？", [[Button("允许", "allow")]], timeout=10, accept_text=True,
    ))
    try:
        await until(lambda: ch.buttons)
        transcription(server, "允许")
        await voice(ch)
        await idle(gateway)
        assert "（语音）允许" in user_text(server)
        assert not prompt.done() and ch.closed == []
        _, _, rows, message_id = ch.buttons[0]
        await ch.click(message_id, rows[0][0].data)
        answer = await asyncio.wait_for(prompt, 1)
        assert (answer.kind, answer.value) == ("button", "allow")
    finally:
        prompt.cancel()
        await asyncio.gather(prompt, return_exceptions=True)


async def test_unapproved_user_voice_not_transcribed(start):
    gateway, ch, _, server = await start()
    await voice(ch, user_id="unknown")
    await idle(gateway)
    assert "配对码：" in ch.sent[0][1]
    assert server.media_requests["transcription"] == server.requests == []


async def test_unaddressed_group_voice_not_transcribed(start):
    gateway, ch, runtime, server = await start()
    approve_group(runtime)
    await voice(ch, chat_kind="group", chat_id="g1", addressed=False)
    await idle(gateway)
    assert server.media_requests["transcription"] == server.requests == ch.sent == []


@pytest.mark.parametrize("group", [False, True])
async def test_restricted_user_voice_transcribed(start, group):
    gateway, ch, runtime, server = await start()
    approve(runtime.identity, user="u2", chat="c2")
    approve_group(runtime)
    transcription(server)
    server.script(reply("收到"))
    await voice(ch, user_id="u2", chat_id="g1" if group else "c2",
                chat_kind="group" if group else "dm", addressed=True)
    await idle(gateway)
    assert "（语音）你好" in user_text(server)
    assert runtime.store.current_session(
        "fake:group:g1" if group else "fake:dm:c2",
    ).role == "restricted"


async def test_stop_during_transcription(start):
    gateway, ch, runtime, server = await start()
    transcription(server, delay=5)
    await voice(ch)
    await until(lambda: server.media_requests["transcription"])
    await ch.inject("/stop")
    await asyncio.wait_for(gateway.wait_idle(), 1)
    assert server.requests == ch.streams == []
    assert runtime.store.current_session("fake:dm:c1") is None


async def test_auto_reply_off_by_default(start):
    gateway, ch, runtime, server = await start()
    assert runtime.config.voice_auto_reply == "off"
    server.script(reply("文字"))
    await ch.inject("问题")
    await idle(gateway)
    assert ch.streams[-1].text == "文字"
    assert_no_speech(gateway, ch, server)


@pytest.mark.parametrize(("fmt", "suffix"), [(None, ".mp3"), ("opus", ".ogg")])
async def test_auto_reply_on_sends_voice(start, home, fmt, suffix):
    _, ch, _, server = await start(mode="on", max_chars=5, fmt=fmt)
    server.script(reply("# **你好** [朋友](https://example.com)\n\n~~~py\nprint(1)\n~~~"))
    speech(server)
    await ch.inject("问题")
    await asyncio.wait_for(ch.voice_sent.wait(), 1)
    (chat_id, path, delivered), = ch.voices
    assert chat_id == "c1"
    assert delivered and "**你好**" in delivered[0]
    assert path.is_relative_to(home.outbox_dir) and path.read_bytes() == AUDIO
    assert path.suffix == suffix
    request, = server.media_requests["speech"]
    assert request["input"] == "你好 朋友"
    assert request["response_format"] == (fmt or "mp3")


async def test_auto_reply_voice_mode_only_for_voice_messages(start):
    gateway, ch, _, server = await start(mode="voice")
    server.script(reply("文字"), reply("语音"))
    transcription(server)
    speech(server)
    await ch.inject("问题")
    await idle(gateway)
    assert_no_speech(gateway, ch, server)
    await voice(ch)
    await asyncio.wait_for(ch.voice_sent.wait(), 1)
    request, = server.media_requests["speech"]
    assert request["input"] == "语音"


async def test_auto_reply_skips_group(start):
    gateway, ch, runtime, server = await start(mode="on")
    approve_group(runtime)
    server.script(reply("群聊答复"))
    await ch.inject("问题", chat_kind="group", chat_id="g1", addressed=True)
    await idle(gateway)
    assert ch.streams[-1].text == "群聊答复"
    assert_no_speech(gateway, ch, server)


@pytest.mark.parametrize("text", ["太长了", "```python\nprint(1)\n```", "    print(1)"])
async def test_auto_reply_skips_long_or_empty(start, text):
    gateway, ch, _, server = await start(mode="on", max_chars=2)
    server.script(reply(text))
    await ch.inject("问题")
    await idle(gateway)
    assert ch.streams[-1].text == text
    assert_no_speech(gateway, ch, server)


async def test_auto_reply_failure_is_silent(start, caplog):
    gateway, ch, _, server = await start(mode="on")
    server.script(reply("仍然送达"))
    speech(server, status=500)
    await ch.inject("问题")
    await idle(gateway)
    await until(lambda: "语音合成失败" in caplog.text)
    assert ch.streams[-1].text == "仍然送达"
    assert len(server.media_requests["speech"]) == 1
    assert ch.sent == ch.voices == []


async def test_auto_reply_skips_dropped_by_hook(start):
    gateway, ch, runtime, server = await start(mode="on")
    runtime.agent.hooks.register("pre_send", lambda event: DROP, source="test")
    server.script(reply("丢弃正文"))
    await ch.inject("问题")
    await idle(gateway)
    assert user_text(server) == "问题"
    assert ch.sent == [] and all(not s.text for s in ch.streams)
    assert_no_speech(gateway, ch, server)


async def test_auto_reply_uses_rewritten_text(start):
    _, ch, runtime, server = await start(mode="on")
    runtime.agent.hooks.register("pre_send", lambda event: "**改写**", source="test")
    server.script(reply("原文"))
    speech(server)
    await ch.inject("问题")
    await asyncio.wait_for(ch.voice_sent.wait(), 1)
    assert ch.voices[0][2] == ["**改写**"]
    assert server.media_requests["speech"][0]["input"] == "改写"


async def test_auto_reply_not_in_cron_mode(start):
    gateway, ch, _, server = await start(mode="on")
    server.script(reply("定时正文"))
    ctx = TurnContext("cron:test", "fake", "c1", Role.OWNER, "主人", mode="cron")
    await gateway._run_turn(ch, ctx, "定时问题", asyncio.Event())
    assert ch.streams[-1].text == "定时正文"
    assert_no_speech(gateway, ch, server)


async def test_stop_gateway_cancels_pending_synthesis(start):
    gateway, ch, _, server = await start(mode="on")
    server.script(reply("第一轮"), reply("```\n第二轮\n```"))
    speech(server, delay=10)
    await ch.inject("问题一")
    await until(lambda: server.media_requests["speech"])
    pending, = gateway._speech_tasks
    await ch.inject("问题二")
    await asyncio.wait_for(gateway.wait_idle(), 1)
    assert ch.streams[-1].text == "```\n第二轮\n```"
    await asyncio.wait_for(gateway.stop(), 2)
    assert pending.cancelled() and not gateway._speech_tasks
    assert ch.voices == []


@pytest.mark.parametrize("action", ["stop", "next"])
async def test_late_speech_is_discarded(start, monkeypatch, action):
    gateway, ch, _, server = await start(mode="on")
    synthesizing = asyncio.Event()
    release = asyncio.Event()

    async def synthesize(model, text, **kwargs):
        synthesizing.set()
        await release.wait()
        return AUDIO

    monkeypatch.setattr("pion_agent.gateway.synthesize", synthesize)
    server.script(reply("第一轮"), reply("```\n第二轮\n```"))
    await ch.inject("第一问")
    await asyncio.wait_for(synthesizing.wait(), 3)
    pending, = gateway._speech_tasks
    if action == "stop":
        await ch.inject("/stop")
        release.set()
        await asyncio.wait_for(pending, 3)
    await ch.inject("第二问")
    await idle(gateway)
    release.set()
    await asyncio.wait_for(pending, 3)
    assert [stream.text for stream in ch.streams] == ["第一轮", "```\n第二轮\n```"]
    assert ch.voices == ch.sent == []


async def test_stop_while_reply_hook_is_pending(start):
    gateway, ch, runtime, server = await start(mode="off")
    filtering = asyncio.Event()
    release = asyncio.Event()

    async def filter_reply(event):
        if event.text == "第一轮":
            filtering.set()
            await release.wait()
        return event.text

    runtime.agent.hooks.register("pre_send", filter_reply, source="test")
    server.script(reply("第一轮"), reply("第二轮"))
    await ch.inject("第一问")
    await asyncio.wait_for(filtering.wait(), 3)
    await ch.inject("/stop")
    await ch.inject("第二问")
    release.set()
    await idle(gateway)
    assert [stream.text for stream in ch.streams] == ["第一轮", "第二轮"]
    assert ch.streams[0].note is None


@pytest.mark.parametrize("action", ["compress", "wake"])
async def test_pending_speech_survives_non_user_turn(start, monkeypatch, action):
    gateway, ch, _, server = await start(mode="on")
    first_started = asyncio.Event()
    release = asyncio.Event()

    async def synthesize(model, text, **kwargs):
        if text == "第一轮":
            first_started.set()
            await release.wait()
        return AUDIO

    monkeypatch.setattr("pion_agent.gateway.synthesize", synthesize)
    server.script(reply("第一轮"), reply("后台回复"))
    await ch.inject("第一问")
    try:
        await asyncio.wait_for(first_started.wait(), 3)
        if action == "compress":
            await ch.inject("/compress")
        else:
            assert await gateway.wake("fake", "c1", "后台通知")
        await idle(gateway)
        pending = tuple(gateway._speech_tasks)
    finally:
        release.set()
    await asyncio.wait_for(asyncio.gather(*pending), 3)
    assert len(ch.voices) == (1 if action == "compress" else 2)


async def test_stop_filters_partial_reply(start, monkeypatch):
    from pion_agent.gateway import _StreamSink

    gateway, ch, runtime, server = await start(mode="off")
    received = asyncio.Event()
    original = _StreamSink.on_text

    async def on_text(self, delta):
        await original(self, delta)
        received.set()

    async def partial(request, payload):
        response = await _start_stream(request)
        await _chunk_writer(response, payload)({"role": "assistant", "content": "部分回复"})
        await asyncio.Future()

    monkeypatch.setattr(_StreamSink, "on_text", on_text)
    runtime.agent.hooks.register("pre_send", lambda event: f"过滤：{event.text}", source="test")
    server.script(partial)
    await ch.inject("问题")
    await asyncio.wait_for(received.wait(), 3)
    await ch.inject("/stop")
    await idle(gateway)
    stream, = ch.streams
    assert stream.text == "过滤：部分回复"
    assert stream.note == "（已中断）"
    session = runtime.store.current_session("fake:dm:c1")
    assert "部分回复" in runtime.store.messages(session.id)[-1]["content"]


async def test_stop_during_turn_end_keeps_completed_reply(start):
    gateway, ch, runtime, server = await start(mode="off")
    ending = asyncio.Event()
    release = asyncio.Event()

    async def turn_end(event):
        ending.set()
        await release.wait()

    runtime.agent.hooks.register("turn_end", turn_end, source="test")
    runtime.agent.hooks.register("pre_send", lambda event: event.text, source="test")
    server.script(reply("完整回复"))
    await ch.inject("问题")
    try:
        await asyncio.wait_for(ending.wait(), 3)
        session = runtime.store.current_session("fake:dm:c1")
        assert runtime.store.messages(session.id)[-1]["content"] == "完整回复"
        await ch.inject("/stop")
    finally:
        release.set()
    await idle(gateway)
    stream, = ch.streams
    assert stream.text == "完整回复"
    assert stream.note is None
