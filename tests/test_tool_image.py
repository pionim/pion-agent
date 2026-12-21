import asyncio
import base64
import json
import stat
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web

from pion_agent.agent import TurnContext
from pion_agent.config import Config, ModelRef, ProviderConfig
from pion_agent.identity import Role
from pion_agent.tools import build_registry
from pion_agent.tools.registry import ToolContext, toolsets_for_turn
from tests.fakes.channel import FakeChannel
from tests.fakes.model_server import FakeModelServer

KEY = "private-media-key"
PNG = b"\x89PNG\r\n\x1a\nexample"


@pytest.fixture
async def server():
    async with FakeModelServer() as server:
        yield server


@pytest.fixture
def media_context(home, server):
    provider = ProviderConfig("custom", server.base_url, "MEDIA_KEY", {})
    ref = ModelRef("custom", "media-model")
    config = Config(
        {"custom": provider}, None, None, image_model=ref, speech_model=ref,
        image_size="512x512", voice_name="alloy", voice_max_chars=40,
    )
    channel = FakeChannel()
    turn = TurnContext("fake:dm:chat", "fake", "chat", Role.OWNER, "主人")
    ctx = ToolContext(turn, 1, home, config, {"MEDIA_KEY": KEY}, asyncio.Event(), {
        "gateway": SimpleNamespace(channel={channel.name: channel}.get),
    })
    return ctx, channel, build_registry()


def schemas(ctx, registry):
    allowed = toolsets_for_turn(ctx.turn, ctx.config, registry)
    return {schema["function"]["name"] for schema in registry.schemas(ctx, allowed)}


async def dispatch(ctx, registry, name, args):
    allowed = toolsets_for_turn(ctx.turn, ctx.config, registry)
    return json.loads(await registry.dispatch(name, json.dumps(args), ctx, allowed))


def script_png(server):
    server.script_media("image", {"data": [{"b64_json": base64.b64encode(PNG).decode()}]})


async def make_image(ctx, registry, **args):
    return await dispatch(ctx, registry, "image_generate", {"prompt": "山景", **args})


def test_hidden_when_unconfigured(media_context):
    ctx, _, registry = media_context
    assert "image_generate" in schemas(ctx, registry)
    assert "image_generate" not in schemas(replace(ctx, secrets={}), registry)
    ctx.config = replace(ctx.config, image_model=None)
    assert "image_generate" not in schemas(ctx, registry)


@pytest.mark.parametrize("mode", ["chat", "cron"])
async def test_generates_saves_and_sends(server, media_context, mode):
    ctx, channel, registry = media_context
    ctx.turn = replace(ctx.turn, mode=mode)
    script_png(server)
    result = await make_image(ctx, registry)
    path = Path(result["path"])
    assert result["sent"] is True
    assert path.is_relative_to(ctx.home.outbox_dir)
    assert path.read_bytes() == PNG
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert channel.sent_files == [("chat", "image", path, None)]
    assert server.media_requests["image"] == [{
        "model": "media-model", "prompt": "山景", "size": "512x512",
    }]


@pytest.fixture
async def image_url_server():
    hits = []

    async def image(request):
        hits.append(request.host)
        assert request.headers.get("Authorization") is None
        if request.path == "/redirect":
            raise web.HTTPFound(location=f"http://localhost:{request.url.port}/image")
        return web.Response(body=PNG)

    app = web.Application()
    app.router.add_get("/{route}", image)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        yield runner.addresses[0][1], hits
    finally:
        await runner.cleanup()


async def test_url_response_fetched(server, media_context, image_url_server):
    ctx, channel, registry = media_context
    port, hits = image_url_server
    server.script_media("image", {"data": [{"url": f"http://127.0.0.1:{port}/image"}]})
    result = await make_image(ctx, registry, size="1024x1024")
    path = Path(result["path"])
    assert path.read_bytes() == PNG
    assert hits == [f"127.0.0.1:{port}"]
    assert result["sent"] is True
    assert channel.sent_files == [("chat", "image", path, None)]
    assert server.media_requests["image"][0]["size"] == "1024x1024"


async def test_url_on_private_host_rejected_unless_provider_host(
    server, media_context, image_url_server, monkeypatch,
):
    ctx, channel, registry = media_context
    port, hits = image_url_server
    resolve = asyncio.get_running_loop().getaddrinfo

    async def local_dns(host, *args, **kwargs):
        return await resolve("127.0.0.1" if host == "localhost" else host, *args, **kwargs)

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", local_dns)
    # 图像下载的例外按服务商主机判断，不随网页工具的设置放开。
    ctx.config = replace(ctx.config, web_allow_private_hosts=True)
    for url in (f"http://localhost:{port}/image", f"http://127.0.0.1:{port}/redirect"):
        server.script_media("image", {"data": [{"url": url}]})
        result = await make_image(ctx, registry)
        assert "error" in result and "path" not in result
    assert hits == [f"127.0.0.1:{port}"]
    assert channel.sent_files == []


async def test_delegate_mode_does_not_send(server, media_context):
    ctx, channel, registry = media_context
    ctx.turn = replace(ctx.turn, mode="delegate")
    script_png(server)
    result = await make_image(ctx, registry)
    assert Path(result["path"]).read_bytes() == PNG
    assert result["sent"] is False
    assert channel.sent_files == []


async def test_send_failure_still_returns_path(server, media_context, monkeypatch):
    ctx, channel, registry = media_context
    script_png(server)

    async def fail(*args):
        raise RuntimeError(KEY)

    monkeypatch.setattr(channel, "send_image", fail)
    result = await make_image(ctx, registry)
    assert Path(result["path"]).read_bytes() == PNG
    assert result["sent"] is False
    assert result["error"]
    assert KEY not in result["error"]


async def test_provider_error_redacted(server, media_context, caplog):
    ctx, channel, registry = media_context
    server.script_media("image", {"error": {"message": KEY}}, status=401)
    result = await make_image(ctx, registry)
    assert result.keys() == {"error"}
    assert "图像生成失败" in result["error"]
    assert len(server.media_requests["image"]) == 1
    assert KEY not in result["error"]
    assert KEY not in caplog.text
    assert channel.sent_files == []


async def assert_cancels(ctx, registry, server, purpose, name, args):
    started = asyncio.Event()
    disconnected = asyncio.Event()

    async def slow_response(request, payload):
        started.set()
        try:
            await asyncio.sleep(10)
        finally:
            disconnected.set()
        return web.Response(body=b"late response")

    server._media_steps[purpose].append(slow_response)
    job = asyncio.create_task(dispatch(ctx, registry, name, args))
    try:
        await asyncio.wait_for(started.wait(), 2)
        ctx.cancel.set()
        assert await asyncio.wait_for(job, 2) == {"error": "interrupted"}
        await asyncio.wait_for(disconnected.wait(), 2)
        assert not list(ctx.home.outbox_dir.glob("*/*"))
    finally:
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)


async def test_cancel_during_generation(server, media_context):
    ctx, channel, registry = media_context
    await assert_cancels(ctx, registry, server, "image", "image_generate", {"prompt": "山景"})
    assert channel.sent_files == []


async def test_not_in_restricted_default(media_context):
    ctx, _, registry = media_context
    assert "image_generate" in schemas(ctx, registry)
    ctx.turn = replace(ctx.turn, role=Role.RESTRICTED)
    assert "image_generate" not in schemas(ctx, registry)
    assert "error" in await make_image(ctx, registry)
