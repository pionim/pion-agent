from dataclasses import replace

import pytest

from pion_agent.agent import TurnContext
from pion_agent.config import Config
from pion_agent.grants import chat_grant, skill_grant
from pion_agent.identity import Role


def turn(kind="group", role=Role.RESTRICTED, chat_id="g1", **kw):
    return TurnContext(f"c:{kind}:{chat_id}", "c", chat_id, role, "n", chat_kind=kind, **kw)


BASE = Config({}, None, None)
DEFAULTS = replace(BASE, has_group_defaults=True)


@pytest.mark.parametrize(("config", "expected"), [
    (BASE, None),
    (DEFAULTS, frozenset()),
    (replace(BASE, skills_allow=("a",)), {"a"}),
    (replace(DEFAULTS, skills_allow=("a",)), {"a"}),
    (replace(DEFAULTS, skills_allow=("a",), group_default_skills=("b",)), {"b"}),
    (replace(DEFAULTS, group_default_skills=("b",), group_skills={"c:g1": ("d",)}), {"d"}),
    (replace(DEFAULTS, group_default_skills=("b",), group_skills={"c:g1": ()}), frozenset()),
    (replace(DEFAULTS, group_skills={"c:g1": ("*", "d")}), None),
])
def test_group_grant(config, expected):
    assert skill_grant(turn(), config) == expected


def test_dm_grant_by_role():
    config = replace(BASE, skills_allow=("a",), has_group_defaults=True, group_default_skills=("b",))
    assert skill_grant(turn("dm"), config) == {"a"}
    assert skill_grant(turn("dm"), BASE) is None
    assert skill_grant(turn("dm", Role.OWNER), config) is None
    assert skill_grant(turn("dm", Role.UNKNOWN), config) == frozenset()
    listed = replace(config, dm_skills={"c:g1": ("d",)})
    assert skill_grant(turn("dm"), listed) == {"d"}
    assert skill_grant(turn("dm", Role.OWNER), listed) == {"d"}
    assert skill_grant(turn("group"), listed) == {"b"}


@pytest.mark.parametrize("mode", ["delegate", "kanban"])
def test_subagent_ceiling(mode):
    config = replace(BASE, skills_subagent=("a", "z"), group_skills={"c:g1": ("a", "b")})
    assert skill_grant(turn(mode=mode), config) == {"a"}
    assert skill_grant(turn("dm", Role.OWNER, mode=mode), config) == {"a", "z"}
    assert skill_grant(turn("dm", Role.OWNER), config) is None


def test_grant_follows_origin_chat():
    config = replace(BASE, group_skills={"c:origin": ("a",)})
    assert skill_grant(turn(chat_id="target", grant_chat=("c", "origin"), mode="cron"), config) == {"a"}


@pytest.mark.parametrize(("kind", "config", "source"), [
    ("group", replace(BASE, group_skills={"c:g1": ("*",)}), "group"),
    ("dm", replace(BASE, dm_skills={"c:g1": ("a",)}), "dm"),
    ("group", replace(DEFAULTS, group_default_skills=("a",)), "group_defaults"),
    ("group", replace(BASE, skills_allow=("a",)), "global"),
    ("group", DEFAULTS, "group_defaults_empty"),
    ("dm", BASE, "unset"),
])
def test_grant_reports_source(kind, config, source):
    assert chat_grant(config, kind, "c", "g1", Role.RESTRICTED)[1] == source


@pytest.mark.parametrize(("kind", "mode", "config"), [
    ("group", "chat", replace(DEFAULTS, group_default_skills=(), skills_allow=("a",))),
    ("group", "chat", replace(BASE, skills_allow=())),
    ("dm", "chat", replace(BASE, dm_skills={"c:g1": ()}, skills_allow=("a",))),
    ("group", "delegate", replace(BASE, skills_subagent=())),
])
def test_empty_grant_denies_every_skill(kind, mode, config):
    assert skill_grant(turn(kind, mode=mode), config) == frozenset()


def test_cron_does_not_apply_subagent_ceiling():
    config = replace(BASE, skills_allow=("a",), skills_subagent=())
    assert skill_grant(turn(mode="cron"), config) == {"a"}
