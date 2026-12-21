import asyncio
import base64
import json
import os
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass

import pytest
from fakes.channel import FakeChannel
from fakes.model_server import FakeModelServer, reply, tool_calls
from fakes.web_pages import web_pages
from test_gateway import approve, idle
from test_run import configure_model

from pion_agent.browser.manager import browser_unavailable_reason
from pion_agent.channels.base import Attachment
from pion_agent.cli.main import build_runtime
from pion_agent.config import load_config, update_config
from pion_agent.console.channel import ConsoleChannel
from pion_agent.console.service import ConsoleService

PNG = b"\x89PNG\r\n\x1a\ne2e image"
AUDIO = b"OggS e2e audio"
BROWSER_UNAVAILABLE = {
    "无法启动 Chromium，请检查 Playwright 和 Chromium 是否已安装",
    "没有找到 Chromium，请在主机上运行：playwright install chromium",
}


@asynccontextmanager
async def running(home, channel, *, after_shutdown=None):
    runtime = build_runtime(home)
    gateway = runtime.build_gateway([channel])
    console = ConsoleService(runtime, gateway, ConsoleChannel(()), mode="gateway")
    try:
        approve(runtime.identity, owner=True)
        await gateway.start()
        try:
            yield runtime, gateway, console
        finally:
            await gateway.stop()
    finally:
        try:
            await runtime.aclose()
            if after_shutdown is not None:
                after_shutdown.update(await console.handle("status", {}))
        finally:
            runtime.store.close()


def bind_model(home, purpose):
    update_config(home, f"models.{purpose}", {"provider": "local", "model": "test"})


def browser_action(operation, label, **args):
    async def step(request, payload):
        for message in reversed(payload["messages"]):
            if message["role"] == "tool":
                result = json.loads(message["content"])
                if result.get("error") in BROWSER_UNAVAILABLE:
                    return await reply("浏览器无法启动")(request, payload)
                if "snapshot" in result:
                    match = re.search(rf'^\[(\d+)\].*"{label}"', result["snapshot"], re.MULTILINE)
                    assert match, result
                    arguments = json.dumps({"ref": int(match[1]), **args})
                    return await tool_calls((operation, arguments))(request, payload)
        raise AssertionError(f"没有收到包含 {label} 引用编号的浏览器快照")

    return step


@dataclass
class BrowserRun:
    forms: list[dict]
    replies: list[tuple[str, bool]]
    calls: list[str]
    pid: int
    before: dict
    after: dict


@pytest.fixture(scope="module")
def browser_runs():
    return []


@pytest.fixture
async def browser_run(home, browser_runs):
    # 在首个浏览器用例的网络围栏内完成整个流程，两条用例共用观测结果。
    if browser_runs:
        if browser_runs[0] is None:
            pytest.skip("Chromium 无法启动")
        return browser_runs[0]

    pytest.importorskip("playwright.async_api")
    if reason := browser_unavailable_reason(load_config(home)):
        browser_runs.append(None)
        pytest.skip(reason)
    update_config(home, "web.allow_private_hosts", True)
    channel = FakeChannel()
    async with FakeModelServer() as model, web_pages() as pages:
        configure_model(home, model.base_url)
        model.script(
            tool_calls(("browser_navigate", json.dumps({"url": f"{pages.url}/form"}))),
            browser_action("browser_type", "用户名", text="小明"),
            browser_action("browser_type", "密码", text="表单测试密码"),
            browser_action("browser_click", "登录"),
            reply("表单已提交"),
        )
        after = {}
        async with running(home, channel, after_shutdown=after) as (runtime, gateway, console):
            await channel.inject("帮我提交表单")
            await idle(gateway)
            manager = runtime._services["browser"]
            pid = manager.status()["pid"]
            if pid is None:
                results = [json.loads(message["content"])
                           for payload in model.requests for message in payload["messages"]
                           if message["role"] == "tool"]
                if any(result.get("error") in BROWSER_UNAVAILABLE for result in results):
                    browser_runs.append(None)
                    pytest.skip("Chromium 无法启动")
            assert pid is not None
            os.kill(pid, 0)
            before = await console.handle("status", {})

    calls = [
        call["function"]["name"] for payload in model.requests
        for call in payload["messages"][-2].get("tool_calls", [])
        if payload["messages"][-1]["role"] == "tool"
    ]
    result = BrowserRun(pages.forms, [(s.text, s.finished) for s in channel.streams],
                        calls, pid, before, after)
    browser_runs.append(result)
    return result


