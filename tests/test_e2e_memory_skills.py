import json
from contextlib import asynccontextmanager
from io import StringIO

from fakes.model_server import FakeModelServer, reply, tool_calls
from test_run import configure_model

from pion_agent.channels.local import LocalChannel
from pion_agent.cli.main import build_runtime
from pion_agent.compaction import SUMMARY_PREFIX
from pion_agent.config import update_config
from pion_agent.identity import Role

_SKILL_BODY = "先汇总已完成事项，再记录下周计划。"
_SKILL = f"---\nname: weekly-report\ndescription: 编写周报\n---\n{_SKILL_BODY}"


@asynccontextmanager
async def local_session(home, lines, *, restricted=False):
    runtime = build_runtime(home)
    output = StringIO()
    channel = LocalChannel(StringIO("\n".join(lines) + "\n"), output)
    if restricted:
        # 用本地输入输出传送已获批准的渠道用户消息，身份仍由真实网关判定。
        channel.name = "pion"
        code = runtime.identity.request_code(channel.name, "local", "访客", "local")
        assert code is not None
        runtime.identity.approve(channel.name, code)
    gateway = runtime.build_gateway([channel])
    try:
        await gateway.start()
        if restricted:
            assert gateway.role_of(channel.name, "local") is Role.RESTRICTED
        await channel.run(wait_idle=gateway.wait_idle)
        yield runtime, output.getvalue()
    finally:
        await gateway.stop()
        await runtime.aclose()
        runtime.store.close()


def system_prompt(request):
    system, *_ = request["messages"]
    assert system["role"] == "system"
    return system["content"]


def tool_results(request):
    return [json.loads(message["content"]) for message in request["messages"]
            if message["role"] == "tool"]


def call(tool_name, **arguments):
    return tool_name, json.dumps(arguments, ensure_ascii=False)


async def test_remembers_across_sessions(home):
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        model.script(
            tool_calls(call("memory", action="add", target="user", content="主人的猫叫年糕")),
            reply("记住了"),
            reply("你的猫叫年糕"),
        )
        async with local_session(home, ["记住我猫的名字", "/reset", "我的猫叫什么"]):
            assert len(model.requests) == 3
            first, after_tool, new_session = model.requests
            assert "年糕" not in system_prompt(first)
            assert system_prompt(after_tool) == system_prompt(first)
            assert tool_results(after_tool)[-1]["entries"] == ["主人的猫叫年糕"]
            assert "主人的猫叫年糕" in system_prompt(new_session)


async def test_creates_then_uses_skill(home):
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        model.script(
            tool_calls(call("skill_manage", action="create", name="weekly-report", content=_SKILL)),
            reply("已创建"),
            tool_calls(call("skill_view", name="weekly-report")),
            reply("已读取"),
        )
        async with local_session(home, ["保存周报技能", "/reset", "读取周报技能"]):
            assert len(model.requests) == 4
            first, created, new_session, viewed = model.requests
            assert "weekly-report" not in system_prompt(first)
            assert system_prompt(created) == system_prompt(first)
            assert tool_results(created)[-1]["ok"] is True
            assert "weekly-report" in system_prompt(new_session)
            assert _SKILL_BODY not in system_prompt(new_session)
            assert tool_results(viewed)[-1]["content"] == _SKILL


async def test_searches_previous_session(home):
    sentence = "桂花糯米团是周五的茶点。"
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        model.script(reply("收到"), tool_calls(call("session_search", query="桂花糯米团")), reply("找到了"))
        async with local_session(home, [sentence, "/reset", "搜索以前的茶点"]):
            assert len(model.requests) == 3
            result, = tool_results(model.requests[-1])
            session, = result["sessions"]
            match, = session["matches"]
            assert session["channel"] == "local"
            assert match["role"] == "user"
            assert sentence in match["snippet"]


async def test_long_conversation_survives_small_window(home):
    summary = "主人正在逐轮记录本周工作。"
    turns = [f"第 {index} 轮 " + "详细工作记录。" * 65 for index in range(1, 9)]

    async def respond(request, payload):
        if "tools" not in payload:
            return await reply(summary)(request, payload)
        user = payload["messages"][-1]["content"]
        # 假服务固定返回的 5 token 用量不适用于长输入，让 Agent 自行估算。
        return await reply(f"已收到第 {user.split()[1]} 轮")(
            request, {**payload, "stream_options": None},
        )

    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        model.script(*([respond] * (2 * len(turns))))
        update_config(home, "providers.local.models.test.context_window", 2000)
        async with local_session(home, turns) as (runtime, output):
            assert output.splitlines() == [f"已收到第 {i} 轮" for i in range(1, 9)]
            session = runtime.store.current_session("local:dm:local")
            assert runtime.store.latest_checkpoint(session.id).summary == summary
            history = runtime.store.messages(session.id)
            assert [item["content"] for item in history if item["role"] == "user"] == turns
            chat_requests = [request for request in model.requests if "tools" in request]
            assert len(chat_requests) == len(turns)
            assert any(
                item["content"] == SUMMARY_PREFIX + summary
                for request in chat_requests for item in request["messages"]
                if item["role"] == "user"
            )


async def test_restricted_user_gets_no_memory_no_skill_manage(home):
    home.memories_dir.mkdir(exist_ok=True)
    home.user_file.write_text("主人的猫叫年糕")
    update_config(home, "tools.restricted", ["memory", "skills"])
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        model.script(
            tool_calls(
                call("memory", action="add", target="user", content="未授权写入"),
                call("skill_manage", action="create", name="weekly-report", content=_SKILL),
            ),
            reply("明白"),
        )
        async with local_session(home, ["试用工具"], restricted=True):
            assert len(model.requests) == 2
            assert "主人的猫叫年糕" not in system_prompt(model.requests[0])
            names = {tool["function"]["name"] for tool in model.requests[0]["tools"]}
            assert {"skills_list", "skill_view"} <= names
            assert names.isdisjoint({"memory", "skill_manage"})
            assert tool_results(model.requests[-1]) == [
                {"error": f"Tool not available in this conversation: {name}"}
                for name in ("memory", "skill_manage")
            ]
            assert home.user_file.read_text() == "主人的猫叫年糕"
            assert not (home.skills_dir / "weekly-report").exists()
