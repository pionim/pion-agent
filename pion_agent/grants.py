"""按会话和运行模式解析技能授权清单。"""

from collections.abc import Collection
from typing import TYPE_CHECKING

from pion_agent.config import Config, group_toolsets_for
from pion_agent.identity import ApprovedGroup, Role

if TYPE_CHECKING:
    from pion_agent.agent import TurnContext


def _allowed(names: tuple[str, ...] | None) -> frozenset[str] | None:
    return None if names is None or "*" in names else frozenset(names)


def chat_grant(
    config: Config, chat_kind: str, channel: str, chat_id: str, role: Role,
) -> tuple[frozenset[str] | None, str]:
    key = f"{channel}:{chat_id}"
    if chat_kind == "group":
        if key in config.group_skills:
            return _allowed(config.group_skills[key]), "group"
        if config.group_default_skills is not None:
            return _allowed(config.group_default_skills), "group_defaults"
        if config.skills_allow is not None:
            return _allowed(config.skills_allow), "global"
        if config.has_group_defaults:
            return frozenset(), "group_defaults_empty"
    else:
        if role is Role.UNKNOWN:
            return frozenset(), "unset"
        if key in config.dm_skills:
            return _allowed(config.dm_skills[key]), "dm"
        if role is Role.RESTRICTED and config.skills_allow is not None:
            return _allowed(config.skills_allow), "global"
    return None, "unset"


def skill_grant(turn: "TurnContext", config: Config) -> frozenset[str] | None:
    channel, chat_id = turn.grant_chat or (turn.channel, turn.chat_id)
    allowed, _ = chat_grant(config, turn.chat_kind, channel, chat_id, turn.role)
    if turn.mode in ("delegate", "kanban"):
        ceiling = _allowed(config.skills_subagent)
        if ceiling is not None:
            return ceiling if allowed is None else allowed & ceiling
    return allowed


def unenforceable(toolsets: Collection[str], builtin: Collection[str]) -> list[str]:
    configured = set(toolsets)
    return sorted((configured - set(builtin)) | (configured & {"terminal", "code_execution", "browser"}))


def known_group_keys(config: Config, approved: Collection[ApprovedGroup]) -> set[str]:
    keys = set(config.raw.get("groups", {}))
    keys.update(f"{record.channel}:{record.chat_id}" for record in approved)
    for channel in ("pion", "telegram", "feishu"):
        keys.update(f"{channel}:{chat_id}" for chat_id in getattr(config, channel).allow_groups)
    return keys


def groups_losing_skills(config: Config, group_keys: Collection[str]) -> list[str]:
    affected = []
    for key in sorted(set(group_keys)):
        channel, _, chat_id = key.partition(":")
        if not channel or not chat_id or "skills" not in group_toolsets_for(config, channel, chat_id):
            continue
        _, source = chat_grant(config, "group", channel, chat_id, Role.RESTRICTED)
        if source == "group_defaults_empty":
            affected.append(key)
    return affected
