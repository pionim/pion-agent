import asyncio
import shutil
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from pion_agent.agent import TurnContext
from pion_agent.config import load_config, update_config
from pion_agent.errors import UserFacingError
from pion_agent.gateway import CommandTable
from pion_agent.hooks import HookBus
from pion_agent.identity import Role
from pion_agent.plugins.loader import load_plugins
from pion_agent.tools import build_registry
from pion_agent.tools.registry import ToolContext

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def production_load(home):
    update_config(home, "plugins.enabled", ["hello"])
    registry = build_registry()
    result, = load_plugins(
        home, load_config(home), {},
        registry=registry, hooks=HookBus(), commands=CommandTable(),
    )
    return result, registry


async def test_load_hello_and_call_tool(tmp_path):
    from pion_agent.plugins.testing import load_plugin

    h = load_plugin(EXAMPLES / "plugins/hello", home=tmp_path)
    assert set(h.tools) == {"hello"} and set(h.commands) == {"hello"}
    assert await h.call_tool("hello", {"name": "小王"}) == "你好，小王！"
    assert await h.run_command("hello", "小李", role=Role.OWNER) == "你好，小李！"
    assert await h.run_command("hello", role=Role.RESTRICTED) == "只有主人可以使用这个命令。"
    assert len(h.hooks["turn_end"]) == 1
    assert callable(h.hooks["turn_end"][0])
    assert h.channels == {}
    assert h.data_dir == tmp_path / "plugins/hello/data"
    assert h.data_dir.is_dir()


async def test_group_writable_source_is_loaded_from_safe_copy(tmp_path):
    from pion_agent.plugins.testing import load_plugin

    source = tmp_path / "sources/hello"
    shutil.copytree(EXAMPLES / "plugins/hello", source)
    source.parent.chmod(0o775)
    source.chmod(0o775)
    entry = source / "plugin.py"
    nested = source / "code"
    nested.mkdir()
    nested.chmod(0o775)
    entry.rename(nested / "plugin.py")
    (nested / "plugin.py").chmod(0o664)
    manifest = source / "plugin.yaml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace("entry: plugin.py", "entry: code/plugin.py"),
        encoding="utf-8",
    )

    harness = load_plugin(source, home=tmp_path / "home")

    assert await harness.call_tool("hello", {"name": "小王"}) == "你好，小王！"
    installed = harness.data_dir.parent
    for path in (installed, installed / "code", installed / "code/plugin.py"):
        assert stat.S_IMODE(path.stat().st_mode) & 0o022 == 0
    assert stat.S_IMODE(source.stat().st_mode) == 0o775
    assert stat.S_IMODE((nested / "plugin.py").stat().st_mode) == 0o664


def test_group_writable_installed_plugin_is_rejected(home):
    directory = home.plugins_dir / "hello"
    shutil.copytree(EXAMPLES / "plugins/hello", directory)
    directory.chmod(0o775)

    result, registry = production_load(home)

    assert not result.ok
    assert "插件目录 可被组内用户或其他用户写入" in result.problem
    assert registry.get("hello") is None


def test_world_writable_source_is_rejected(tmp_path):
    from pion_agent.plugins.testing import load_plugin

    source = tmp_path / "hello"
    shutil.copytree(EXAMPLES / "plugins/hello", source)
    source.chmod(0o777)
    home = tmp_path / "home"

    with pytest.raises(UserFacingError, match="插件目录.*其他用户写入"):
        load_plugin(source, home=home)
    assert not (home / "plugins/hello").exists()


def test_undeclared_registration_fails_like_production(home):
    directory = home.plugins_dir / "hello"
    directory.mkdir()
    source = EXAMPLES / "plugins/hello"
    (directory / "plugin.py").write_bytes((source / "plugin.py").read_bytes())
    (directory / "plugin.yaml").write_text(
        'name: hello\nversion: "1"\ndescription: Test\napi_version: 1\nprovides: {tools: []}\n',
    )
    result, registry = production_load(home)
    assert not result.ok
    assert "未声明的工具：hello" in result.problem
    assert registry.get("hello") is None

    from pion_agent.plugins.testing import load_plugin

    with pytest.raises(UserFacingError) as error:
        load_plugin(directory, home=home.root)
    assert str(error.value) == result.problem


