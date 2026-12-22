import asyncio
import json
import re
import shlex
import sqlite3

import pytest
from fakes.channel import FakeChannel
from fakes.model_server import FakeModelServer, hang, reply, tool_calls
from test_run import configure_model, wait_until

from pion_agent.admin import run_admin
from pion_agent.channels.base import Attachment
from pion_agent.cli.main import build_runtime
from pion_agent.config import update_config
from pion_agent.identity import Identity
from pion_agent.memory import MemoryStore


@pytest.fixture
async def start(home):
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        channel = FakeChannel()
        runtime = None
        gateway = None

        async def begin(groups=None):
            nonlocal runtime, gateway
            if groups is not None:
                update_config(home, "groups", groups)
            runtime = build_runtime(home)
            gateway = runtime.build_gateway([channel])
            await gateway.start()
            return gateway, channel, runtime.identity, model, runtime.store

        try:
            yield begin
        finally:
            if gateway is not None:
                await gateway.stop()
            if runtime is not None:
                await runtime.model.aclose()
                runtime.store.close()


async def group(channel, text, *, chat_id="g1", user_id="u1", addressed=True, **kwargs):
    await channel.inject(
        text, chat_kind="group", chat_id=chat_id, user_id=user_id,
        addressed=addressed, chat_title="测试群",
        display_name={"u1": "小明", "u2": "小红"}[user_id],
        **kwargs,
    )


def approve_group(identity, chat_id="g1"):
    code = identity.request_group_code("fake", chat_id, "测试群")
    assert code is not None
    return identity.approve("fake", code)


def approve_owner(identity):
    code = identity.request_code("fake", "u1", "小明", "home")
    identity.approve("fake", code, owner=True)


def test_pairing_approve_reports_effective_group_access(home):
    update_config(home, "group_defaults", {"toolsets": ["skills", "web"], "skills": ["default"]})
    update_config(home, "groups", {"fake:g1": {"toolsets": ["skills"], "skills": ["specific"]}})
    identity = Identity(home.pairing_dir)
    code = identity.request_group_code("fake", "g1", "群")
    status, output = run_admin(home, ["pairing", "approve", "fake", code])
    assert status == 0
    assert "群工具集：skills\n" in output
    assert "技能：specific\n" in output


async def idle(gateway):
    await asyncio.wait_for(gateway.wait_idle(), 3)


def assert_no_conversations(home):
    with sqlite3.connect(home.state_db) as db:
        assert db.execute("SELECT COUNT(*) FROM sessions").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM messages").fetchone() == (0,)


def tools(payload):
    return {schema["function"]["name"] for schema in payload["tools"]}


def tool_result(payload):
    return json.loads(next(
        message["content"] for message in reversed(payload["messages"])
        if message["role"] == "tool"
    ))


async def test_unaddressed_group_message_is_ignored(start, home):
    gateway, ch, identity, model, _ = await start()
    approve_group(identity)
    await group(ch, "没有提及机器人", addressed=False)
    await idle(gateway)
    assert ch.sent == ch.streams == ch.typing == model.requests == []
    assert_no_conversations(home)


async def test_unapproved_group_gets_code_only(start, home):
    gateway, ch, identity, model, _ = await start()
    await group(ch, "/help")
    await idle(gateway)
    pending, = identity.pending_groups("fake")
    assert (pending.chat_id, pending.title) == ("g1", "测试群")
    assert re.fullmatch(r"[ABCDEFGHJKLMNPQRSTUVWXYZ23456789]{8}", pending.code)
    assert ch.sent == [("g1", (
        f"这个群还没有获得批准。\n配对码：{pending.code}\n请让这台主机的主人执行：\n"
        f"pion-agent pairing approve fake {pending.code}\n配对码 1 小时内有效。"
    ))]
    assert identity.pending() == []
    assert ch.streams == ch.typing == model.requests == []
    assert_no_conversations(home)


async def test_group_code_rate_limited(start, monkeypatch):
    gateway, ch, identity, model, _ = await start()
    now = 1000
    monkeypatch.setattr(identity, "_clock", lambda: now)
    await group(ch, "第一次")
    first, = ch.sent
    now += 599
    await group(ch, "第二次", user_id="u2")
    assert ch.sent == [first]
    now += 1
    await group(ch, "第三次", user_id="u2")
    await idle(gateway)
    assert len(ch.sent) == 2
    assert ch.sent[1] != first
    assert model.requests == []


async def test_approve_group_then_members_get_answers(start):
    gateway, ch, identity, model, store = await start()
    await group(ch, "申请")
    pending, = identity.pending_groups()
    identity.approve("fake", pending.code)
    model.script(reply("答一"), reply("答二"))
    await group(ch, "问题一")
    await group(ch, "问题二", user_id="u2")
    await idle(gateway)
    assert [stream.text for stream in ch.streams] == ["答一", "答二"]
    session = store.current_session("fake:group:g1")
    assert session.role == "restricted"
    assert [m["content"] for m in store.messages(session.id) if m["role"] == "user"] == [
        "[小明] 问题一", "[小红] 问题二",
    ]
    assert identity.approved() == []


