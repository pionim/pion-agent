import hashlib
import os
import shutil
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from pion_agent.config import SkillSource
from pion_agent.errors import UserFacingError
from pion_agent.skillhub import Checkout
from pion_agent.skills import SkillLibrary


@pytest.fixture
def manage():
    from pion_agent.skillhub import manage

    return manage


@pytest.fixture
def market(tmp_path, monkeypatch, manage):
    root = tmp_path / "checkout"
    root.mkdir()
    source = SkillSource("fixture", "https://user:secret@example.invalid/repo.git")
    checkout = Checkout(source, root, "a" * 40)

    def fetch(home, requested, *, refresh=False):
        assert requested.url == source.url
        tree = checkout.root / requested.path
        return replace(checkout, source=requested, root=tree)

    monkeypatch.setattr(manage, "fetch_source", fetch)
    return source, root


def make_skill(root, name="demo", description="Useful reports"):
    directory = root / name
    directory.mkdir()
    (directory / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n正文\n", encoding="utf-8",
    )
    return directory


def install(manage, home, market):
    source, root = market
    directory = make_skill(root)
    (directory / "run.sh").write_text("echo old\n")
    (directory / "run.sh").chmod(0o755)
    plan = manage.plan_install(home, source)
    record = manage.apply_install(home, plan)
    return directory, record


def test_search_matches_all_terms(manage, home, market):
    source, root = market
    make_skill(root)
    make_skill(root, "other")
    found, errors = manage.search(home, [source], " dEmO   REPORTS ")
    assert [(s.name, c.name) for s, c in found] == [("fixture", "demo")]
    assert errors == []


def test_search_reports_failing_source_and_continues(manage, home, market, monkeypatch):
    source, root = market
    make_skill(root)
    fetch = manage.fetch_source
    bad = replace(source, name="broken")

    def failing(home, requested, *, refresh=False):
        assert refresh
        if requested is bad:
            raise UserFacingError(f"连接失败 {bad.url}")
        return fetch(home, requested)

    monkeypatch.setattr(manage, "fetch_source", failing)
    found, errors = manage.search(home, [bad, source], "", refresh=True)
    assert [candidate.name for _, candidate in found] == ["demo"]
    assert len(errors) == 1
    assert "broken" in errors[0] and "连接失败" in errors[0] and "secret" not in errors[0]


def test_search_limit_50(manage, home, market):
    source, root = market
    for number in range(55):
        make_skill(root, f"skill-{number:02d}")
    found, errors = manage.search(home, [source], "reports")
    assert [candidate.name for _, candidate in found] == [f"skill-{i:02d}" for i in range(50)]
    assert errors == []


def test_install_single(manage, home, market):
    from pion_agent.skillhub import Records

    directory, record = install(manage, home, market)
    target = home.skills_dir / "demo"
    assert (target / "SKILL.md").read_bytes() == (directory / "SKILL.md").read_bytes()
    assert stat.S_IMODE((target / "SKILL.md").stat().st_mode) == 0o600
    assert stat.S_IMODE((target / "run.sh").stat().st_mode) == 0o700
    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    assert Records(home.skills_dir).get("demo") == record
    assert record.commit == "a" * 40
    assert record.files == {
        "SKILL.md": hashlib.sha256((target / "SKILL.md").read_bytes()).hexdigest(),
        "run.sh": hashlib.sha256(b"echo old\n").hexdigest(),
    }
    skills, broken = SkillLibrary(home.skills_dir, env={}, toolsets=()).scan()
    assert [skill.name for skill in skills] == ["demo"]
    assert broken == []


def test_install_multiple_requires_name(manage, home, market):
    source, root = market
    make_skill(root)
    make_skill(root, "other")
    with pytest.raises(UserFacingError, match="demo.*other"):
        manage.plan_install(home, source)
    assert manage.plan_install(home, source, name="other").candidate.relative == "other"


def test_install_conflict_local(manage, home, market):
    source, root = market
    make_skill(root)
    local = make_skill(home.skills_dir, description="Local")
    original = (local / "SKILL.md").read_bytes()
    with pytest.raises(UserFacingError, match="冲突"):
        manage.plan_install(home, source)
    assert list(home.skills_dir.iterdir()) == [local]
    assert (local / "SKILL.md").read_bytes() == original


