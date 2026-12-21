import asyncio
import json
import shlex
import socket
from contextlib import asynccontextmanager
from itertools import count

import httpx
import pytest
from fakes.feishu_server import FakeFeishu
from fakes.model_server import FakeModelServer, reply, tool_calls
from fakes.telegram_server import FakeTelegram
from test_run import configure_model, running, wait_until

from pion_agent.channels.registry import build_channels
from pion_agent.cli.main import build_runtime, main
from pion_agent.config import set_secret, update_config
from pion_agent.identity import Role


def configure_telegram(home, telegram):
    update_config(home, "channels.telegram.enabled", True)
    update_config(home, "channels.telegram.api_base", telegram.api_base)
    set_secret(home, "TELEGRAM_BOT_TOKEN", telegram.token)


def configure_feishu(home, feishu, *, mode="webhook"):
    update_config(home, "channels.feishu.enabled", True)
    update_config(home, "channels.feishu.api_base", feishu.base_url)
    update_config(home, "channels.feishu.mode", mode)
    set_secret(home, "FEISHU_APP_ID", feishu.app_id)
    set_secret(home, "FEISHU_APP_SECRET", feishu.app_secret)
    set_secret(home, "FEISHU_VERIFICATION_TOKEN", "test-webhook-verification")


@pytest.fixture
async def platforms(home, monkeypatch):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    async with FakeModelServer() as model, FakeTelegram() as telegram, FakeFeishu() as feishu:
        configure_model(home, model.base_url)
        yield model, telegram, feishu


@asynccontextmanager
async def gateway_for(home):
    runtime = build_runtime(home)
    channels = build_channels(home, runtime.config, runtime.secrets)
    gateway = runtime.build_gateway(channels)
    try:
        await gateway.start()
        yield runtime, gateway
    finally:
        await gateway.stop()
        await runtime.aclose()
        runtime.store.close()


def approve(channel, code, *, owner=False):
    args = ["--profile", "default", "pairing", "approve", channel, code]
    assert main([*args, "--owner"] if owner else args) == 0


def telegram_group(telegram, text, *, addressed=True):
    mention = f"@{telegram.bot['username']}"
    fields = {}
    if addressed:
        text = f"{mention} {text}"
        fields["entities"] = [{"type": "mention", "offset": 0, "length": len(mention)}]
    return telegram.push_text(-101, 42, text, chat_kind="supergroup", **fields)


async def pair_telegram(runtime, telegram):
    telegram.push_text(11, 11, "初次私聊")
    await wait_until(lambda: len(telegram.messages) == 1)
    pending, = runtime.identity.pending("telegram")
    assert pending.code in telegram.messages[0]["text"]
    approve("telegram", pending.code, owner=True)
    assert runtime.identity.role("telegram", "11") is Role.OWNER


class FeishuWebhook:
    def __init__(self, home):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        update_config(home, "channels.feishu.webhook.port", port)
        self.url = f"http://127.0.0.1:{port}/feishu/webhook"
        self.ids = count(1)

    async def send(self, event_type, body):
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.post(self.url, json={
                "schema": "2.0",
                "header": {"event_type": event_type, "event_id": str(next(self.ids)),
                           "token": "test-webhook-verification"},
                "event": body,
            })
        assert response.status_code == 200
        return response.json()

    async def text(self, text, *, group=False, addressed=False):
        assert not addressed or group
        return await self.send("im.message.receive_v1", {
            "sender": {"sender_id": {"open_id": "ou_guest" if group else "ou_owner"},
                       "sender_type": "user"},
            "message": {
                "message_id": f"om_input_{next(self.ids)}",
                "chat_id": "oc_group" if group else "oc_dm",
                "chat_type": "group" if group else "p2p", "message_type": "text",
                "content": json.dumps({"text": f"@_user_1 {text}" if addressed else text}),
                "mentions": [{"key": "@_user_1", "id": {"open_id": "ou_bot"}, "name": "机器人"}]
                if addressed else [],
            },
        })

    async def click(self, message_id, data):
        return await self.send("card.action.trigger", {
            "operator": {"open_id": "ou_owner"},
            "action": {"value": {"data": data}},
            "context": {"open_chat_id": "oc_dm", "open_message_id": message_id},
        })


def card(message):
    return json.loads(message["body"]["content"])


async def pair_feishu(runtime, feishu, webhook):
    await webhook.text("初次私聊")
    await wait_until(lambda: len(feishu.messages) == 1)
    pending, = runtime.identity.pending("feishu")
    assert pending.code in card(feishu.messages[0])["elements"][0]["content"]
    approve("feishu", pending.code, owner=True)
    assert runtime.identity.role("feishu", "ou_owner") is Role.OWNER


