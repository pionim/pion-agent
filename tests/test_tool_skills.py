import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from pion_agent.agent import TurnContext
from pion_agent.config import Config
from pion_agent.identity import Role
from pion_agent.skills import SkillLibrary
from pion_agent.tools.registry import ToolContext, ToolRegistry
from pion_agent.tools.skills import TOOLS


@pytest.fixture
def context(home):
    turn = TurnContext("fake:dm:c1", "fake", "c1", Role.OWNER, "主人")
    return ToolContext(turn, 1, home, Config({}, None, None), {}, asyncio.Event(), {})


async def call(context, tool_name, **args):
    registry = ToolRegistry()
    for tool in TOOLS:
        registry.register(tool)
        assert tool.read_only == (tool.name != "skill_manage")
    return json.loads(await registry.dispatch(
        tool_name, json.dumps(args), context, frozenset({"skills"}),
    ))


def make_skill(root, extra=""):
    directory = root / "writing" / "demo"
    directory.mkdir(parents=True)
    content = f"---\nname: demo\ndescription: Example skill\n{extra}---\n正文\n"
    (directory / "SKILL.md").write_text(content, encoding="utf-8")
    return directory, content


@pytest.mark.parametrize("injected", [False, True])
async def test_tools_only_see_granted_skills(context, injected):
    make_skill(context.home.skills_dir)
    if injected:
        context.services["skills"] = SkillLibrary(context.home.skills_dir, env={}, toolsets=())
    context.config = replace(context.config, dm_skills={"fake:c1": ()})
    assert await call(context, "skills_list") == {"skills": [], "broken": []}
    hidden = await call(context, "skill_view", name="demo")
    assert hidden == await call(context, "skill_view", name="nope") == {"error": "Unknown skill"}
    patched = await call(
        context, "skill_manage", action="patch", name="demo", old_string="a", new_string="b",
    )
    assert patched == {"error": "Unknown skill"}


@pytest.mark.parametrize("registry_available", [True, False])
async def test_skills_list_tool_shape(context, monkeypatch, registry_available):
    root = context.home.skills_dir
    monkeypatch.setenv("SKILLS_TEST_ENV", "")
    context.secrets["SKILLS_TEST_ENV"] = "configured"
    make_skill(root, "required_environment_variables: [SKILLS_TEST_ENV, MISSING_SKILLS_TEST_ENV]\n"
                     "requires_toolsets: [unregistered]\n")
    monkeypatch.delenv("MISSING_SKILLS_TEST_ENV", raising=False)
    (root / "bad").mkdir()
    (root / "bad" / "SKILL.md").write_text("无头", encoding="utf-8")
    missing = ["env: MISSING_SKILLS_TEST_ENV"]
    if registry_available:
        context.services["registry"] = ToolRegistry()
        missing.append("toolset: unregistered")

    result = await call(context, "skills_list")
    assert set(result) == {"skills", "broken"}
    assert result["skills"] == [
        {"name": "demo", "description": "Example skill", "category": "writing", "missing": missing},
    ]
    assert len(result["broken"]) == 1
    assert set(result["broken"][0]) == {"path", "reason"}
    assert result["broken"][0]["path"] == "bad"
    assert "frontmatter" in result["broken"][0]["reason"].lower()
    assert "configured" not in str(result)


async def test_skill_view_tool_returns_content_files_and_directory(context, tmp_path):
    root = tmp_path / "custom"
    directory, content = make_skill(root, "required_environment_variables: [NEEDED]\n")
    (directory / "references").mkdir()
    (directory / "references" / "note.md").write_text("细节", encoding="utf-8")
    context.services["skills"] = SkillLibrary(root, env={}, toolsets=())
    expected = {
        "name": "demo", "file": "SKILL.md", "content": content,
        "files": ["references/note.md"], "missing": ["env: NEEDED"],
        "directory": str(directory.resolve()),
    }
    assert await call(context, "skill_view", name="demo") == expected
    assert await call(context, "skill_view", name="demo", file_path="references/note.md") == {
        **expected, "file": "references/note.md", "content": "细节",
    }


async def test_skill_view_unknown_name(context):
    make_skill(context.home.skills_dir)
    result = await call(context, "skill_view", name="unknown")
    assert set(result) == {"error"}
    assert "unknown" in result["error"].lower()


async def test_skill_view_hides_supporting_file_outside_grant(context):
    directory, _ = make_skill(context.home.skills_dir)
    (directory / "note.md").write_text("hidden", encoding="utf-8")
    context.config = replace(context.config, dm_skills={"fake:c1": ()})
    for name in ("demo", "missing"):
        assert await call(context, "skill_view", name=name, file_path="note.md") == {
            "error": "Unknown skill",
        }


@pytest.mark.parametrize("mode", ["chat", "kanban"])
async def test_skill_manage_update_hides_ungranted_skills(context, monkeypatch, mode):
    from pion_agent.tools import skills

    make_skill(context.home.skills_dir)
    context.turn = replace(context.turn, mode=mode)
    context.config = replace(
        context.config, **({"dm_skills": {"fake:c1": ()}} if mode == "chat"
                           else {"skills_subagent": ()}),
    )

    def unexpected_plan(*args):
        pytest.fail("Updating a hidden skill must not plan an update or request approval")

    monkeypatch.setattr(skills, "plan_update", unexpected_plan)
    context.services["approvals"] = object()
    for name in ("demo", "missing"):
        assert await call(context, "skill_manage", action="update", name=name) == {
            "error": "Unknown skill",
        }


