import pytest
import yaml

from pion_agent.config import DEFAULT_SKILL_SOURCES, SkillSource, load_config
from pion_agent.errors import UserFacingError
from pion_agent.paths import resolve_home
from pion_agent.skillhub.target import parse_target


def test_shorthand():
    assert parse_target("owner/repo") == SkillSource("repo", "https://github.com/owner/repo.git")


def test_shorthand_with_path():
    assert parse_target("owner/repo/group/demo") == SkillSource(
        "repo-demo", "https://github.com/owner/repo.git", "group/demo",
    )


def test_shorthand_with_ref():
    assert parse_target("owner/repo/demo@feature/one") == SkillSource(
        "repo-demo", "https://github.com/owner/repo.git", "demo", "feature/one",
    )


@pytest.mark.parametrize("address", [
    "https://user:token@example.invalid/repo.git",
    "ssh://git@example.invalid/repo.git",
    "git@example.invalid:owner/repo.git",
    "file:///somewhere/repo.git",
])
def test_full_address(address):
    assert parse_target(address, path="skills/demo", ref="v1") == SkillSource(
        "repo-demo", address, "skills/demo", "v1",
    )


def test_local_directory(tmp_path):
    repo = tmp_path / "example"
    repo.mkdir()
    assert parse_target(str(repo)) == SkillSource("example", str(repo))


@pytest.mark.parametrize(("text", "kwargs"), [
    ("repo", {}),
    ("--upload-pack=x", {}),
    ("owner/repo/../demo", {}),
    ("owner/re po", {}),
    ("http://example.invalid/repo.git", {}),
    ("owner/repo@", {}),
    ("owner/repo", {"path": "/absolute"}),
    ("owner/repo", {"path": "foo/.git"}),
    ("owner/repo", {"ref": "-x"}),
    ("owner/repo", {"ref": "a\x01b"}),
])
def test_invalid_target(text, kwargs):
    with pytest.raises(UserFacingError):
        parse_target(text, **kwargs)


def test_config_default_sources(home):
    assert DEFAULT_SKILL_SOURCES == (SkillSource("skills", "https://github.com/anthropics/skills.git"),)
    assert load_config(home).skill_sources == DEFAULT_SKILL_SOURCES


def test_config_empty_sources(home):
    home.config_file.write_text("skills: {sources: []}\n")
    assert load_config(home).skill_sources == ()


def test_config_string_and_mapping_sources(home):
    home.config_file.write_text(yaml.safe_dump({"skills": {"sources": [
        "owner/repo",
        {"name": "custom", "repo": "owner/other", "path": "skills/demo", "ref": "v2"},
    ]}}))
    assert load_config(home).skill_sources == (
        SkillSource("repo", "https://github.com/owner/repo.git"),
        SkillSource("custom", "https://github.com/owner/other.git", "skills/demo", "v2"),
    )


def test_config_duplicate_names(home):
    home.config_file.write_text("skills: {sources: [owner/repo, another/repo]}\n")
    with pytest.raises(UserFacingError, match="重复"):
        load_config(home)


def test_home_cache_and_base_root(tmp_path):
    env = {"PION_AGENT_HOME": str(tmp_path)}
    default = resolve_home(env=env)
    profile = resolve_home("work", env=env)
    assert default.base_root == default.root == tmp_path
    assert profile.base_root == tmp_path
    assert profile.cache_dir == tmp_path / "profiles/work/cache"