def call(name, **arguments):
    return name, json.dumps(arguments, ensure_ascii=False)


def script_approval(model, target):
    target.mkdir()
    (target / "item").write_text("待删除")
    model.script(tool_calls(call("terminal", command=f"rm -rf {shlex.quote(str(target))}")),
                 reply("已完成删除"))


async def test_telegram_dm_pair_approve_owner_chat(home, platforms):
    model, telegram, _ = platforms
    configure_telegram(home, telegram)
    model.script(reply("前半后半", chunks=["前半", "后半"]))
    async with gateway_for(home) as (runtime, gateway):
        await pair_telegram(runtime, telegram)
        assert model.requests == []
        telegram.push_text(11, 11, "开始对话")
        await wait_until(lambda: bool(telegram.calls["editMessageText"]))
        await gateway.wait_idle()
        pairing, answer = telegram.messages
        assert answer["chat"]["id"] == pairing["chat"]["id"] == 11
        assert len(telegram.calls["sendMessage"]) == 2
        assert telegram.calls["sendMessage"][-1]["text"] == "前半"
        assert all(edit["message_id"] == answer["message_id"]
                   for edit in telegram.calls["editMessageText"])
        assert answer["text"] == "前半后半"
        assert model.requests[0]["messages"][-1]["content"] == "开始对话"


async def test_telegram_group_flow(home, platforms):
    model, telegram, _ = platforms
    configure_telegram(home, telegram)
    model.script(reply("群里好"))
    async with gateway_for(home) as (runtime, gateway):
        telegram_group(telegram, "初次提问")
        await wait_until(lambda: len(telegram.messages) == 1)
        pending, = runtime.identity.pending_groups("telegram")
        assert pending.code in telegram.messages[0]["text"]
        assert model.requests == []
        approve("telegram", pending.code)
        ignored_id = telegram_group(telegram, "无关闲聊二", addressed=False)
        await wait_until(lambda: any(poll.get("offset", 0) > ignored_id
                                     for poll in telegram.calls["getUpdates"]))
        assert model.requests == []
        assert len(telegram.calls["sendMessage"]) == 1
        assert not telegram.calls["sendChatAction"]
        assert runtime.store.current_session("telegram:group:-101") is None
        telegram_group(telegram, "请回答")
        # 群写入之间需间隔 3 秒，配对回复与输入状态都占用写入时隙。
        async with asyncio.timeout(12):
            while len(telegram.messages) < 2:
                await asyncio.sleep(0.01)
        await gateway.wait_idle()
        assert telegram.messages[-1]["chat"]["id"] == -101
        assert telegram.messages[-1]["text"] == "群里好"
        request, = model.requests
        assert "请回答" in request["messages"][-1]["content"]
        assert all("无关闲聊" not in str(message) for message in request["messages"])
        assert all(tool["function"]["name"] not in {"terminal", "memory", "skill_manage"}
                   for tool in request.get("tools", []))


async def test_telegram_approval_buttons(home, platforms):
    model, telegram, _ = platforms
    configure_telegram(home, telegram)
    target = home.root / "telegram-delete"
    script_approval(model, target)
    async with gateway_for(home) as (runtime, gateway):
        await pair_telegram(runtime, telegram)
        telegram.push_text(11, 11, "删除测试目录")
        await wait_until(lambda: any("reply_markup" in message for message in telegram.messages))
        prompt, = [message for message in telegram.messages if "reply_markup" in message]
        button, = [button for row in prompt["reply_markup"]["inline_keyboard"] for button in row
                   if button["text"] == "允许一次"]
        assert target.is_dir()
        telegram.push_callback(11, 11, prompt["message_id"], button["callback_data"])
        await wait_until(lambda: any(m.get("text") == "已完成删除" for m in telegram.messages))
        await gateway.wait_idle()
        assert not target.exists()
        closed, = [m for m in telegram.messages if m["message_id"] == prompt["message_id"]]
        assert not closed.get("reply_markup", {}).get("inline_keyboard")
        assert telegram.calls["answerCallbackQuery"]