async def test_skill_manage_updates_granted_market_skill(context, tmp_path, monkeypatch):
    from pion_agent.skillhub import Checkout, Records, manage

    directory, content = make_skill(tmp_path)
    source = "https://example.invalid/demo.git"

    def fetch(home, target, *, refresh=False):
        return Checkout(target, directory, ("b" if refresh else "a") * 40)

    async def approve(ctx, *, plan, operation):
        return manage.SkillApproval(plan, "test-approval", "once")

    monkeypatch.setattr(manage, "fetch_source", fetch)
    context.services["approvals"] = SimpleNamespace(check_skill=approve)
    context.config = replace(context.config, dm_skills={"fake:c1": ("demo",)})
    assert (await call(context, "skill_manage", action="install", source=source))["commit"] == "a" * 40
    updated = content + "更新内容\n"
    (directory / "SKILL.md").write_text(updated, encoding="utf-8")
    assert (await call(context, "skill_manage", action="update", name="demo"))["commit"] == "b" * 40
    assert Records(context.home.skills_dir).get("demo").commit == "b" * 40
    assert (await call(context, "skill_view", name="demo"))["content"] == updated


async def test_skill_view_large_content_still_returns_json(context):
    directory, _ = make_skill(context.home.skills_dir)
    (directory / "large.txt").write_text('"\n' * 50_006, encoding="utf-8")
    result = await call(context, "skill_view", name="demo", file_path="large.txt")
    assert result["content"].startswith('"\n' * 100)
    assert "100012" in result["content"]
    assert result["files"] == ["large.txt"]


_MANAGED_CONTENT = "---\nname: demo\ndescription: Example skill\n---\n正文\n"


async def test_skill_manage_owner_only(context):
    registry = ToolRegistry()
    for tool in TOOLS:
        registry.register(tool)
    allowed = frozenset({"skills"})
    assert "skill_manage" in {schema["function"]["name"] for schema in registry.schemas(context, allowed)}
    context = replace(context, turn=replace(context.turn, role=Role.RESTRICTED))
    assert "skill_manage" not in {schema["function"]["name"] for schema in registry.schemas(context, allowed)}
    result = await call(context, "skill_manage", action="create", name="demo",
                        content=_MANAGED_CONTENT)
    assert set(result) == {"error"}
    assert "not available" in result["error"]
    assert not (context.home.skills_dir / "demo").exists()


async def test_skill_manage_create_tool_result_has_note(context):
    result = await call(context, "skill_manage", action="create", name="demo",
                        content=_MANAGED_CONTENT, category="writing")
    directory = context.home.skills_dir / "writing" / "demo"
    assert result == {
        "ok": True, "name": "demo", "path": str(directory),
        "note": "The skill index in this session's system prompt is unchanged; "
                "use skill_view to load it now. It is listed from the next session.",
    }
    assert (directory / "SKILL.md").read_text(encoding="utf-8") == _MANAGED_CONTENT
    assert (await call(context, "skill_view", name="demo"))["content"] == _MANAGED_CONTENT


async def test_skill_manage_create_hidden_skill_requires_grant(context):
    context.config = replace(context.config, dm_skills={"fake:c1": ()})
    result = await call(
        context, "skill_manage", action="create", name="demo", content=_MANAGED_CONTENT,
    )
    assert result["ok"] is True
    assert result["note"] == "已创建技能。此会话需先获得该技能授权才能使用。"
    assert await call(context, "skill_view", name="demo") == {"error": "Unknown skill"}


@pytest.mark.parametrize("action, missing, args", [
    ("create", "content", {}),
    ("edit", "content", {}),
    ("patch", "old_string", {"new_string": ""}),
    ("patch", "new_string", {"old_string": "正文"}),
    ("write_file", "content", {"file_path": "scripts/run.sh"}),
    ("write_file", "file_path", {"content": ""}),
    ("remove_file", "file_path", {}),
    ("delete", "name", {}),
])
async def test_skill_manage_missing_arguments(context, action, missing, args):
    directory, content = make_skill(context.home.skills_dir)
    if missing != "name":
        args = {"name": "demo", **args}
    result = await call(context, "skill_manage", action=action, **args)
    assert set(result) == {"error"}
    assert missing in result["error"]
    assert list(directory.iterdir()) == [directory / "SKILL.md"]
    assert (directory / "SKILL.md").read_text(encoding="utf-8") == content


async def test_skill_manage_remaining_actions(context):
    directory, _ = make_skill(context.home.skills_dir)
    for action, args in [
        ("edit", {"content": _MANAGED_CONTENT.replace("正文", "改写")}),
        ("patch", {"old_string": "改写", "new_string": ""}),
        ("write_file", {"file_path": "scripts/run.sh", "content": "echo ok"}),
        ("remove_file", {"file_path": "scripts/run.sh"}),
    ]:
        result = await call(context, "skill_manage", action=action, name="demo", **args)
        assert result["ok"] is True
        assert result["path"] == str(directory)
        if action == "edit":
            assert (directory / "SKILL.md").read_text(encoding="utf-8").endswith("改写\n")
        elif action == "patch":
            assert (directory / "SKILL.md").read_text(encoding="utf-8").endswith("---\n\n")
        elif action == "write_file":
            assert (directory / "scripts/run.sh").read_text(encoding="utf-8") == "echo ok"
        else:
            assert not (directory / "scripts/run.sh").exists()

    result = await call(context, "skill_manage", action="delete", name="demo")
    assert result["ok"] is True
    assert result["path"] == str(directory)
    assert list((context.home.skills_dir / ".trash").glob("demo-*/SKILL.md")) == [
        Path(result["moved_to"]) / "SKILL.md",
    ]
    assert not directory.exists()
