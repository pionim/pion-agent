import re
import stat
from pathlib import Path

import pytest
from fakes.channel import FakeChannel
from fakes.model_server import FakeModelServer, reply

from pion_agent.agent import Agent
from pion_agent.channels.base import Attachment
from pion_agent.config import (
    Config,
    ModelInfo,
    ModelRef,
    ProviderConfig,
    resolve_model,
)
from pion_agent.gateway import Gateway
from pion_agent.identity import Identity
from pion_agent.llm import ChatModel
from pion_agent.store import Store


class MediaChannel(FakeChannel):
    downloads = 0

    async def download(self, attachment, dest, *, max_bytes):
        self.downloads += 1
        await super().download(attachment, dest, max_bytes=max_bytes)


@pytest.fixture
async def media(home, request):
    async with FakeModelServer() as server:
        vision = getattr(request, "param", True)
        ref = ModelRef("test", "chat")
        provider = ProviderConfig("test", server.base_url, "KEY", {"chat": ModelInfo(vision=vision)})
        config = Config({"test": provider}, ref, None)
        model = ChatModel([resolve_model(config, {"KEY": "test"}, ref)])
        store = Store(home.state_db)
        channel = MediaChannel()
        channel.files["id"] = b"example"
        identity = Identity(home.pairing_dir, {})
        for user, owner in [("u1", True), ("restricted", False)]:
            code = identity.request_code("fake", user, user, "c1")
            identity.approve("fake", code, owner=owner)
        gateway = Gateway(home, config, store, identity, Agent(home, config, store, model), [channel])
        await gateway.start()
        try:
            yield gateway, channel, server, store
        finally:
            await gateway.stop()
            await model.aclose()
            store.close()


async def deliver(media, kind="image", name="图.png", **kwargs):
    gateway, channel, _, _ = media
    attachment = Attachment(kind, "id", name)
    await channel.inject(kwargs.pop("text", ""), kind=kind, attachments=(attachment,), **kwargs)
    await gateway.wait_idle()


def users(media):
    return [m["content"] for m in media[2].requests[-1]["messages"] if m["role"] == "user"]


async def test_owner_image_reaches_vision_model_as_image_block(media):
    _, _, server, store = media
    server.script(reply("好"))
    await deliver(media)
    text, image = users(media)[-1]
    assert text == {"type": "text", "text": "（图片）"}
    assert image["type"] == "image_url"
    assert image["image_url"]["url"].startswith("data:image/png;base64,")
    session = store.current_session("fake:dm:c1")
    block = store.messages(session.id)[0]["content"][1]
    assert block["type"] == "image_path"
    assert Path(block["path"]).read_bytes() == b"example"


@pytest.mark.parametrize("media", [False], indirect=True)
async def test_owner_image_without_vision_becomes_path_note(media, home):
    media[2].script(reply("好"))
    await deliver(media, text="说明")
    path, = home.inbox_dir.glob("*/*")
    assert users(media)[-1] == f"说明\n[收到图片：{path}]"


async def test_owner_file_is_saved_privately_and_announced(media, home):
    media[2].script(reply("好"))
    await deliver(media, "file", "报告.txt")
    path, = home.inbox_dir.glob("*/*")
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", path.parent.name)
    assert re.fullmatch(r"[a-f0-9]{8}-报告\.txt", path.name)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_bytes() == b"example"
    assert users(media)[-1] == f"[收到文件：{path}]"


async def test_filename_is_sanitized(media, home):
    media[2].script(reply("好"))
    await deliver(media, "file", "../../etc/passwd")
    path, = home.inbox_dir.glob("*/*")
    assert path.resolve().is_relative_to(home.inbox_dir)
    assert path.name.split("-", 1)[1] == "....etcpasswd"


async def test_oversized_attachment_is_refused_with_reason(media, home):
    _, channel, server, store = media
    channel.files["id"] = b"x" * (20 * 1024 * 1024 + 1)
    await deliver(media)
    assert channel.sent == [("c1", "文件太大（上限 20 MB）")]
    assert not server.requests
    assert store.current_session("fake:dm:c1") is None
    assert not list(home.inbox_dir.glob("*/*"))


async def test_restricted_user_attachment_is_refused_and_not_downloaded(media):
    _, channel, server, _ = media
    await deliver(media, user_id="restricted")
    assert channel.sent == [("c1", "受限用户目前只能发送文字。")]
    assert channel.downloads == 0
    assert not server.requests


async def test_only_recent_images_are_expanded(media, home):
    media[2].script(*(reply("好") for _ in range(6)))
    for index in range(6):
        await deliver(media, name=f"{index}.png", text=str(index))
    contents = users(media)
    assert [blocks[0]["text"] for blocks in contents] == list("012345")
    assert [blocks[1]["type"] for blocks in contents] == ["text"] * 2 + ["image_url"] * 4
    for index, blocks in enumerate(contents[:2]):
        path, = home.inbox_dir.glob(f"*/*-{index}.png")
        assert blocks[1]["text"] == f"[图片：{path}]"


async def test_missing_image_file_degrades_to_text(media, home):
    gateway, channel, server, _ = media
    server.script(reply("好"), reply("再见"))
    await deliver(media)
    path, = home.inbox_dir.glob("*/*")
    path.unlink()
    await channel.inject("继续")
    await gateway.wait_idle()
    assert users(media)[0][1] == {"type": "text", "text": f"[图片已不在：{path}]"}
