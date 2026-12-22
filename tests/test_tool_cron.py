import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from pion_agent.agent import TurnContext
from pion_agent.config import Config
from pion_agent.cron.jobs import JobStore, Origin
from pion_agent.identity import Role
from pion_agent.tools import build_registry
from pion_agent.tools.registry import ToolContext, toolsets_for_turn

OWNER = TurnContext("fake:dm:owner", "fake", "owner", Role.OWNER, "主人", "u1")
RESTRICTED = TurnContext("fake:dm:user", "fake", "user", Role.RESTRICTED, "访客", "u2")
GROUP = replace(OWNER, conversation_key="fake:group:team", chat_id="team", chat_kind="group")
LOCAL = replace(OWNER, conversation_key="local:dm:local", channel="local", chat_id="local")


@pytest.fixture
def cron_tool(home):
    store = JobStore(home.cron_dir)
    registry = build_registry()
    gateway = SimpleNamespace(home_chat=lambda: ("fake", "primary"))
    config = Config(
        {}, None, None, timezone="Asia/Ho_Chi_Minh",
        restricted_toolsets=frozenset({"cron"}), group_toolsets={"fake:team": frozenset({"cron"})},
    )

    def context(turn, **options):
        return ToolContext(
            turn, 1, home, replace(config, **options), {}, asyncio.Event(),
            {"cron_jobs": store, "gateway": gateway},
        )

    async def call(action, turn=OWNER, **args):
        tool_ctx = context(turn, **options)
        result = await registry.dispatch(
            "cronjob", json.dumps(dict(action=action, **args)), tool_ctx,
            toolsets_for_turn(turn, tool_ctx.config, registry),
        )
        return json.loads(result)

    options = {}
    return SimpleNamespace(
        call=call, store=store, gateway=gateway, registry=registry, ctx=context, options=options,
    )


async def create(cron_tool, turn=OWNER, **args):
    return await cron_tool.call(
        "create", turn, **({"prompt": "检查待办", "schedule": "every 2h"} | args),
    )


async def test_create_from_dm_defaults_to_origin(cron_tool):
    result = await create(cron_tool, prompt="日" * 25, skills=["日报"])
    job = cron_tool.store.get(result["id"])
    assert job.name == "日" * 20
    assert job.skills == ("日报",)
    assert job.origin == Origin("fake", "dm", "owner", "u1", "主人", "owner")
    assert job.deliver == ("fake", "dm", "owner")
    assert result["next_run_at"].endswith("+07:00")
    assert result["schedule"] == "every 2h" and result["state"] == "active"


async def test_skills_outside_grant_are_refused(cron_tool):
    cron_tool.options["group_skills"] = {"fake:team": ("a",)}
    refused = await create(cron_tool, GROUP, skills=["a", "b"])
    assert refused == {"error": "本会话未授权这些技能：b"}
    assert cron_tool.store.list() == []
    job = await create(cron_tool, GROUP, skills=["a"])
    result = await cron_tool.call("update", OWNER, job_id=job["id"], skills=["b"])
    assert result == {"error": "本会话未授权这些技能：b"}
    assert cron_tool.store.get(job["id"]).skills == ("a",)


async def test_create_from_local_uses_home_chat(cron_tool):
    result = await create(cron_tool, LOCAL)
    job = cron_tool.store.get(result["id"])
    assert job.origin.channel == "local"
    assert job.deliver == ("fake", "dm", "primary")
    cron_tool.gateway.home_chat = lambda: None
    result = await create(cron_tool, LOCAL)
    assert result["deliver"] == "不投递" and "只记入运行记录" in result["message"]
    assert "指定主人" in (await create(cron_tool, LOCAL, deliver="home"))["error"]


@pytest.mark.parametrize("turn", [OWNER, RESTRICTED])
async def test_create_and_update_without_delivery(cron_tool, turn):
    created = await create(cron_tool, turn, deliver="none")
    assert created["deliver"] == "不投递" and created["id"]
    job = await create(cron_tool, turn)
    updated = await cron_tool.call("update", turn, job_id=job["id"], deliver="none")
    assert updated["deliver"] == "不投递"
    assert all(item["deliver"] == "不投递" for item in await cron_tool.call("list", turn))


async def test_invalid_schedule_error_is_returned(cron_tool):
    for schedule in ("every monday", "   "):
        assert "0 9 * * *" in (await create(cron_tool, schedule=schedule))["error"]
    assert cron_tool.store.list() == []


