import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fakes.channel import FakeChannel

from pion_agent.agent import TurnContext
from pion_agent.config import Config
from pion_agent.identity import Role
from pion_agent.tools.registry import ToolContext, ToolRegistry


@pytest.fixture
def messaging(home, request):
    from pion_agent.tools.messaging import TOOLS

    channel = FakeChannel()
    gateway = SimpleNamespace(channel={"fake": channel}.get)
    ctx = ToolContext(
        TurnContext("fake:dm:current", "fake", "current", Role.OWNER, "主人"),
        1, home, Config({}, None, None), {}, asyncio.Event(), {"gateway": gateway},
    )
    if getattr(request, "param", False):
        ctx.config = replace(ctx.config, dm_skills={"fake:current": ("a",)})
    registry = ToolRegistry()
    for tool in TOOLS:
        registry.register(tool)

    async def send(**args):
        return json.loads(await registry.dispatch("send_message", json.dumps(args), ctx, {"messaging"}))

    return channel, send


@pytest.mark.parametrize("messaging", [True], indirect=True)
async def test_attachment_outside_skill_grant_is_not_sent(messaging, home):
    from test_skills import make_skill

    channel, send = messaging
    path = make_skill(home.skills_dir, "b") / "x.png"
    path.write_bytes(b"abc")
    result = await send(files=[str(path)])
    assert result["sent"] == [] and result["errors"][0]["error"]
    assert not channel.sent_files


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Data volume alias")
@pytest.mark.parametrize("messaging", [True], indirect=True)
async def test_skill_volume_alias_is_not_sent_as_attachment(messaging, home):
    from test_skills import make_skill

    channel, send = messaging
    path = make_skill(home.skills_dir, "b") / "x.png"
    path.write_bytes(b"abc")
    alternate = Path("/System/Volumes/Data") / path.relative_to("/")
    assert alternate.samefile(path)
    result = await send(files=[str(alternate)])
    assert result["sent"] == [] and result["errors"][0]["error"]
    assert not channel.sent_files


async def test_text_only(messaging):
    channel, send = messaging
    assert await send(text="你好") == {"sent": [], "errors": []}
    assert channel.sent == [("current", "你好")]


async def test_image_and_file_routing(messaging, tmp_path):
    channel, send = messaging
    image, file = tmp_path / "图.JPG", tmp_path / "文件.pdf"
    for path in (image, file):
        path.touch()
    assert await send(files=[str(image), str(file)]) == {
        "sent": [str(image), str(file)], "errors": [],
    }
    assert channel.sent_files == [
        ("current", "image", image, None), ("current", "file", file, None),
    ]


async def test_caption_goes_with_first_file(messaging, tmp_path):
    channel, send = messaging
    paths = [tmp_path / name for name in ("一.png", "二.txt")]
    for path in paths:
        path.touch()
    await send(text="说明", files=list(map(str, paths)))
    assert [item[3] for item in channel.sent_files] == ["说明", None]
    assert not channel.sent


async def test_missing_and_directory_are_reported_others_sent(messaging, tmp_path):
    channel, send = messaging
    file = tmp_path / "文件"
    file.touch()
    missing = tmp_path / "不存在"
    result = await send(files=list(map(str, [missing, tmp_path, file])))
    assert result["sent"] == [str(file)]
    assert [item["path"] for item in result["errors"]] == [str(missing), str(tmp_path)]
    assert all(item["error"] for item in result["errors"])
    assert [item[2] for item in channel.sent_files] == [file]


async def test_secrets_file_cannot_be_sent(messaging, home):
    channel, send = messaging
    home.env_file.write_text("SECRET=hidden")
    alias = home.inbox_dir / "alias"
    alias.symlink_to(home.env_file)
    result = await send(files=list(map(str, [home.env_file, alias])))
    assert result["sent"] == []
    assert [item["path"] for item in result["errors"]] == list(map(str, [home.env_file, alias]))
    assert not channel.sent_files


async def test_too_large_is_reported(messaging, tmp_path):
    channel, send = messaging
    path = tmp_path / "large"
    with path.open("wb") as file:
        file.truncate(50 * 1024 * 1024 + 1)
    result = await send(files=[str(path)])
    assert result["sent"] == []
    assert "50 MB" in result["errors"][0]["error"]
    assert not channel.sent_files


async def test_requires_text_or_files(messaging):
    channel, send = messaging
    assert "error" in await send()
    assert not channel.sent and not channel.sent_files
