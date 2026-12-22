from dataclasses import FrozenInstanceError

import pytest

from pion_agent.skills import Skill, SkillError, SkillLibrary


def make_skill(root, path, header=None, body="使用说明"):
    directory = root / path
    directory.mkdir(parents=True, exist_ok=True)
    if header is None:
        header = f"name: {directory.name}\ndescription: Example skill"
    (directory / "SKILL.md").write_text(f"---\n{header}\n---\n{body}\n", encoding="utf-8")
    return directory


@pytest.fixture
def library(tmp_path):
    return SkillLibrary(tmp_path, env={}, toolsets=(), platform="win32")


def test_with_allowed_filters_every_read(tmp_path, library):
    make_skill(tmp_path, "a")
    make_skill(tmp_path, "b")
    make_skill(tmp_path, "bad", "name: [")
    limited = library.with_allowed(frozenset({"a"}))
    skills, broken = limited.scan()
    assert ([skill.name for skill in skills], broken) == (["a"], [])
    assert limited.get("b") is None
    for operation in (limited.read, limited.files):
        with pytest.raises(SkillError, match="Unknown skill"):
            operation("b")
    assert len(library.scan()[0]) == 2


def test_create_refuses_name_of_hidden_skill(tmp_path, library):
    make_skill(tmp_path, "b")
    content = "---\nname: b\ndescription: x\n---\n"
    with pytest.raises(SkillError, match="already exists"):
        library.with_allowed(frozenset()).create("b", content, category="other")
    assert not (tmp_path / "other" / "b").exists()


def test_scan_flat_and_categorized(tmp_path, library):
    flat = make_skill(tmp_path, "z-flat")
    grouped = make_skill(tmp_path, "writing/a-grouped")
    deep = make_skill(tmp_path, "writing/topic/m-directory", "name: m-deep\ndescription: Deep")
    skills, broken = library.scan()
    assert broken == []
    assert [(s.name, s.category, s.directory) for s in skills] == [
        ("a-grouped", "writing", grouped),
        ("m-deep", "writing", deep),
        ("z-flat", None, flat),
    ]
    assert library.get("z-flat") == Skill(
        "z-flat", "Example skill", flat, None, (),
        {"name": "z-flat", "description": "Example skill"},
    )
    assert library.get("m-directory") is None
    with pytest.raises(FrozenInstanceError):
        skills[0].name = "changed"


def test_scan_skips_dot_dirs_and_nested_below_skill(tmp_path, library):
    make_skill(tmp_path, ".hidden/hidden")
    make_skill(tmp_path, "visible/child")
    make_skill(tmp_path, "visible")
    make_skill(tmp_path, "one/two/three/too-deep")
    assert [skill.name for skill in library.scan()[0]] == ["visible"]


def test_scan_reads_disk_each_time(tmp_path, library):
    assert library.scan() == ([], [])
    directory = make_skill(tmp_path, "new")
    assert library.get("new").description == "Example skill"
    make_skill(tmp_path, "new", "name: new\ndescription: Edited")
    assert library.get("new").description == "Edited"
    (directory / "SKILL.md").unlink()
    assert library.get("new") is None


@pytest.mark.parametrize(
    ("bad_content", "reason"),
    [
        ("name: bad", "frontmatter"),
        ("---\nname: [bad\n---\n", "YAML"),
        ("---\nname: bad\ndescription: 2000-99-99\n---\n", "YAML"),
        ("---\nname: bad\n---\n", "description"),
        ("---\nname: Bad\ndescription: Bad name\n---\n", "name"),
        ("---\nname: bad\ndescription: " + "x" * 1025 + "\n---\n", "description"),
        ("---\nname: good\ndescription: Duplicate name\n---\n", "duplicate"),
    ],
    ids=[
        "no-header", "yaml", "bad-yaml-date", "missing-description", "uppercase",
        "long-description", "duplicate",
    ],
)
def test_broken_skills_reported_not_fatal(tmp_path, library, bad_content, reason):
    good = make_skill(tmp_path, "a-good", "name: good\ndescription: Good")
    bad = make_skill(tmp_path, "z-bad")
    (bad / "SKILL.md").write_text(bad_content, encoding="utf-8")
    skills, broken = library.scan()
    assert [(skill.name, skill.directory) for skill in skills] == [("good", good)]
    assert [item.directory for item in broken] == [bad]
    assert reason.lower() in broken[0].reason.lower()