async def test_feishu_dm_and_group_flow(home, platforms):
    model, _, feishu = platforms
    configure_feishu(home, feishu)
    webhook = FeishuWebhook(home)
    model.script(reply("飞书私聊", chunks=["飞书", "私聊"]), reply("飞书群里好"))
    async with gateway_for(home) as (runtime, gateway):
        await pair_feishu(runtime, feishu, webhook)
        assert model.requests == []
        await webhook.text("开始飞书对话")
        await wait_until(lambda: bool(feishu.updates))
        await gateway.wait_idle()
        _, dm = feishu.messages
        assert dm["chat_id"] == "oc_dm"
        assert card(dm)["elements"][0]["content"] == "飞书"
        assert feishu.updates[-1][0] == dm["message_id"]
        assert feishu.updates[-1][1]["elements"][0]["content"] == "飞书私聊"
        await webhook.text("初次群消息", group=True, addressed=True)
        await wait_until(lambda: len(feishu.messages) == 3)
        pending, = runtime.identity.pending_groups("feishu")
        assert pending.code in card(feishu.messages[-1])["elements"][0]["content"]
        assert len(model.requests) == 1
        approve("feishu", pending.code)
        await webhook.text("不带提及的闲聊", group=True)
        assert runtime.store.current_session("feishu:group:oc_group") is None
        await webhook.text("群里请回答", group=True, addressed=True)
        await wait_until(lambda: len(feishu.messages) >= 4)
        await gateway.wait_idle()
        assert len(feishu.messages) == 4
        assert feishu.messages[-1]["chat_id"] == "oc_group"
        assert card(feishu.messages[-1])["elements"][0]["content"] == "飞书群里好"
        _, group_request = model.requests
        assert "群里请回答" in group_request["messages"][-1]["content"]
        assert "不带提及的闲聊" not in str(group_request["messages"])


async def test_feishu_card_button_approval(home, platforms):
    model, _, feishu = platforms
    configure_feishu(home, feishu)
    webhook = FeishuWebhook(home)
    target = home.root / "feishu-delete"
    script_approval(model, target)
    async with gateway_for(home) as (runtime, gateway):
        await pair_feishu(runtime, feishu, webhook)
        await webhook.text("删除飞书测试目录")
        await wait_until(lambda: len(feishu.messages) == 2)
        prompt = feishu.messages[-1]
        actions = card(prompt)["elements"][1]["actions"]
        button, = [button for button in actions if button["text"]["content"] == "允许一次"]
        assert target.is_dir()
        response = await webhook.click(prompt["message_id"], button["value"]["data"])
        assert response == {}
        await wait_until(lambda: len(feishu.messages) == 3)
        await gateway.wait_idle()
        assert not target.exists()
        assert card(feishu.messages[-1])["elements"][0]["content"] == "已完成删除"
        closed, = [update for mid, update in feishu.updates if mid == prompt["message_id"]]
        assert [element["tag"] for element in closed["elements"]] == ["markdown"]


async def test_two_channels_same_owner_share_memory_not_sessions(home, platforms):
    model, telegram, feishu = platforms
    configure_telegram(home, telegram)
    configure_feishu(home, feishu)
    webhook = FeishuWebhook(home)
    memory = "我偏爱桂花茶"
    model.script(tool_calls(call("memory", action="add", target="user", content=memory)),
                 reply("已记下"), reply("飞书收到"), reply("回到 Telegram"))
    async with gateway_for(home) as (runtime, gateway):
        await pair_telegram(runtime, telegram)
        await pair_feishu(runtime, feishu, webhook)
        telegram.push_text(11, 11, "电报对话独有句")
        await wait_until(lambda: len(telegram.messages) == 2)
        await gateway.wait_idle()
        assert home.user_file.read_text().strip() == memory
        await webhook.text("飞书对话独有句")
        await wait_until(lambda: len(feishu.messages) == 2)
        await gateway.wait_idle()
        telegram.push_text(11, 11, "电报再次提问")
        await wait_until(lambda: len(telegram.messages) == 3)
        await gateway.wait_idle()
        first, after_tool, on_feishu, back_on_telegram = model.requests
        assert memory not in first["messages"][0]["content"]
        assert telegram.messages[1]["text"] == "已记下"
        assert any(message["role"] == "tool" for message in after_tool["messages"])
        assert memory in on_feishu["messages"][0]["content"]
        assert "电报对话独有句" not in str(on_feishu["messages"])
        assert "飞书对话独有句" in on_feishu["messages"][-1]["content"]
        assert "飞书对话独有句" not in str(back_on_telegram["messages"])
        assert any(message["content"] == "电报对话独有句" for message in back_on_telegram["messages"])


async def test_telegram_run_points_to_telegram_owner_pairing(home, platforms, capsys):
    _, telegram, _ = platforms
    configure_telegram(home, telegram)
    async with running(build_runtime(home)):
        await wait_until(lambda: bool(telegram.calls["getUpdates"]))
        output = capsys.readouterr().out
        assert "pion-agent pairing approve telegram <配对码> --owner" in output
        assert "pairing approve pion" not in output
