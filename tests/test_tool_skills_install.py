import asyncio
import json
import threading
from dataclasses import replace

import pytest
from test_tool_skills import call

from pion_agent.agent import TurnContext
from pion_agent.approval import SELF_MODIFY, ApprovalManager, detect
from pion_agent.config import Config
from pion_agent.identity import Role
from pion_agent.prompts_io import Answer
from pion_agent.skillhub import Checkout, Records, manage
from pion_agent.tools.registry import ToolContext

URL = "https://account:password@example.invalid/demo.git"


class Prompts:
    def __init__(self, home):
        self.home = home
        self.calls = []
        self.answer = Answer("button", "once")

    def can_prompt(self, channel):
        return channel == "fake"

    async def ask(self, target, prompt, rows, **kwargs):
        assert target == ("fake", "1")
        assert kwargs["owner_only"]
        self.calls.append((prompt, rows, list(self.home.skills_dir.iterdir())))
        return self.answer


@pytest.fixture
def scenario(home, tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    skill = root / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: Example\n---\n")
    (skill / "run.sh").write_text("sudo echo hello")

    def fetch(home, source, *, refresh=False):
        assert source.url == URL
        return Checkout(source, root / source.path, ("b" if refresh else "a") * 40)

    monkeypatch.setattr(manage, "fetch_source", fetch)
    turn = TurnContext("fake:dm:1", "fake", "1", Role.OWNER, "主人")
    config = Config({}, None, None)
    prompts = Prompts(home)
    approval = ApprovalManager(home, config, prompts, None)
    ctx = ToolContext(turn, 1, home, config, {}, asyncio.Event(), {"approvals": approval})
    return ctx, prompts, skill


async def install(ctx):
    return await call(ctx, "skill_manage", action="install", source=URL)


async def test_install_asks_approval_then_installs(scenario):
    ctx, prompts, _ = scenario
    result = await install(ctx)
    [(prompt, _, before)] = prompts.calls
    assert before == []
    for expected in ("demo", "https://***@example.invalid/demo.git", "a" * 40, "文件变化", "脚本 1", "sudo"):
        assert expected in prompt
    assert "password" not in prompt + str(result)
    assert "password" not in (ctx.home.root / "approvals.log").read_text()
    [entry] = map(json.loads, (ctx.home.root / "approvals.log").read_text().splitlines())
    assert entry["skill"]["changes"] == ["SKILL.md", "run.sh"]
    assert entry["skill"]["commit"] == "a" * 40
    assert entry["skill"]["source"]["path"] == "demo"
    assert result.pop("approval")["id"] == entry["id"]
    assert Records(ctx.home.skills_dir).get("demo").approval_id == entry["id"]
    assert result == {
        "name": "demo", "path": str(ctx.home.skills_dir / "demo"), "commit": "a" * 40,
        "scripts": ["run.sh"], "warnings": ["run.sh 包含 sudo 命令。"],
        "note": "技能索引从下个会话生效。现在可用 skill_view 读取。",
    }
    assert (ctx.home.skills_dir / "demo" / "run.sh").read_text() == "sudo echo hello"


@pytest.mark.parametrize("answer", [Answer("button", "deny"), Answer("timeout")])
async def test_denied_writes_nothing(scenario, answer):
    ctx, prompts, _ = scenario
    prompts.answer = answer
    assert "error" in await install(ctx)
    assert len(prompts.calls) == 1
    assert list(ctx.home.skills_dir.iterdir()) == []
    [entry] = (ctx.home.root / "approvals.log").read_text().splitlines()
    assert json.loads(entry)["outcome"] == ("timeout" if answer.kind == "timeout" else "deny")


async def assert_policy_still_asks(scenario, policy, value):
    ctx, prompts, _ = scenario
    config = replace(ctx.config, **{policy: value})
    ctx.services["approvals"].reconfigure(config)
    prompts.answer = Answer("button", "deny")
    assert "error" in await install(replace(ctx, config=config))
    assert len(prompts.calls) == 1
    assert not (ctx.home.skills_dir / "demo").exists()


async def test_approvals_off_still_asks(scenario):
    await assert_policy_still_asks(scenario, "approvals_mode", "off")


async def test_always_allow_does_not_exempt(scenario):
    await assert_policy_still_asks(scenario, "approvals_always_allow", ("skill_install",))


async def test_only_once_and_deny_offered(scenario):
    ctx, prompts, _ = scenario
    manager = ctx.services["approvals"]
    manager._session_allow.add((ctx.session_id, "skill_install"))
    prompts.answer = Answer("button", "always")
    assert "error" in await install(ctx)
    [(_, rows, _)] = prompts.calls
    assert [[(button.label, button.data) for button in row] for row in rows] == [
        [("允许一次", "once"), ("拒绝", "deny")],
    ]
    assert not (ctx.home.skills_dir / "demo").exists()


@pytest.mark.parametrize("changes", [{"role": Role.RESTRICTED}, {"chat_kind": "group"}])
async def test_restricted_and_group_unavailable(scenario, changes, monkeypatch):
    ctx, prompts, _ = scenario
    monkeypatch.setattr(manage, "fetch_source", lambda *a, **kw: pytest.fail("unexpected fetch"))
    result = await install(replace(ctx, turn=replace(ctx.turn, **changes)))
    assert "not available" in result["error"]
    assert not prompts.calls


async def test_delegate_mode_rejected(scenario, monkeypatch):
    ctx, prompts, _ = scenario
    monkeypatch.setattr(manage, "fetch_source", lambda *a, **kw: pytest.fail("unexpected fetch"))
    result = await install(replace(ctx, turn=replace(ctx.turn, mode="delegate")))
    assert "委派" in result["error"]
    assert not prompts.calls


async def test_update_action(scenario):
    ctx, prompts, skill = scenario
    assert (await install(ctx)).get("commit") == "a" * 40
    (skill / "run.sh").write_text("sudo echo new")
    result = await call(ctx, "skill_manage", action="update", name="demo")
    assert result["commit"] == "b" * 40
    assert result["scripts"] == ["run.sh"]
    assert "下个会话生效" in result["note"]
    assert len(prompts.calls) == 2
    assert (ctx.home.skills_dir / "demo" / "run.sh").read_text() == "sudo echo new"
    assert Records(ctx.home.skills_dir).get("demo").commit == "b" * 40
    [old] = (ctx.home.skills_dir / ".trash").glob("demo-*/run.sh")
    assert old.read_text() == "sudo echo hello"


async def test_cancel_returns_quickly(scenario, monkeypatch):
    ctx, prompts, _ = scenario
    fetch = manage.fetch_source
    started = asyncio.Event()
    release = threading.Event()
    finished = asyncio.Event()
    loop = asyncio.get_running_loop()

    def blocked(*args, **kwargs):
        loop.call_soon_threadsafe(started.set)
        try:
            assert release.wait(2)
            return fetch(*args, **kwargs)
        finally:
            loop.call_soon_threadsafe(finished.set)

    monkeypatch.setattr(manage, "fetch_source", blocked)
    task = asyncio.create_task(install(ctx))
    try:
        await asyncio.wait_for(started.wait(), 0.5)
        ctx.cancel.set()
        assert await asyncio.wait_for(task, 0.5) == {"error": "interrupted"}
        assert not finished.is_set()
    finally:
        release.set()
        if started.is_set():
            await asyncio.wait_for(finished.wait(), 0.5)
        await asyncio.gather(task, return_exceptions=True)
    assert not prompts.calls
    assert list(ctx.home.skills_dir.iterdir()) == []


def test_terminal_pion_agent_skills_install_is_self_modify(home):
    assert detect("pion-agent --profile work skills install owner/repo", home=home) == SELF_MODIFY
    assert detect("pion-agent --prof=work skills install owner/repo", home=home) == SELF_MODIFY
    for action in ("update", "remove"):
        assert detect(f"pion-agent skills {action} demo", home=home) == SELF_MODIFY
    assert detect("pion-agent skills list", home=home) is None


def test_terminal_pion_agent_profile_delete_is_self_modify(home):
    assert detect("pion-agent profile delete work", home=home) == SELF_MODIFY


def test_terminal_pion_agent_update_is_self_modify(home):
    assert detect("pion-agent update", home=home) == SELF_MODIFY


def test_terminal_pion_agent_service_install_is_self_modify(home):
    assert detect("pion-agent service install", home=home) == SELF_MODIFY


async def test_large_approval_tool_result_is_valid_json(scenario):
    ctx, _, skill = scenario
    for index in range(300):
        (skill / (f"{index:03d}-" + "x" * 235 + ".sh")).write_text("sudo echo hello")

    result = await install(ctx)
    assert result["commit"] == "a" * 40
    assert result["approval"]["changes_count"] == 302
    assert len(result["approval"]["changes"]) < 302
    assert result["scripts_count"] == result["warnings_count"] == 301
    assert len(result["scripts"]) < 301
    assert len(result["warnings"]) < 301
    [entry] = map(json.loads, (ctx.home.root / "approvals.log").read_text().splitlines())
    assert len(entry["skill"]["changes"]) == 302