async def test_config_and_secrets_reach_the_plugin(tmp_path):
    directory = tmp_path / "sample"
    directory.mkdir()
    (directory / "plugin.yaml").write_text(
        'name: sample\nversion: "1"\ndescription: Test\napi_version: 1\n'
        'provides: {commands: [inspect_context]}\nrequires: {env: [X_TOKEN]}\n',
    )
    (directory / "plugin.py").write_text(
        'import json\n'
        'def register(ctx):\n'
        '    async def inspect(command):\n'
        '        return json.dumps([dict(ctx.config), dict(ctx.secrets)])\n'
        '    ctx.register_command("inspect_context", "Inspect context", inspect)\n',
    )

    from pion_agent.plugins.testing import load_plugin

    h = load_plugin(directory, home=tmp_path / "home", config={"a": 1},
                    secrets={"X_TOKEN": "s", "OTHER": "o"})
    assert await h.run_command("inspect_context") == '[{"a": 1}, {"X_TOKEN": "s"}]'


async def test_unknown_tool_and_bad_arguments(home, tmp_path):
    source = EXAMPLES / "plugins/hello"
    directory = home.plugins_dir / "hello"
    directory.mkdir()
    for name in ("plugin.py", "plugin.yaml"):
        (directory / name).write_bytes((source / name).read_bytes())
    result, registry = production_load(home)
    assert result.ok
    turn = TurnContext("local:dm:test", "local", "test", Role.OWNER, "Tester")
    ctx = ToolContext(turn, 1, home, load_config(home), {}, asyncio.Event(), {})
    expected = await registry.dispatch("hello", "{}", ctx, frozenset({"plugin:hello"}))
    assert expected == '{"error": "Missing required argument: name"}'

    from pion_agent.plugins.testing import load_plugin

    h = load_plugin(source, home=tmp_path / "harness")
    with pytest.raises(KeyError, match="nosuch"):
        await h.call_tool("nosuch", {})
    assert await h.call_tool("hello", {}) == expected


def test_load_does_not_touch_real_home(tmp_path, monkeypatch):
    real_home = tmp_path / "real-home"
    real_home.mkdir()
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.delenv("PION_AGENT_HOME", raising=False)

    from pion_agent.plugins.testing import load_plugin

    h = load_plugin(EXAMPLES / "plugins/hello", home=tmp_path / "isolated")
    assert h.data_dir.is_relative_to(tmp_path / "isolated")
    assert list(real_home.iterdir()) == []


def test_existing_plugin_data_is_not_copied(tmp_path):
    from shutil import copytree

    from pion_agent.plugins.testing import load_plugin

    source = tmp_path / "hello"
    copytree(EXAMPLES / "plugins/hello", source)
    (source / "data").mkdir()
    (source / "data/turns.log").write_text("旧数据\n", encoding="utf-8")

    h = load_plugin(source, home=tmp_path / "home")
    assert list(h.data_dir.iterdir()) == []


