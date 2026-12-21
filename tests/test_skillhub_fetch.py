import os
from dataclasses import replace

import pytest
from fakes.git_repos import commit, git, make_repo, skill_md

from pion_agent.errors import UserFacingError
from pion_agent.skillhub.fetch import fetch_source, find_skills
from pion_agent.skillhub.target import parse_target


@pytest.fixture(autouse=True)
def local_git_only(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_TEMPLATE_DIR", "")


def test_fetch_and_commit(home, tmp_path):
    repo = make_repo(tmp_path, {"skills/demo/SKILL.md": skill_md("demo", "A demo")})
    source = parse_target(str(repo), path="skills/demo")
    checkout = fetch_source(home, source)
    assert checkout.source == source
    assert checkout.commit == git(repo, "rev-parse", "HEAD")
    assert checkout.root.is_relative_to(home.cache_dir / "skill-sources")
    assert checkout.root.stat().st_mode & 0o777 == 0o700
    assert (checkout.root / "SKILL.md").stat().st_mode & 0o777 == 0o600
    [candidate] = find_skills(checkout)
    assert (candidate.name, candidate.description, candidate.relative) == (
        "demo", "A demo", "skills/demo",
    )


def test_cache_reused_without_network(home, tmp_path):
    repo = make_repo(tmp_path, {"a": "contents"})
    source = parse_target(repo.as_uri())
    first = fetch_source(home, source)
    repo.rename(tmp_path / "away")
    second = fetch_source(home, source)
    assert second.commit == first.commit
    assert (second.root / "a").read_text() == "contents"


def test_refresh_and_max_age(home, tmp_path):
    repo = make_repo(tmp_path, {"contents": "first"})
    source = parse_target(repo.as_uri())
    first = fetch_source(home, source)
    second_commit = commit(repo, {"contents": "second"}, "second")
    assert fetch_source(home, source).commit == first.commit
    second = fetch_source(home, source, refresh=True)
    assert second.commit == second_commit
    assert (second.root / "contents").read_text() == "second"
    third_commit = commit(repo, {"contents": "third"}, "third")
    third = fetch_source(home, source, max_age=0)
    assert third.commit == third_commit
    assert (first.root / "contents").read_text() == "first"
    assert (third.root / "contents").read_text() == "third"


def test_failed_refresh_preserves_cache(home, tmp_path):
    repo = make_repo(tmp_path, {"a": "contents"})
    source = parse_target(repo.as_uri())
    first = fetch_source(home, source)
    repo.rename(tmp_path / "away")
    with pytest.raises(UserFacingError):
        fetch_source(home, source, refresh=True)
    assert fetch_source(home, source) == first
    assert (first.root / "a").read_text() == "contents"


def test_refresh_replaces_same_commit_snapshot(home, tmp_path):
    repo = make_repo(tmp_path, {"a": "original"})
    source = parse_target(repo.as_uri())
    first = fetch_source(home, source)
    (first.root / "a").write_text("changed in cache")
    second = fetch_source(home, source, refresh=True)
    assert second.commit == first.commit
    assert (second.root / "a").read_text() == "original"
    assert fetch_source(home, source) == second


def test_ref_branch_and_tag(home, tmp_path):
    repo = make_repo(tmp_path, {"contents": "tag"})
    tag_commit = git(repo, "rev-parse", "HEAD")
    git(repo, "tag", "v1")
    git(repo, "switch", "-c", "feature/demo")
    new_commit = commit(repo, {"contents": "branch"}, "feature")
    source = parse_target(repo.as_uri())
    assert fetch_source(home, replace(source, ref="v1")).commit == tag_commit
    checkout = fetch_source(home, replace(source, ref="feature/demo"))
    assert checkout.commit == new_commit
    assert (checkout.root / "contents").read_text() == "branch"


def test_missing_path(home, tmp_path):
    repo = make_repo(tmp_path, {"a": "contents"})
    with pytest.raises(UserFacingError, match="missing"):
        fetch_source(home, parse_target(repo.as_uri(), path="missing"))


def test_find_single_and_multiple(home, tmp_path):
    repo = make_repo(tmp_path, {
        "SKILL.md": skill_md("single", "At root"),
        "nested/a/SKILL.md": skill_md("a", "First"),
        "nested/b/SKILL.md": skill_md("b", "Second"),
    })
    source = parse_target(repo.as_uri())
    [single] = find_skills(fetch_source(home, source))
    assert (single.name, single.relative) == ("single", ".")
    nested = find_skills(fetch_source(home, replace(source, path="nested")))
    assert [(item.name, item.relative) for item in nested] == [
        ("a", "nested/a"), ("b", "nested/b"),
    ]


def test_find_skips_invalid_and_hidden(home, tmp_path):
    repo = make_repo(tmp_path, {
        "invalid/SKILL.md": "bad frontmatter",
        ".hidden/SKILL.md": skill_md("hidden", "Hidden"),
        "a/b/c/d/SKILL.md": skill_md("d", "At depth four"),
        "a/b/c/d/e/SKILL.md": skill_md("e", "Too deep"),
    })
    (repo / "link").symlink_to("a/b/c/d", target_is_directory=True)
    git(repo, "add", "--all")
    git(repo, "commit", "-m", "add link")
    source = parse_target(repo.as_uri())
    checkout = fetch_source(home, source)
    assert [item.name for item in find_skills(checkout)] == ["d"]
    with pytest.raises(UserFacingError, match="符号链接"):
        fetch_source(home, replace(source, path="link"))


def test_git_dir_not_exposed(home, tmp_path):
    repo = make_repo(tmp_path, {"SKILL.md": skill_md("demo", "At root")})
    checkout = fetch_source(home, parse_target(repo.as_uri()))
    [item] = find_skills(checkout)
    assert list(item.directory.iterdir()) == [checkout.root / "SKILL.md"]