def test_install_same_source_suggests_update(manage, home, market):
    install(manage, home, market)
    with pytest.raises(UserFacingError, match="skills update"):
        manage.plan_install(home, market[0])


def test_install_rejected_writes_nothing(manage, home, market):
    source, root = market
    remote = make_skill(root)
    (remote / "link").symlink_to(remote / "SKILL.md")
    local = make_skill(home.skills_dir, "local")
    with pytest.raises(UserFacingError, match="符号链接"):
        manage.plan_install(home, source)
    assert list(home.skills_dir.iterdir()) == [local]


def test_install_failure_leaves_no_staging(manage, home, market, monkeypatch):
    source, root = market
    remote = make_skill(root)
    for name in ("one", "two"):
        (remote / name).touch()
    plan = manage.plan_install(home, source)
    copy = shutil.copyfileobj
    copied = []

    def fail_third(src, dst, **kwargs):
        copied.append(src)
        if len(copied) == 3:
            raise OSError("disk full")
        return copy(src, dst, **kwargs)

    monkeypatch.setattr(shutil, "copyfileobj", fail_third)
    with pytest.raises(UserFacingError):
        manage.apply_install(home, plan)
    assert len(copied) == 3
    assert list(home.skills_dir.iterdir()) == []


def test_update_second_rename_failure_restores_old(manage, home, market, monkeypatch):
    directory, _ = install(manage, home, market)
    (directory / "run.sh").write_text("new")
    plan = manage.plan_update(home, "demo")
    record_path = home.skills_dir / ".installed.json"
    original = record_path.read_bytes()
    rename = Path.rename
    calls = []

    def fail_second(path, target):
        calls.append((path, target))
        if len(calls) == 2:
            assert ".staging-" in str(path)
            assert target == home.skills_dir / "demo"
            raise OSError("rename failed")
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", fail_second)
    with pytest.raises(UserFacingError):
        manage.apply_update(home, plan)
    assert (home.skills_dir / "demo" / "run.sh").read_text() == "echo old\n"
    assert record_path.read_bytes() == original
    assert not list(home.skills_dir.glob(".staging-*"))
    assert not list((home.skills_dir / ".trash").iterdir())


def test_update_none_when_unchanged(manage, home, market, monkeypatch):
    install(manage, home, market)
    fetch = manage.fetch_source

    def require_refresh(home, source, *, refresh=False):
        assert refresh
        return fetch(home, source)

    monkeypatch.setattr(manage, "fetch_source", require_refresh)
    assert manage.plan_update(home, "demo") is None


def test_update_applies_and_trashes_old(manage, home, market, monkeypatch):
    from pion_agent.skillhub import Records

    directory, _ = install(manage, home, market)
    (directory / "run.sh").unlink()
    (directory / "new.txt").write_text("new")
    with (directory / "SKILL.md").open("a") as stream:
        stream.write("updated")
    fetch = manage.fetch_source

    def new_commit(*args, **kwargs):
        return replace(fetch(*args, **kwargs), commit="b" * 40)

    monkeypatch.setattr(manage, "fetch_source", new_commit)
    plan = manage.plan_update(home, "demo")
    assert plan.changes == ("SKILL.md", "new.txt", "run.sh")
    record = manage.apply_update(home, plan)
    assert Records(home.skills_dir).get("demo") == record
    assert record.commit == "b" * 40
    assert (home.skills_dir / "demo" / "new.txt").read_text() == "new"
    assert not (home.skills_dir / "demo" / "run.sh").exists()
    [old] = (home.skills_dir / ".trash").glob("demo-*")
    assert (old / "run.sh").read_text() == "echo old\n"


def test_update_refuses_local_changes(manage, home, market):
    install(manage, home, market)
    local = home.skills_dir / "demo" / "run.sh"
    local.write_text("local edit")
    with pytest.raises(UserFacingError, match="run.sh"):
        manage.plan_update(home, "demo")
    assert local.read_text() == "local edit"