async def test_platform_contract(tmp_path, caplog):
    from pion_agent.gateway import Gateway
    from pion_agent.plugins.api import (
        DROP,
        DeliveryPart,
        DeliveryReceipt,
        PartialDeliveryError,
    )
    from pion_agent.plugins.testing import load_plugin
    from pion_agent.tools.messaging import _send_message

    source = tmp_path / "sample"
    source.mkdir()
    (source / "plugin.yaml").write_text(
        'name: sample\nversion: "1"\ndescription: Test\napi_version: 1\n'
        'provides: {channels: [sample]}\nrequires: {env: [SAMPLE_TOKEN]}\n'
        'settings: [room]\n',
    )
    (source / "plugin.py").write_text(
        """
from pion_agent.plugins.api import DeliveryReceipt, InboundMessage, PluginChannel, Sender

class Sample(PluginChannel):
    name = "sample"

    async def start(self, handler):
        await handler.on_message(InboundMessage(
            self.name, "event", self.room, "dm", Sender("user", "Tester"), "hello",
        ))

    async def stop(self):
        pass

    async def start_stream(self, chat_id):
        raise NotImplementedError

    async def check(self):
        return self.room

    async def deliver(self, chat_id, parts):
        assert chat_id == self.room
        return DeliveryReceipt(tuple(part.caption != "fail" and part.text != "fail" for part in parts))

def register(ctx):
    def factory(settings):
        assert dict(settings.config) == {"room": "test"}
        assert dict(settings.secrets) == {"SAMPLE_TOKEN": "token"}
        channel = Sample()
        channel.room = settings.config["room"]
        return channel
    ctx.register_platform("sample", factory)
""",
    )
    harness = load_plugin(
        source, home=tmp_path / "home", config={"room": "test", "other": 1},
        secrets={"SAMPLE_TOKEN": "token", "OTHER": "hidden"},
    )
    parts = (
        DeliveryPart("text", text="reply"),
        DeliveryPart("file", path=tmp_path / "one", caption="fail"),
        DeliveryPart("image", path=tmp_path / "two"),
    )
    async with harness.platform("sample") as fixture:
        assert [message.text for message in fixture.messages] == ["hello"]
        assert await fixture.deliver("test", parts) == DeliveryReceipt((True, False, True))
        fixture.channel.language = "en"
        await fixture.channel.send_text("test", "reply")
        await fixture.channel.send_file("test", tmp_path / "one", "ok")
        with pytest.raises(UserFacingError, match="Channel delivery failed"):
            await fixture.channel.send_text("test", "fail")
        with pytest.raises(UserFacingError, match="Channel delivery failed"):
            await fixture.channel.send_file("test", tmp_path / "one", "fail")

        gateway = Gateway.__new__(Gateway)
        gateway._channels = {"sample": fixture.channel}
        assert await gateway.deliver("sample", "test", parts) == DeliveryReceipt((True, False, True))

        gateway._hooks = HookBus()

        async def drop_text(event):
            return DROP

        gateway._hooks.register("pre_send", drop_text, source="test")
        assert await gateway.deliver("sample", "test", parts) == DeliveryReceipt((False, False, True))

        files = [str(part.path) for part in parts[1:]]
        for path in files:
            Path(path).touch()
        ctx = ToolContext(
            TurnContext("sample:dm:test", "sample", "test", Role.OWNER, "Tester"),
            1, harness._home, replace(harness._config, language="en"), {},
            asyncio.Event(), {"gateway": gateway},
        )
        args = {"text": "fail", "files": files}
        unconfirmed = "File delivery could not be confirmed. Check whether it arrived before retrying."
        result = await _send_message(args, ctx)
        assert result == {
            "sent": [files[1]],
            "errors": [{"path": files[0], "error": unconfirmed}],
        }

        async def invalid_receipt(chat_id, parts):
            return DeliveryReceipt(())

        fixture.channel.deliver = invalid_receipt
        with pytest.raises(ValueError, match="逐项对应"):
            await fixture.deliver("test", parts)

        assert await _send_message(args, ctx) == {
            "sent": [], "errors": [{"path": path, "error": unconfirmed} for path in files],
        }
        assert "InvalidDeliveryReceipt" in caplog.text

        async def broken_batch(chat_id, parts):
            raise RuntimeError("sensitive details")

        fixture.channel.deliver = broken_batch
        assert await _send_message(args, ctx) == {
            "sent": [], "errors": [{"path": path, "error": unconfirmed} for path in files],
        }
        assert "RuntimeError" in caplog.text
        assert "sensitive details" not in caplog.text

        async def interrupted_batch(chat_id, parts):
            raise PartialDeliveryError(DeliveryReceipt((True, False)))

        fixture.channel.deliver = interrupted_batch
        assert await _send_message(args, ctx) == {
            "sent": [files[0]],
            "errors": [{"path": files[1], "error": unconfirmed}],
        }
        assert "投递中断" in caplog.text


def test_platform_factory_validation_in_english(home):
    from pion_agent.config import Config
    from pion_agent.plugins.api import PluginContext
    from pion_agent.plugins.manifest import Manifest

    manifest = Manifest("sample", "1", "Test", 1, "", (), (), ("sample",), (), ())
    config = Config({}, None, None, language="en")
    with pytest.raises(ValueError, match="The platform factory must be callable"):
        PluginContext(manifest, home, config, {}).register_platform("sample", None)

    ctx = PluginContext(manifest, home, config, {})
    ctx.register_platform("sample", lambda settings: object())
    factory = ctx._pending["渠道"]["sample"]
    with pytest.raises(ValueError, match="The platform factory must return a PluginChannel or None"):
        factory(home, config, {})
