import asyncio
import json

import pytest
import test_gateway
from fakes.channel import FakeChannel
from fakes.model_server import reply
from test_approval import ACTION, buttons, click
from test_gateway import approve, idle

from pion_agent.agent import TurnContext
from pion_agent.approval import ApprovalManager, detect
from pion_agent.channels.base import Button
from pion_agent.cli.main import build_runtime
from pion_agent.config import Config
from pion_agent.identity import Role
from pion_agent.prompts_io import Answer, Prompter
from pion_agent.tools.registry import ToolContext

running = test_gateway.running

ROWS = ((Button("允许一次", "once"), Button("拒绝", "deny")),)
TARGETS = (("fake", "c1"), ("local", "local"))


class NoPromptChannel(FakeChannel):
    can_prompt = False

    def role_of(self, user_id):
        return Role.OWNER if user_id == "owner-api" else Role.RESTRICTED


@pytest.fixture
async def channels(running):
    gateway, remote, identity, *_ = running
    approve(identity, owner=True)
    local = FakeChannel("local")
    api = NoPromptChannel("api")
    for channel in (local, api):
        gateway._channels[channel.name] = channel
        await channel.start(gateway)
    return remote, local, api


async def wait_for_cards(*channels):
    async with asyncio.timeout(1):
        while not all(channel.buttons for channel in channels):
            await asyncio.sleep(0)


async def test_channel_role_overrides_identity(running, channels):
    gateway, remote, identity, server, _, store = running
    _, _, api = channels
    server.script(reply("收到"))
    await api.inject("你好", user_id="unknown")
    await idle(gateway)
    assert api.sent == [] and identity.pending("api") == []
    assert api.streams[0].text == "收到"
    assert store.current_session("api:dm:c1").role == "restricted"
    await remote.inject("你好", user_id="unknown")
    assert "配对码" in remote.sent[0][1]
    assert len(identity.pending("fake")) == len(server.requests) == 1


async def test_ask_returns_undeliverable_when_channel_cannot_prompt(running, channels):
    api = channels[2]
    assert await Prompter(running[0]).ask(
        ("api", "c1"), "请选择", ROWS, timeout=0,
    ) == Answer("undeliverable")
    assert api.buttons == api.sent == []


async def test_ask_first_first_answer_wins(running, channels):
    remote, local, _ = channels
    task = asyncio.create_task(Prompter(running[0]).ask_first(
        TARGETS, "请选择", ROWS, timeout=1,
    ))
    await wait_for_cards(remote, local)
    # 普通文字不算回答，提问保持打开。
    await local.inject("我的回答", chat_id="local")
    assert not task.done()
    await click(local, "允许一次")
    expected = Answer("button", "once")
    closed = "已选择：允许一次"
    # 第二个回调在提问协程被重新调度前就到达。
    await click(remote, "拒绝")
    assert remote.answers[-1][1] == "这条请求已失效"
    assert await task == expected
    assert remote.closed == [(remote.buttons[0][3], "已在别处处理")]
    assert local.closed == [(local.buttons[0][3], closed)]
    await click(remote, "允许一次")
    assert remote.answers[-1][1] == "这条请求已失效"


async def test_ask_first_skips_undeliverable_targets(running, channels):
    remote, _, api = channels
    prompter = Prompter(running[0])
    task = asyncio.create_task(prompter.ask_first(
        (("api", "c1"), ("fake", "c1")), "请选择", ROWS, timeout=1,
    ))
    await wait_for_cards(remote)
    await click(remote, "拒绝")
    assert await task == Answer("button", "deny")
    assert await prompter.ask_first(
        (("missing", "c1"), ("api", "c1")), "请选择", ROWS, timeout=0,
    ) == Answer("undeliverable")
    assert api.buttons == api.sent == []


@pytest.mark.parametrize("outcome", ["timeout", "cancelled"])
async def test_ask_first_timeout_and_cancel(running, channels, outcome):
    remote, local, _ = channels
    cancel = asyncio.Event()
    task = asyncio.create_task(Prompter(running[0]).ask_first(
        TARGETS, "请选择", ROWS, timeout=0 if outcome == "timeout" else 1, cancel=cancel,
    ))
    await wait_for_cards(remote, local)
    if outcome == "cancelled":
        cancel.set()
        await click(local, "允许一次")
        assert local.answers[-1][1] == "这条请求已失效"
    assert await task == Answer(outcome)
    for channel in (remote, local):
        notice = "已超时" if outcome == "timeout" else "已取消"
        assert channel.closed == [(channel.buttons[0][3], notice)]