def test_update_force_overwrites(manage, home, market):
    directory, _ = install(manage, home, market)
    local = home.skills_dir / "demo" / "run.sh"
    local.write_text("local edit")
    (directory / "run.sh").write_text("new")
    manage.apply_update(home, manage.plan_update(home, "demo", force=True))
    assert local.read_text() == "new"
    [old] = (home.skills_dir / ".trash").glob("demo-*/run.sh")
    assert old.read_text() == "local edit"


def test_update_unrecorded_skill(manage, home):
    make_skill(home.skills_dir)
    with pytest.raises(UserFacingError, match="不是从技能市场安装的"):
        manage.plan_update(home, "demo")


def test_update_new_version_rejected_keeps_old(manage, home, market):
    directory, _ = install(manage, home, market)
    (directory / "link").symlink_to(directory / "SKILL.md")
    before = (home.skills_dir / ".installed.json").read_bytes()
    with pytest.raises(UserFacingError, match="符号链接"):
        manage.plan_update(home, "demo")
    assert (home.skills_dir / "demo" / "run.sh").read_text() == "echo old\n"
    assert (home.skills_dir / ".installed.json").read_bytes() == before
    assert not (home.skills_dir / "demo" / "link").exists()


def test_remove_installed_and_local(manage, home, market):
    from pion_agent.skillhub import Records

    install(manage, home, market)
    make_skill(home.skills_dir, "local")
    for name in ("demo", "local"):
        moved = manage.remove(home, name)
        assert moved.parent == home.skills_dir / ".trash"
        assert (moved / "SKILL.md").is_file()
        assert not (home.skills_dir / name).exists()
    assert Records(home.skills_dir).all() == {}


def test_copy_starts_with_private_file_permissions(manage, home, market, monkeypatch):
    source, root = market
    make_skill(root)
    copy = shutil.copyfileobj
    checked = []

    def inspect(src, dst, *args, **kwargs):
        checked.append(stat.S_IMODE(os.fstat(dst.fileno()).st_mode))
        return copy(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, "copyfileobj", inspect)
    manage.apply_install(home, manage.plan_install(home, source))
    assert checked == [0o600]


def test_source_mutation_after_approval_rejected(manage, home, market):
    source, root = market
    remote = make_skill(root)
    file = remote / "note.txt"
    file.write_text("first")
    plan = manage.plan_install(home, source)
    file.write_text("other")
    with pytest.raises(UserFacingError, match="计划后"):
        manage.apply_install(home, plan)
    assert list(home.skills_dir.iterdir()) == []


def test_install_and_update_from_local_git(manage, home, tmp_path, monkeypatch):
    from fakes.git_repos import commit, git, make_repo, skill_md

    from pion_agent.gitio import git_available
    from pion_agent.skillhub import parse_target

    assert git_available()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_TEMPLATE_DIR", "")
    repo = make_repo(tmp_path, {
        "group/demo/SKILL.md": skill_md("demo", "Sample"),
        "group/demo/notes.txt": "first",
    })
    source = parse_target(repo.as_uri(), path="group", ref="main")
    plan = manage.plan_install(home, source)
    first = manage.apply_install(home, plan)
    assert first.commit == git(repo, "rev-parse", "HEAD")
    assert first.path == "group/demo"
    second = commit(repo, {"group/demo/notes.txt": "second"}, "next revision")
    plan = manage.plan_update(home, "demo")
    assert plan.changes == ("notes.txt",)
    assert manage.apply_update(home, plan).commit == second
    assert (home.skills_dir / "demo" / "notes.txt").read_text() == "second"


@pytest.mark.parametrize("field", ["commit", "source"])
def test_approval_cannot_be_transferred_to_changed_plan(home, tmp_path, field, manage):

    checkout = manage.Checkout(SkillSource("demo", "https://example.invalid/demo", "", None),
                               tmp_path, "a" * 40)
    candidate = manage.Candidate("demo", "Demo", tmp_path, ".")
    plan = manage.Plan("demo", candidate, checkout, manage.Audit((), (), (), 0), ())
    approval = manage.SkillApproval(plan, "request-id", "once")
    value = "b" * 40 if field == "commit" else replace(
        checkout.source, url="https://example.invalid/new"
    )
    changed = replace(plan, checkout=replace(checkout, **{field: value}))
    with pytest.raises(UserFacingError, match="审批"):
        manage.apply_install(home, changed, approval=approval)