async def test_approving_one_group_does_not_approve_another(start):
    gateway, ch, identity, model, store = await start()
    approve_group(identity)
    await group(ch, "其他群先申请", chat_id="g2")
    model.script(reply("批准群答复"))
    await group(ch, "批准群问题")
    await idle(gateway)
    assert [(chat, "配对码：" in text) for chat, text in ch.sent] == [("g2", True)]
    assert [s.text for s in ch.streams] == ["批准群答复"]
    assert len(model.requests) == 1
    assert store.current_session("fake:group:g2") is None


async def test_owner_in_group_runs_restricted(start, home):
    MemoryStore(home, memory_char_limit=2200, user_char_limit=1375).add("memory", "只有主人知道的记忆")
    gateway, ch, identity, model, store = await start()
    approve_owner(identity)
    approve_group(identity)
    model.script(reply("答复"))
    await group(ch, "主人在群里提问")
    await idle(gateway)
    payload, = model.requests
    assert tools(payload).isdisjoint({"terminal", "read_file", "memory", "skill_manage"})
    prompt = payload["messages"][0]["content"]
    assert "受限用户" in prompt
    assert "只有主人知道的记忆" not in prompt
    await group(ch, "", attachments=(Attachment("file", "fake-file", "示例.txt"),))
    assert ch.sent[-1] == ("g1", "受限用户目前只能发送文字。")
    assert len(model.requests) == 1
    assert len(store.messages(store.current_session("fake:group:g1").id)) == 2


async def test_group_toolsets_override(start):
    gateway, ch, identity, model, _ = await start({
        "fake:g1": {"toolsets": ["terminal", "memory", "skills", "unknown"]},
        "fake:g3": {"toolsets": []},
    })
    for chat_id in ("g1", "g2", "g3"):
        approve_group(identity, chat_id)
    model.script(reply("一"), reply("二"), reply("三"))
    for chat_id in ("g1", "g2", "g3"):
        await group(ch, "列出工具", chat_id=chat_id)
        await idle(gateway)
    first, second, third = model.requests
    assert {"terminal", "skill_view"} <= tools(first)
    assert tools(first).isdisjoint({"memory", "skill_manage", "unknown"})
    assert "terminal" not in tools(second)
    assert not third.get("tools")


async def test_group_skill_grant_end_to_end(start, home):
    from test_skills import make_skill

    for name in ("a", "b"):
        make_skill(home.skills_dir, name)
    update_config(home, "group_defaults", {"toolsets": ["web", "skills"], "skills": ["a"]})
    gateway, ch, identity, model, store = await start()
    approve_group(identity)
    approve_owner(identity)
    code = identity.request_code("fake", "u2", "小红", "private")
    identity.approve("fake", code)
    model.script(
        tool_calls(("skill_view", '{"name":"b"}')), reply("技能不可用"),
        reply("授权已更新"), reply("私聊回应"),
    )

    await group(ch, "撤销前的问题")
    await idle(gateway)
    first, result = model.requests
    prompt = first["messages"][0]["content"]
    assert "- a:" in prompt and "- b:" not in prompt
    assert "skill_view" in tools(first) and "skill_manage" not in tools(first)
    assert tool_result(result) == {"error": "Unknown skill"}
    before = store.current_session("fake:group:g1")

    update_config(home, "group_defaults.skills", [])
    await gateway._reload()
    await group(ch, "撤销后的问题")
    await idle(gateway)
    updated = model.requests[2]["messages"]
    assert "- a:" not in updated[0]["content"]
    assert [message["content"] for message in updated if message["role"] == "user"] == [
        "[小明] 撤销后的问题",
    ]
    assert store.current_session("fake:group:g1").id != before.id

    await ch.inject("受限私聊", user_id="u2", chat_id="private")
    await idle(gateway)
    assert tools(model.requests[3]) == {"web_extract"}
    private = store.current_session("fake:dm:private")
    assert store.get_session_data(private.id, "skill_grant") is None


@pytest.mark.parametrize("has_home", [True, False])
async def test_group_approval_request_goes_to_home_chat(start, home, has_home):
    gateway, ch, identity, model, _ = await start({"fake:g1": {"toolsets": ["terminal"]}})
    approve_group(identity)
    if has_home:
        approve_owner(identity)
    target = home.root / "approval-probe"
    target.mkdir()
    command = f"rm -rf {shlex.quote(str(target))}"
    model.script(tool_calls(("terminal", json.dumps({"command": command}))), reply("已处理"))
    await group(ch, "执行命令")
    if has_home:
        await wait_until(lambda: bool(ch.buttons))
        (chat, text, rows, message_id), = ch.buttons
        assert chat == "home" and "rm -rf " in text and target.name in text
        accept = next(button for row in rows for button in row if button.label == "允许一次")
        await ch.click(message_id, accept.data, user_id="u2")
        assert ch.answers[-1][1] == "只有主人可以操作"
        assert target.exists()
        await ch.click(message_id, accept.data)
    await idle(gateway)
    assert ch.sent == []
    result = tool_result(model.requests[-1])
    if has_home:
        assert result["exit_code"] == 0
        assert not target.exists()
    else:
        assert ch.buttons == []
        assert result["status"] == "denied"
        assert target.exists()
    assert [stream.text for stream in ch.streams] == ["已处理"]