def test_missing_requirements(tmp_path, library, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    make_skill(tmp_path, "checked", """name: checked
description: Prerequisites
platforms: [macos, linux]
required_environment_variables: [TOKEN, {name: OTHER}]
prerequisites:
  env_vars: [THIRD]
  commands: [skill-command]
requires_toolsets: [web, file]
""")
    assert set(library.get("checked").missing) == {
        "platform: macos, linux", "env: TOKEN", "env: OTHER", "env: THIRD",
        "command: skill-command", "toolset: web", "toolset: file",
    }
    command = tmp_path / "skill-command"
    command.write_text("#!/bin/sh\n", encoding="utf-8")
    command.chmod(0o700)
    ready = SkillLibrary(
        tmp_path, env={"TOKEN": "present", "OTHER": "present", "THIRD": "present"},
        toolsets={"web", "file"}, platform="darwin",
    )
    assert ready.get("checked").missing == ()
    make_skill(tmp_path, "malformed", """name: malformed
description: Bad requirement types
platforms: 3
required_environment_variables: TOKEN
prerequisites: [command]
requires_toolsets: web
""")
    assert library.get("malformed").missing == ()
    make_skill(tmp_path, "scalar", "name: scalar\ndescription: Platform\nplatforms: windows")
    assert library.get("scalar").missing == ()
    empty = SkillLibrary(tmp_path, env={"TOKEN": ""}, toolsets=(), platform="linux")
    assert "env: TOKEN" in empty.get("checked").missing


def test_read_default_and_supporting_file(tmp_path, library):
    directory = make_skill(tmp_path, "demo")
    (directory / "references").mkdir()
    (directory / "references" / "info.md").write_text("细节", encoding="utf-8")
    (directory / "assets.txt").write_text("资源", encoding="utf-8")
    assert library.read("demo") == "---\nname: demo\ndescription: Example skill\n---\n使用说明\n"
    assert library.read("demo", "references/info.md") == "细节"
    assert library.files("demo") == ["assets.txt", "references/info.md"]


def test_read_rejects_absolute_and_parent_paths(tmp_path, library):
    directory = make_skill(tmp_path, "demo")
    (tmp_path / "secret.txt").write_text("secret", encoding="utf-8")
    for path in (str(directory / "SKILL.md"), "../secret.txt", "../demo/SKILL.md"):
        with pytest.raises(SkillError, match="path"):
            library.read("demo", path)


def test_read_rejects_symlink_escaping_skill_dir(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    root = tmp_path / "skills"
    library = SkillLibrary(root, env={}, toolsets=())
    directory = make_skill(root, "demo")
    (directory / "outside.txt").symlink_to(secret)
    (directory / "inside.txt").symlink_to("notes.txt")
    (directory / "notes.txt").write_text("notes", encoding="utf-8")
    with pytest.raises(SkillError, match="path"):
        library.read("demo", "outside.txt")
    assert library.read("demo", "inside.txt") == "notes"
    assert library.files("demo") == ["inside.txt", "notes.txt"]
    broken = root / "linked"
    broken.mkdir()
    (broken / "SKILL.md").symlink_to(directory / "SKILL.md")
    assert [item.directory for item in library.scan()[1]] == [broken]


def test_read_truncates_large_file(tmp_path, library):
    directory = make_skill(tmp_path, "demo")
    (directory / "large.txt").write_text("字" * 100_012, encoding="utf-8")
    result = library.read("demo", "large.txt")
    assert result[:100_000] == "字" * 100_000
    assert "truncated" in result[100_000:]
    assert "100012" in result[100_000:]


@pytest.mark.parametrize("payload", [b"\xff\xfe", b"valid UTF-8\x00binary"])
def test_read_binary_file_reports_error(tmp_path, library, payload):
    directory = make_skill(tmp_path, "demo")
    (directory / "binary.dat").write_bytes(payload)
    with pytest.raises(SkillError, match="UTF-8"):
        library.read("demo", "binary.dat")


_DEMO = "---\nname: demo\ndescription: Example\n---\nOriginal body\n"


def test_create_then_listed(tmp_path, library):
    skill = library.create("demo", _DEMO, category="writing")
    assert skill.directory == tmp_path / "writing" / "demo"
    assert (skill.name, skill.description, skill.category) == ("demo", "Example", "writing")
    assert library.scan() == ([skill], [])
    assert library.read("demo") == _DEMO


@pytest.mark.parametrize("name, category, content", [
    ("other", None, _DEMO),
    ("../demo", None, _DEMO),
    ("demo", "../writing", _DEMO),
])
def test_create_name_mismatch_rejected(tmp_path, library, name, category, content):
    with pytest.raises(SkillError):
        library.create(name, content, category=category)
    assert list(tmp_path.iterdir()) == []


def test_create_duplicate_rejected(tmp_path, library):
    original = make_skill(tmp_path, "writing/other", "name: demo\ndescription: Original")
    with pytest.raises(SkillError, match="exist"):
        library.create("demo", _DEMO)
    assert library.get("demo").directory == original
    assert library.get("demo").description == "Original"
    assert not (tmp_path / "demo").exists()


@pytest.mark.parametrize("content", ["no header", "---\nname: demo\n---\n", _DEMO + "字" * 100_000])
def test_create_invalid_frontmatter_writes_nothing(tmp_path, library, content):
    with pytest.raises(SkillError):
        library.create("demo", content, category="writing")
    assert not (tmp_path / "writing").exists()
    assert library.scan() == ([], [])


def test_edit_keeps_name(tmp_path, library):
    directory = make_skill(tmp_path, "demo")
    skill = library.edit("demo", _DEMO)
    assert skill == library.get("demo")
    assert skill.directory == directory
    assert library.read("demo") == _DEMO
    for invalid in (_DEMO.replace("name: demo", "name: changed"), "no header"):
        with pytest.raises(SkillError):
            library.edit("demo", invalid)
        assert library.read("demo") == _DEMO


def test_patch_unique_occurrence(tmp_path, library):
    directory = make_skill(tmp_path, "demo", body="before repeat repeat aaa")
    for old in ("absent", "repeat", "aa", ""):
        with pytest.raises(SkillError):
            library.patch("demo", old, "changed")
        assert library.read("demo").endswith("before repeat repeat aaa\n")
    library.patch("demo", "before", "after")
    assert library.read("demo").endswith("after repeat repeat aaa\n")
    supporting = directory / "existing.txt"
    supporting.write_bytes(b"keep\r\nremove\r\n")
    library.patch("demo", "remove\r\n", "", file_path="existing.txt")
    assert supporting.read_bytes() == b"keep\r\n"


def test_patch_breaking_frontmatter_rejected_and_file_unchanged(tmp_path, library):
    directory = make_skill(tmp_path, "demo")
    marker = directory / "SKILL.md"
    alias = directory / "marker.md"
    alias.symlink_to(marker)
    before = marker.read_bytes()
    for path in (None, "marker.md", "skill.md"):
        with pytest.raises(SkillError):
            library.patch("demo", "name: demo", "name: changed", file_path=path)
        assert marker.read_bytes() == before


def test_write_file_only_in_allowed_subdirs(tmp_path, library):
    directory = make_skill(tmp_path, "demo")
    library.write_file("demo", "scripts/run.sh", "echo ok")
    assert library.read("demo", "scripts/run.sh") == "echo ok"

    outside = tmp_path / "outside"
    outside.mkdir()
    (directory / "assets").symlink_to(outside, target_is_directory=True)
    (directory / "scripts" / "marker.md").symlink_to(directory / "SKILL.md")
    for path in ("run.sh", "../x", "/abs", "scripts/../../x", "assets/new", "scripts/marker.md"):
        with pytest.raises(SkillError):
            library.write_file("demo", path, "unexpected")
    with pytest.raises(SkillError):
        library.write_file("demo", "scripts/run.sh", "字" * 1_000_001)
    assert list(outside.iterdir()) == []
    assert library.read("demo", "scripts/run.sh") == "echo ok"
    assert library.get("demo").description == "Example skill"


def test_remove_file_cannot_remove_skill_md(tmp_path, library):
    directory = make_skill(tmp_path, "demo")
    (directory / "alias.md").symlink_to("SKILL.md")
    for path in ("SKILL.md", "./SKILL.md", "alias.md", "skill.md"):
        with pytest.raises(SkillError):
            library.remove_file("demo", path)
    note = directory / "note.txt"
    note.write_text("note", encoding="utf-8")
    library.remove_file("demo", "note.txt")
    assert not note.exists()
    assert (directory / "SKILL.md").is_file()


def test_delete_moves_to_trash_and_unlists(tmp_path, library):
    directory = make_skill(tmp_path, "writing/demo")
    (directory / "note.txt").write_text("note", encoding="utf-8")
    old = library.read("demo")
    moved = library.delete("demo")
    assert moved.parent == tmp_path / ".trash"
    assert moved.name.startswith("demo-") and moved.name.endswith("Z")
    assert (moved / "SKILL.md").read_text(encoding="utf-8") == old
    assert (moved / "note.txt").read_text(encoding="utf-8") == "note"
    assert not directory.exists()
    assert library.scan() == ([], [])


def test_edit_failed_atomic_replace_preserves_file(tmp_path, library, monkeypatch):
    directory = make_skill(tmp_path, "demo")
    marker = directory / "SKILL.md"
    before = marker.read_bytes()

    def fail_replace(source, target):
        assert source.parent == marker.parent
        assert source.read_text(encoding="utf-8") == _DEMO
        assert target == marker
        raise OSError("simulated replace failure")

    monkeypatch.setattr(type(marker), "replace", fail_replace)
    with pytest.raises(SkillError):
        library.edit("demo", _DEMO)
    assert marker.read_bytes() == before
    assert list(directory.iterdir()) == [marker]
