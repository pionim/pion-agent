import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from aiohttp import web
from fakes.model_server import FakeModelServer, reply

from pion_agent.agent import TurnContext
from pion_agent.config import Config, ModelInfo, ModelRef, ProviderConfig
from pion_agent.identity import Role
from pion_agent.tools.registry import ToolContext, ToolRegistry


@pytest.fixture
async def vision(home):
    async with FakeModelServer() as server:
        provider = ProviderConfig("test", server.base_url, "KEY", {
            "chat": ModelInfo(vision=True), "aux": ModelInfo(vision=True), "text": ModelInfo(),
        })
        config = Config({"test": provider}, ModelRef("test", "chat"), None)
        ctx = ToolContext(
            TurnContext("fake:dm:c1", "fake", "c1", Role.OWNER, "主人"),
            1, home, config, {"KEY": "test"}, asyncio.Event(), {},
        )
        yield ctx, server


@pytest.fixture
def registry():
    from pion_agent.tools.vision import TOOLS

    registry = ToolRegistry()
    for tool in TOOLS:
        registry.register(tool)
    return registry


async def analyze(registry, ctx, image):
    return json.loads(await registry.dispatch(
        "vision_analyze", json.dumps({"image_url": str(image), "question": "是什么？"}),
        ctx, {"vision"},
    ))


def test_unavailable_without_vision_model(vision, registry):
    ctx, _ = vision
    ctx.config = replace(ctx.config, chat=ModelRef("test", "text"))
    assert registry.schemas(ctx, {"vision"}) == []


async def test_local_image_is_sent_to_model(vision, registry, tmp_path):
    ctx, server = vision
    path = tmp_path / "图.png"
    path.write_bytes(b"abc")
    server.script(reply("图片"))
    assert await analyze(registry, ctx, path) == {"analysis": "图片"}
    request, = server.requests
    assert "tools" not in request
    assert request["messages"][-1]["content"] == [
        {"type": "text", "text": "是什么？"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,YWJj"}},
    ]


async def test_image_outside_skill_grant_is_not_sent(vision, registry):
    from test_skills import make_skill

    ctx, server = vision
    path = make_skill(ctx.home.skills_dir, "b") / "x.png"
    path.write_bytes(b"abc")
    ctx.config = replace(ctx.config, dm_skills={"fake:c1": ("a",)})
    server.script(reply("图片"))
    assert "error" in await analyze(registry, ctx, path)
    assert not server.requests


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Data volume alias")
async def test_skill_volume_alias_is_not_sent_to_vision(vision, registry):
    from test_skills import make_skill

    ctx, server = vision
    path = make_skill(ctx.home.skills_dir, "b") / "x.png"
    path.write_bytes(b"abc")
    alternate = Path("/System/Volumes/Data") / path.relative_to("/")
    assert alternate.samefile(path)
    ctx.config = replace(ctx.config, dm_skills={"fake:c1": ()})
    server.script(reply("图片"))
    assert "error" in await analyze(registry, ctx, alternate)
    assert not server.requests


async def test_prefers_auxiliary_model(vision, registry, tmp_path):
    ctx, server = vision
    ctx.config = replace(ctx.config, auxiliary=ModelRef("test", "aux"))
    path = tmp_path / "图.png"
    path.write_bytes(b"abc")
    server.script(reply("辅助"))
    assert await analyze(registry, ctx, path) == {"analysis": "辅助"}
    assert [request["model"] for request in server.requests] == ["aux"]


async def test_url_image_goes_through_safe_fetch(vision, registry):
    ctx, server = vision
    result = await analyze(registry, ctx, f"{server.base_url}/private.png")
    assert "内网" in result["error"] or "私有" in result["error"] or "公网" in result["error"]
    assert not server.requests


async def test_non_image_content_type_is_refused(vision, registry):
    ctx, server = vision
    ctx.config = replace(ctx.config, web_allow_private_hosts=True)
    hits = []

    async def page(request):
        hits.append(request.path)
        return web.Response(text="网页", content_type="text/html")

    app = web.Application()
    app.router.add_get("/picture.png", page)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        result = await analyze(registry, ctx, f"http://127.0.0.1:{port}/picture.png")
    finally:
        await runner.cleanup()
    assert "图片" in result["error"]
    assert hits == ["/picture.png"]
    assert not server.requests


async def test_secrets_file_is_refused(vision, registry):
    ctx, server = vision
    ctx.home.env_file.write_bytes(b"SECRET=hidden")
    alias = ctx.home.inbox_dir / "alias.png"
    alias.symlink_to(ctx.home.env_file)
    result = await analyze(registry, ctx, alias)
    assert "密钥" in result["error"]
    assert not server.requests
