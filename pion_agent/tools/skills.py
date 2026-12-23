"""模型按需查看和管理技能的工具。"""

import asyncio
import json
import os

from pion_agent.apikeys import redact_secrets
from pion_agent.errors import UserFacingError
from pion_agent.gitio import redact_url
from pion_agent.grants import skill_grant
from pion_agent.i18n import localize_error, resolve_language, t
from pion_agent.identity import Role
from pion_agent.skillhub import (
    apply_install,
    apply_update,
    parse_target,
    plan_install,
    plan_update,
    remove,
)
from pion_agent.skillhub.audit import _display_path
from pion_agent.skillhub.review import review_details, review_preview, review_result
from pion_agent.skills import Skill, SkillError, SkillLibrary
from pion_agent.tools.registry import (
    MAX_RESULT_CHARS,
    Tool,
    ToolContext,
    ToolRegistry,
    available_toolsets,
)


def _library(ctx: ToolContext) -> tuple[SkillLibrary, bool]:
    library = ctx.services.get("skills")
    registry = ctx.services.get("registry")
    has_registry = isinstance(registry, ToolRegistry)
    toolsets = available_toolsets(ctx, registry) if has_registry else ()
    allowed = skill_grant(ctx.turn, ctx.config)
    if library is not None:
        if has_registry:
            library = library.with_toolsets(toolsets)
        return library.with_allowed(allowed), True
    library = SkillLibrary(ctx.home.skills_dir, env=os.environ | ctx.secrets, toolsets=toolsets)
    return library.with_allowed(allowed), has_registry


def _visible_missing(skill: Skill, check_toolsets: bool) -> list[str]:
    return [item for item in skill.missing if check_toolsets or not item.startswith("toolset: ")]


async def _skills_list(args: dict, ctx: ToolContext) -> dict:
    library, check_toolsets = _library(ctx)
    skills, broken = library.scan()
    return {
        "skills": [
            {"name": skill.name, "description": skill.description, "category": skill.category,
             "missing": _visible_missing(skill, check_toolsets)}
            for skill in skills
        ],
        "broken": [
            {"path": item.directory.relative_to(library.root).as_posix(), "reason": item.reason}
            for item in broken
        ],
    }


def _fit_content(result: dict, content: str, count: int) -> dict:
    # 给 JSON 字段及正文中的转义字符留出空间。
    budget = MAX_RESULT_CHARS - len(json.dumps(result, ensure_ascii=False))
    if count == len(content) and len(json.dumps(content, ensure_ascii=False)) - 2 <= budget:
        return {**result, "content": content}

    suffix = f"\n[skill file truncated: {count} chars total]"
    budget -= len(json.dumps(suffix, ensure_ascii=False)) - 2
    if budget < 0:
        return {"error": "Skill file metadata exceeds the tool result limit"}

    low, high = 0, min(len(content), budget)
    while low < high:
        middle = (low + high + 1) // 2
        if len(json.dumps(content[:middle], ensure_ascii=False)) - 2 <= budget:
            low = middle
        else:
            high = middle - 1
    return {**result, "content": content[:low] + suffix}


async def _skill_view(args: dict, ctx: ToolContext) -> dict:
    name = args.get("name")
    file_path = args.get("file_path", "SKILL.md")
    if not isinstance(name, str) or not name:
        return {"error": "name must be a nonempty string"}
    if not isinstance(file_path, str) or not file_path:
        return {"error": "file_path must be a nonempty string"}

    library, check_toolsets = _library(ctx)
    try:
        skill = library._require(name)
        directory = library._directory(skill.directory)
        content, count = library._read(directory, file_path)
        files = library._files(directory)
    except SkillError as error:
        return {"error": str(error)}
    result = {
        "name": skill.name,
        "file": file_path,
        "content": "",
        "files": files,
        "missing": _visible_missing(skill, check_toolsets),
        "directory": str(directory),
    }
    return _fit_content(result, content, count)


_REQUIRED_BY_ACTION = {
    "create": ("content",),
    "edit": ("content",),
    "patch": ("old_string", "new_string"),
    "write_file": ("file_path", "content"),
    "remove_file": ("file_path",),
    "delete": (),
}
_NOTE = (
    "The skill index in this session's system prompt is unchanged; "
    "use skill_view to load it now. It is listed from the next session."
)