async def begin_slow_turn(ch, model):
    started = asyncio.Event()

    async def waiting(request, payload):
        started.set()
        return await hang()(request, payload)

    model.script(waiting)
    await group(ch, "慢请求", user_id="u2")
    await asyncio.wait_for(started.wait(), 3)


async def test_group_commands_permissions(start):
    gateway, ch, identity, model, store = await start()
    approve_group(identity)
    approve_owner(identity)
    model.script(reply("初始答复"))
    await group(ch, "初始请求")
    await idle(gateway)
    session = store.current_session("fake:group:g1")
    for command in ("/reset", "/new", "/compress"):
        sent = len(ch.sent)
        await group(ch, command, user_id="u2")
        assert ch.sent[sent:] == [("g1", "只有主人可以在群里使用这个命令。")]
        assert store.current_session("fake:group:g1") == session
    await group(ch, "/new")
    assert ch.sent[-1] == ("g1", "已开始新会话。")
    assert store.current_session("fake:group:g1").id != session.id
    await group(ch, "/help", user_id="u2")
    assert "你的身份：受限用户" in ch.sent[-1][1]
    await group(ch, "/start", user_id="u2")
    assert "你好，我是 pion-agent" in ch.sent[-1][1]

    await begin_slow_turn(ch, model)
    await group(ch, "/stop", user_id="u2")
    await idle(gateway)
    assert ch.streams[-1].note == "（已中断）"

    await begin_slow_turn(ch, model)
    # 暂时移除主人的身份，让他以另一位普通成员的身份发送命令。
    assert identity.owner_remove("fake", "u1")
    await group(ch, "/stop")
    assert ch.sent[-1] == ("g1", "只有主人可以在群里使用这个命令。")
    assert not ch.streams[-1].finished
    identity.owner_add("fake", "u1")
    await group(ch, "/stop")
    await idle(gateway)
    assert ch.streams[-1].note == "（已中断）"


async def test_revoked_group_stops_answering(start, home):
    gateway, ch, identity, model, store = await start()
    approve_group(identity)
    model.script(reply("答复"))
    await group(ch, "撤销前")
    await idle(gateway)
    await begin_slow_turn(ch, model)
    outside = Identity(home.pairing_dir)
    assert outside.revoke_group("fake", "g1")
    await group(ch, "撤销后")
    await idle(gateway)
    assert len(model.requests) == 2
    assert ch.streams[-1].note == "（已中断）"
    session = store.current_session("fake:group:g1")
    assert "撤销后" not in str(store.messages(session.id))


async def test_drop_chat_interrupts_running_turn(start):
    gateway, ch, identity, model, store = await start()
    approve_group(identity)
    await begin_slow_turn(ch, model)
    await group(ch, "排队请求")
    gateway.drop_chat("fake", "group", "g1")
    await idle(gateway)
    assert len(model.requests) == len(ch.streams) == 1
    assert ch.streams[0].note == "（已中断）"
    session = store.current_session("fake:group:g1")
    assert "排队请求" not in str(store.messages(session.id))


async def test_group_and_dm_sessions_are_separate(start):
    gateway, ch, identity, model, store = await start({
        "fake:g1": {"toolsets": ["session_search"]},
    })
    code = identity.request_code("fake", "u1", "小明", "g1")
    identity.approve("fake", code)
    approve_group(identity)
    model.script(
        reply("私聊答复"), reply("群聊答复"),
        tool_calls(("session_search", '{"query":"quartzsecret"}')), reply("已搜索"),
    )
    await ch.inject("quartzsecret 私聊内容", chat_id="g1")
    await idle(gateway)
    await group(ch, "quartzsecret 群聊内容")
    await idle(gateway)
    dm = store.current_session("fake:dm:g1")
    first_group = store.current_session("fake:group:g1")
    assert dm.id != first_group.id
    assert store.messages(dm.id)[0]["content"] == "quartzsecret 私聊内容"
    identity.owner_add("fake", "u1")
    await group(ch, "/reset")
    await group(ch, "搜索旧会话")
    await idle(gateway)
    result = tool_result(model.requests[-1])
    assert [session["session_id"] for session in result["sessions"]] == [first_group.id]
    assert "私聊内容" not in str(model.requests[-1]["messages"])