async def test_agent_fills_form(browser_run):
    assert browser_run.calls == ["browser_navigate", "browser_type", "browser_type", "browser_click"]
    assert browser_run.forms == [{"user": "小明", "password": "表单测试密码", "country": "cn"}]
    assert browser_run.replies == [("表单已提交", True)]
    assert browser_run.before.get("browser") == {
        "installed": True, "running": True, "contexts": 1, "persist_login": False,
    }


async def test_agent_generates_image(home):
    channel = FakeChannel()
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        bind_model(home, "image")
        model.script_media("image", {"data": [{"b64_json": base64.b64encode(PNG).decode()}]})
        model.script(tool_calls(("image_generate", '{"prompt":"画一艘纸船"}')), reply("图片已发送"))
        async with running(home, channel) as (_, gateway, console):
            await channel.inject("生成一张纸船图片")
            await idle(gateway)
            (chat_id, kind, path, _), = channel.sent_files
            assert (chat_id, kind) == ("c1", "image")
            assert path.is_relative_to(home.outbox_dir)
            assert path.suffix == ".png" and path.read_bytes() == PNG
            assert [(s.text, s.finished) for s in channel.streams] == [("图片已发送", True)]
            request, = model.media_requests["image"]
            assert request["prompt"] == "画一艘纸船"
            assert (await console.handle("status", {})).get("media") == {
                "image": "local/test", "transcription": None, "speech": None, "auto_reply": "off",
            }


class VoiceChannel(FakeChannel):
    def __init__(self):
        super().__init__()
        self.files["recording"] = AUDIO
        self.voice_delivered = asyncio.Event()
        self.text_before_voice = []

    async def send_voice(self, chat_id, path, caption=None):
        self.text_before_voice = [s.text for s in self.streams if s.finished]
        await super().send_voice(chat_id, path, caption)
        self.voice_delivered.set()


async def test_voice_in_voice_out(home):
    channel = VoiceChannel()
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        bind_model(home, "transcription")
        bind_model(home, "speech")
        update_config(home, "voice.auto_reply", "voice")
        model.script_media("transcription", {"text": "请问现在几点？"})
        model.script_media("speech", AUDIO)
        model.script(reply("现在是下午三点。"))
        async with running(home, channel) as (_, _, console):
            await channel.inject("", kind="voice", attachments=(
                Attachment("voice", "recording", "recording.ogg"),
            ))
            await asyncio.wait_for(channel.voice_delivered.wait(), 3)
            request, = model.requests
            assert "请问现在几点？" in request["messages"][-1]["content"]
            transcription, = model.media_requests["transcription"]
            assert transcription["file"] == AUDIO
            speech, = model.media_requests["speech"]
            assert speech["input"] == "现在是下午三点。"
            assert channel.text_before_voice == ["现在是下午三点。"]
            (chat_id, path, _), = channel.sent_voice
            assert chat_id == "c1" and path.is_relative_to(home.outbox_dir)
            assert path.read_bytes() == AUDIO
            assert (await console.handle("status", {})).get("media") == {
                "image": None, "transcription": "local/test", "speech": "local/test",
                "auto_reply": "voice",
            }


async def test_gateway_exit_leaves_no_browser(browser_run):
    with pytest.raises(ProcessLookupError):
        os.kill(browser_run.pid, 0)
    assert browser_run.after.get("browser") == {
        "installed": True, "running": False, "contexts": 0, "persist_login": False,
    }