def approval_check(gateway, home, channel, role):
    config = Config({}, None, None, approvals_timeout=1)
    user = "owner-api" if role is Role.OWNER else "allowed"
    turn = TurnContext(
        f"{channel}:dm:source", channel, "source", role, "发送者", sender_id=user,
    )
    context = ToolContext(turn, 1, home, config, {}, asyncio.Event(), {})
    manager = ApprovalManager(home, config, Prompter(gateway), gateway)
    return manager.check(context, action=ACTION, risk=detect(ACTION, home=home))


async def test_approval_from_cannot_prompt_channel_goes_home(running, channels, home):
    gateway, remote, identity, *_ = running
    _, local, api = channels
    await local.stop()
    del gateway._channels["local"]
    task = asyncio.create_task(approval_check(gateway, home, "api", Role.OWNER))
    await wait_for_cards(remote)
    assert remote.buttons[0][0] == "c1"
    assert [button.label for button in buttons(remote)] == ["允许一次", "拒绝"]
    await click(remote, "允许一次")
    assert await task is True

    identity.owner_remove("fake", "u1")
    assert await approval_check(gateway, home, "api", Role.OWNER) is False
    entries = [json.loads(line) for line in (home.root / "approvals.log").read_text().splitlines()]
    assert [entry["outcome"] for entry in entries] == ["once", "undeliverable"]
    assert api.buttons == api.sent == []
    assert len(remote.buttons) == 1


async def test_approval_mirrors_to_local_when_attached(running, channels, home):
    gateway = running[0]
    remote, local, _ = channels
    task = asyncio.create_task(approval_check(gateway, home, "fake", Role.RESTRICTED))
    await wait_for_cards(remote, local)
    for channel, chat_id in ((remote, "c1"), (local, "local")):
        assert channel.buttons[0][0] == chat_id
        assert [button.label for button in buttons(channel)] == ["允许一次", "拒绝"]
    await click(local, "允许一次")
    await click(remote, "拒绝")
    assert remote.answers[-1][1] == "这条请求已失效"
    assert await task is True
    entry = json.loads((home.root / "approvals.log").read_text())
    assert entry["outcome"] == "once"
    assert remote.closed == [(remote.buttons[0][3], "已在别处处理")]


async def test_clarify_unavailable_when_channel_cannot_prompt(running, home):
    server = running[3]
    home.config_file.write_text(
        f"providers: {{fake: {{base_url: {server.base_url}, api_key_env: TEST_KEY}}}}\n"
        "models: {chat: {provider: fake, model: 测试模型}}\n"
        "tools: {owner: [clarify]}\n",
    )
    home.env_file.write_text("TEST_KEY=local-test-key\n", encoding="utf-8")
    runtime = build_runtime(home)
    remote, api = FakeChannel(), NoPromptChannel("api")
    approve(runtime.identity, owner=True)
    gateway = runtime.build_gateway([remote, api])
    server.script(reply("可以"), reply("可以"))
    await gateway.start()
    try:
        await api.inject("入口问题", user_id="owner-api")
        await remote.inject("主对话问题")
        await idle(gateway)
    finally:
        await gateway.stop()
        await runtime.aclose()
        runtime.store.close()
    schemas = {
        request["messages"][-1]["content"]: request.get("tools", [])
        for request in server.requests
    }
    assert schemas.keys() == {"入口问题", "主对话问题"}
    assert schemas["入口问题"] == []
    assert [tool["function"]["name"] for tool in schemas["主对话问题"]] == ["clarify"]


async def test_approval_redacts_access_key_and_protects_key_file(running, home):
    gateway, remote, identity, *_ = running
    approve(identity, owner=True)
    secret = "bak_" + "a" * 43
    action = f"printf {secret} > '{home.root / 'api_keys.json'}'"
    risk = detect(action, home=home)
    assert risk is not None and risk.key == "self_modify"
    config = Config({}, None, None, approvals_mode="off", approvals_timeout=1)
    turn = TurnContext("fake:dm:c1", "fake", "c1", Role.OWNER, "主人")
    ctx = ToolContext(turn, 1, home, config, {}, asyncio.Event(), {})
    manager = ApprovalManager(home, config, Prompter(gateway), gateway)
    task = asyncio.create_task(manager.check(ctx, action=action, risk=risk))
    await wait_for_cards(remote)
    assert secret not in remote.buttons[0][1]
    await click(remote, "拒绝")
    assert await task is False
    entry = json.loads((home.root / "approvals.log").read_text())
    assert secret not in entry["action"] and "***" in entry["action"]