async def _market_action(args: dict, ctx: ToolContext) -> dict:
    from pion_agent.agent import _until_cancelled

    if ctx.cancel.is_set():
        return {"error": "interrupted"}
    lang = resolve_language(ctx.config.language)
    install = args["action"] == "install"
    required = "source" if install else "name"
    for key in (required, *(("path", "ref", "skill") if install else ())):
        if key != required and key not in args:
            continue
        if not isinstance(args.get(key), str) or not args[key]:
            return {"error": localize_error(lang, f"{key} 必须是非空字符串")}

    if not install and skill_grant(ctx.turn, ctx.config) is not None:
        library, _ = _library(ctx)
        if library.get(args["name"]) is None:
            return {"error": "Unknown skill"}
    if ctx.turn.mode == "delegate":
        return {"error": localize_error(lang, "委派模式不能安装或更新技能")}
    approvals = ctx.services.get("approvals")
    if approvals is None:
        return {"error": localize_error(lang, "无法请求主人批准安装或更新技能")}

    try:
        if install:
            source = parse_target(args["source"], path=args.get("path"), ref=args.get("ref"))
            planning = asyncio.to_thread(plan_install, ctx.home, source, name=args.get("skill"))
        else:
            planning = asyncio.to_thread(plan_update, ctx.home, args["name"])
        plan = await _until_cancelled(planning, ctx.cancel)
        if ctx.cancel.is_set():
            return {"error": "interrupted"}
        if plan is None:
            from pion_agent.skillhub import Records

            record = Records(ctx.home.skills_dir)._read().get(args["name"])
            if record is None:
                return {"error": localize_error(lang, "技能安装记录已变化，请重新检查更新")}
            return {
                "name": record.name, "path": str(ctx.home.skills_dir / record.name),
                "commit": record.commit, "scripts": [], "warnings": [], "up_to_date": True,
            }

        audit = plan.audit
        operation = "install" if install else "update"
        approval = await _until_cancelled(
            approvals.check_skill(ctx, plan=plan, operation=operation), ctx.cancel,
        )
        if ctx.cancel.is_set():
            return {"error": "interrupted"}
        secrets = ctx.redaction_values
        review = {
            "id": approval.id,
            "outcome": approval.outcome,
            "result": review_result(approval, lang),
            **review_details(
                plan, operation, lambda value: redact_secrets(_display_path(value), secrets), compact=True,
            ),
        }
        if approval.outcome != "once":
            return {"error": t(lang, "skills.review_error"), "approval": review}
        apply = apply_install if install else apply_update
        try:
            record = await asyncio.to_thread(apply, ctx.home, plan, approval=approval)
        except UserFacingError as error:
            return {"error": redact_url(localize_error(lang, error)), "approval": review}
        result = {
            "approval": review,
            "name": record.name, "path": str(ctx.home.skills_dir / record.name),
            "commit": record.commit, "scripts": review_preview(audit.scripts, redact_url),
            "warnings": review_preview(audit.warnings, lambda warning: redact_url(localize_error(lang, warning))),
            "note": t(lang, "skills.review_note"),
        }
        for key, items in (("scripts", audit.scripts), ("warnings", audit.warnings)):
            if len(items) > len(result[key]):
                result[f"{key}_count"] = len(items)
        return result
    except UserFacingError as error:
        return {"error": redact_url(localize_error(lang, error))}


async def _skill_manage(args: dict, ctx: ToolContext) -> dict:
    action = args.get("action")
    name = args.get("name")
    if action in ("install", "update"):
        return await _market_action(args, ctx)
    if not isinstance(action, str) or action not in _REQUIRED_BY_ACTION:
        return {"error": "Invalid skill action"}
    if not isinstance(name, str) or not name:
        return {"error": "name must be a nonempty string"}
    for key in _REQUIRED_BY_ACTION[action]:
        if not isinstance(args.get(key), str):
            return {"error": f"{key} is required and must be a string"}
    for key in ("category", "file_path"):
        if key in args and (not isinstance(args[key], str) or not args[key]):
            return {"error": f"{key} must be a nonempty string"}

    library, _ = _library(ctx)
    note = _NOTE
    try:
        if action == "create":
            directory = library.create(name, args["content"], category=args.get("category")).directory
            allowed = skill_grant(ctx.turn, ctx.config)
            if allowed is not None and name not in allowed:
                note = "已创建技能。此会话需先获得该技能授权才能使用。"
        elif action == "edit":
            directory = library.edit(name, args["content"]).directory
        else:
            directory = library._require(name).directory
            if action == "patch":
                library.patch(name, args["old_string"], args["new_string"],
                              file_path=args.get("file_path"))
            elif action == "write_file":
                library.write_file(name, args["file_path"], args["content"])
            elif action == "remove_file":
                library.remove_file(name, args["file_path"])
            else:
                moved_to = (
                    remove(ctx.home, name) if library.root == ctx.home.skills_dir else library.delete(name)
                )
    except (SkillError, UserFacingError) as error:
        return {"error": str(error)}

    result = {"ok": True, "name": name, "path": str(directory.absolute()), "note": note}
    if action == "delete":
        result["moved_to"] = str(moved_to.absolute())
    return result


TOOLS: list[Tool] = [
    Tool(
        name="skills_list",
        toolset="skills",
        description="List installed skills, missing requirements, and invalid skill directories.",
        parameters={"type": "object", "properties": {}},
        handler=_skills_list,
        read_only=True,
    ),
    Tool(
        name="skill_view",
        toolset="skills",
        description="Read a skill's SKILL.md or a supporting file inside its directory.",
        parameters={
            "type": "object",
            "properties": {"name": {"type": "string"}, "file_path": {"type": "string"}},
            "required": ["name"],
        },
        handler=_skill_view,
        read_only=True,
    ),
    Tool(
        name="skill_manage",
        toolset="skills",
        description=(
            "Create or update a skill after completing a multi-step task you expect to repeat, "
            "or after the owner corrects how to do it. Skills capture how to do something; "
            "memory captures facts about what is true. Delete moves the skill to the trash. "
            "Install from a Git source or update a market skill with the owner's approval."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": [*_REQUIRED_BY_ACTION, "install", "update"]},
                "name": {"type": "string", "description": "Skill name, required except for install."},
                "source": {"type": "string", "description": "Git source, required for install."},
                "path": {"type": "string", "description": "Optional source subdirectory for install."},
                "ref": {"type": "string", "description": "Optional Git reference for install."},
                "skill": {"type": "string", "description": "Skill to select within the source."},
                "content": {
                    "type": "string",
                    "description": "Complete SKILL.md for create or edit; file text for write_file.",
                },
                "category": {"type": "string", "description": "Optional category for create."},
                "file_path": {
                    "type": "string",
                    "description": "Relative file path. Patch defaults to SKILL.md.",
                },
                "old_string": {"type": "string", "description": "Unique match for patch."},
                "new_string": {"type": "string", "description": "Replacement text for patch."},
            },
            "required": ["action"],
        },
        handler=_skill_manage,
        available=lambda ctx: ctx.turn.chat_kind == "dm" and ctx.turn.role is Role.OWNER,
    ),
]