async def test_list_scope(cron_tool):
    owner, restricted, group = [(await create(cron_tool, turn))["id"]
                                for turn in (OWNER, RESTRICTED, GROUP)]
    for turn, ids in ((OWNER, {owner, restricted, group}), (RESTRICTED, {restricted}),
                      (GROUP, {group})):
        items = await cron_tool.call("list", turn)
        assert {item["id"] for item in items} == ids


async def test_cannot_touch_others_jobs(cron_tool):
    job_id = (await create(cron_tool))["id"]
    before = cron_tool.store.get(job_id)
    for action in ("pause", "remove", "update", "run"):
        assert await cron_tool.call(action, RESTRICTED, job_id=job_id, name="别名") == {
            "error": "没有这个任务",
        }
        assert cron_tool.store.get(job_id) == before


async def test_non_owner_job_cap(cron_tool):
    for _ in range(5):
        assert "id" in await create(cron_tool, RESTRICTED)
    assert "5" in (await create(cron_tool, RESTRICTED))["error"]
    for _ in range(6):
        assert "id" in await create(cron_tool)
    assert len(cron_tool.store.list()) == 11
    job = next(job for job in cron_tool.store.list() if job.origin.role == "restricted")
    cron_tool.store.update(job.id, state="completed")
    assert "id" in await create(cron_tool, RESTRICTED)
    for action in ("pause", "resume"):
        result = await cron_tool.call(action, RESTRICTED, job_id=job.id)
        assert "5" in result["error"]
        assert cron_tool.store.get(job.id).state == "completed"


async def test_home_deliver_owner_only(cron_tool):
    result = await create(cron_tool, deliver="home")
    assert cron_tool.store.get(result["id"]).deliver == ("fake", "dm", "primary")
    assert "主人" in (await create(cron_tool, RESTRICTED, deliver="home"))["error"]
    own = (await create(cron_tool, RESTRICTED))["id"]
    assert "主人" in (await cron_tool.call("update", RESTRICTED, job_id=own, deliver="home"))["error"]
    assert cron_tool.store.get(own).deliver == ("fake", "dm", "user")


async def test_update_reschedules(cron_tool):
    job_id = (await create(cron_tool))["id"]
    initial = cron_tool.store.get(job_id)
    result = await cron_tool.call("update", job_id=job_id, schedule="every 3h")
    rescheduled = cron_tool.store.get(job_id)
    assert result["schedule"] == "every 3h"
    assert rescheduled.next_run_at > initial.next_run_at
    result = await cron_tool.call("update", job_id=job_id, name="新名字")
    assert result["name"] == "新名字"
    assert cron_tool.store.get(job_id).next_run_at == rescheduled.next_run_at


async def test_pause_resume_remove_run(cron_tool):
    job_id = (await create(cron_tool))["id"]
    assert (await cron_tool.call("pause", job_id=job_id))["state"] == "paused"
    assert cron_tool.store.get(job_id).state == "paused"
    cron_tool.store.update(job_id, paused_reason="创建者失效")
    assert (await cron_tool.call("resume", job_id=job_id))["state"] == "active"
    assert cron_tool.store.get(job_id).paused_reason is None
    result = await cron_tool.call("run", job_id=job_id)
    assert "下一个节拍" in result["message"]
    assert cron_tool.store.get(job_id).run_now
    assert (await cron_tool.call("remove", job_id=job_id))["id"] == job_id
    assert cron_tool.store.get(job_id) is None


async def test_missing_and_bad_arguments(cron_tool):
    for action, args, explanation in (
        ("pause", {}, "job_id"),
        ("ghost", {}, "action"),
        ("create", {"prompt": "提示", "schedule": "15m", "skills": [2]}, "skills"),
        ("create", {"prompt": "提示", "schedule": "15m", "skills": "技能"}, "skills"),
        ("create", {"prompt": "  ", "schedule": "15m"}, "prompt"),
    ):
        assert explanation in (await cron_tool.call(action, **args))["error"]
    assert cron_tool.store.list() == []


async def test_not_available_in_cron_and_delegate_modes(cron_tool):
    for mode in ("chat", "cron", "delegate"):
        ctx = cron_tool.ctx(replace(OWNER, mode=mode, toolsets=frozenset({"cron"})))
        allowed = toolsets_for_turn(ctx.turn, ctx.config, cron_tool.registry)
        offered = {tool["function"]["name"] for tool in cron_tool.registry.schemas(ctx, allowed)}
        assert ("cronjob" in offered) == (mode == "chat")
        if mode != "chat":
            assert "not available" in (await cron_tool.call("list", ctx.turn))["error"]
