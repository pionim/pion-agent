import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from pion_agent.agent import TurnContext
from pion_agent.approval import SELF_MODIFY
from pion_agent.config import Config
from pion_agent.identity import Role
from pion_agent.paths import DEFAULT_PROFILE, Home, resolve_home
from pion_agent.tools.files import TOOLS, _mutate, _ProtectedPaths
from pion_agent.tools.registry import ToolContext, ToolRegistry


@pytest.fixture
def ctx(home, tmp_path):
    return ToolContext(
        TurnContext("conversation", "local", "chat", Role.OWNER, "主人"),
        1, home, Config({}, None, None, terminal_cwd=str(tmp_path)), {}, asyncio.Event(),
        {"approvals": AsyncMock(return_value=True)},
    )


@pytest.fixture
def call(ctx):
    registry = ToolRegistry()
    for tool in TOOLS:
        registry.register(tool)

    async def invoke(name, **args):
        result = await registry.dispatch(name, json.dumps(args), ctx, frozenset({"file"}))
        assert len(result) <= 100_000
        return json.loads(result)

    return invoke


@pytest.fixture
def sample(tmp_path):
    path = tmp_path / "sample.txt"
    path.write_text("one\ntwo\nthree\nfour\n")
    return path


@pytest.fixture
def limited(ctx, home):
    from test_skills import make_skill

    for name in ("a", "b"):
        make_skill(home.skills_dir, name)
    ctx.config = replace(ctx.config, dm_skills={"local:chat": ("a",)})
    return home.skills_dir


async def test_read_is_limited_to_granted_skills(call, limited, home, tmp_path):
    from test_skills import make_skill

    permitted = limited / "a" / "SKILL.md"
    assert "使用说明" in (await call("read_file", path=str(permitted)))["content"]
    assert "使用说明" in (await call("read_file", path=str(permitted.relative_to(tmp_path))))["content"]
    hidden = limited / "b" / "SKILL.md"
    (tmp_path / "link").symlink_to(hidden)
    (limited / "a" / "leak").symlink_to(hidden)
    other = make_skill(home.base_root / "profiles" / "work" / "skills", "a")
    archived = make_skill(limited, ".trash/a")
    denied = [
        limited, limited / "b", hidden, limited / "missing",
        hidden.relative_to(tmp_path), limited / "a" / ".." / "b" / "SKILL.md",
        tmp_path / "link", limited / "a" / "leak", other / "SKILL.md", archived / "SKILL.md",
        home.root / "SKILLS" / "B" / "SKILL.md",
    ]
    errors = {(await call("read_file", path=str(path)))["error"] for path in denied}
    assert len(errors) == 1
    assert (await call("read_file", path=str(permitted.parent)))["entries"] == ["SKILL.md"]


def test_protected_skill_root_handles_case_and_unicode_normalization(tmp_path):
    home = Home(tmp_path / "café", DEFAULT_PROFILE)
    alias = tmp_path / "CAFE\u0301" / "SKILLS" / "hidden" / "SKILL.md"
    assert _ProtectedPaths(home, frozenset()).classify(alias) == "skill"
    assert _ProtectedPaths(home).classify(alias) is None


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Data volume alias")
async def test_skill_volume_aliases_cannot_read_write_or_search(call, limited, tmp_path):
    hidden = limited / "b" / "SKILL.md"
    volume = Path("/System/Volumes/Data")
    alternate_root = volume / limited.relative_to("/")
    alternate = alternate_root / "b" / "SKILL.md"
    assert alternate.samefile(hidden)
    link = tmp_path / "alternate"
    link.symlink_to(alternate)
    info = hidden.stat()
    inode_alias = Path(f"/.vol/{info.st_dev}/{info.st_ino}")
    for path in (alternate, link, inode_alias):
        assert "error" in await call("read_file", path=str(path))
        assert "error" in await call("search_files", path=str(path), pattern="使用说明")
        assert "error" in await call("write_file", path=str(path), content="changed")
        assert "error" in await call("patch", path=str(path), old_string="使用说明", new_string="changed")
    assert "error" in await call("write_file", path=str(alternate.parent / "new.md"), content="x")
    assert not (hidden.parent / "new.md").exists()
    result = await call("search_files", path=str(alternate_root), pattern="使用说明")
    assert [match["path"] for match in result["matches"]] == ["a/SKILL.md"]
    assert "使用说明" in hidden.read_text(encoding="utf-8")


@pytest.mark.parametrize("profile", ["default", "work"])
async def test_skill_source_cache_is_hidden(call, limited, home, profile):
    root = home.root if profile == "default" else home.base_root / "profiles" / profile
    cached = root / "cache" / "skill-sources" / "entry" / "SKILL.md"
    cached.parent.mkdir(parents=True)
    cached.write_text("cached skill", encoding="utf-8")
    assert "error" in await call("read_file", path=str(cached))
    assert "error" in await call("search_files", path=str(cached.parent), pattern="cached skill")
    assert (await call("search_files", path=str(root), pattern="cached skill"))["matches"] == []


def test_non_default_profile_cannot_read_default_skill(home):
    from test_skills import make_skill

    default = make_skill(home.skills_dir, "a") / "SKILL.md"
    work = Home(home.base_root / "profiles" / "work", "work")
    make_skill(work.skills_dir, "a")
    assert _ProtectedPaths(work, frozenset({"a"})).classify(default) == "skill"


def test_write_recheck_denies_granted_skill(ctx, limited):
    path = limited / "a" / "new.md"
    result = _mutate(path, path.resolve(), {"content": "changed"}, ctx, "write_file", None)
    assert "error" in result
    assert not path.exists()


async def test_hidden_lexical_skill_path_is_denied_even_if_symlink_points_out(call, limited, sample):
    alias = limited / "b" / "outside.txt"
    alias.symlink_to(sample)
    assert "error" in await call("read_file", path=str(alias))


async def test_search_skips_ungranted_skills(call, limited, home):
    (limited / "a" / "leak").symlink_to(limited / "b" / "SKILL.md")
    result = await call("search_files", path=str(home.root), pattern="使用说明")
    assert [match["path"] for match in result["matches"]] == ["skills/a/SKILL.md"]
    result = await call("search_files", path=str(limited), pattern="*", target="files")
    assert result["files"] == ["a/SKILL.md"]
    assert "error" in await call("search_files", path=str(limited / "b"), pattern="x")


async def test_writes_into_skills_are_refused(call, limited, home, tmp_path):
    alias = tmp_path / "skill-link"
    alias.symlink_to(limited / "a", target_is_directory=True)
    other = home.base_root / "profiles" / "future" / "skills" / "a"
    for directory in (limited / "a", limited / "b", home.root / "SKILLS" / "a", alias, other):
        result = await call("write_file", path=str(directory / "new.md"), content="x")
        assert "error" in result
        assert not (directory / "new.md").exists()
    result = await call(
        "patch", path=str(limited / "a" / "SKILL.md"), old_string="使用说明", new_string="changed",
    )
    assert "error" in result
    assert "使用说明" in (limited / "a" / "SKILL.md").read_text(encoding="utf-8")


async def test_read_numbers_lines(call, sample):
    assert await call("read_file", path=sample.name) == {
        "content": "1|one\n2|two\n3|three\n4|four\n", "total_lines": 4, "truncated": False,
    }


async def test_read_offset_and_limit(call, sample):
    result = await call("read_file", path=sample.name, offset=2, limit=2)
    assert result["content"] == "2|two\n3|three\n"
    assert result["total_lines"] == 4 and result["truncated"]


async def test_read_negative_offset_reads_tail(call, sample):
    assert (await call("read_file", path=sample.name, offset=-2))["content"] == (
        "3|three\n4|four\n"
    )


async def test_read_long_file_reports_truncated_and_next_offset(call, sample):
    sample.write_text(("x" * 1999 + "\n") * 100)
    result = await call("read_file", path=sample.name)
    assert result["truncated"] and result["total_lines"] == 100
    lines = result["content"].splitlines()
    assert 0 < len(lines) < 100
    assert lines == [f"{n}|" + "x" * 1999 for n in range(1, len(lines) + 1)]
    assert result["next_offset"] == len(lines) + 1
    following = await call("read_file", path=sample.name, offset=result["next_offset"])
    assert following["content"].startswith(f'{result["next_offset"]}|')


async def test_read_long_line_is_cut(call, sample):
    sample.write_text("x" * 2100 + "\nnext\n")
    result = await call("read_file", path=sample.name)
    assert result["content"] == "1|" + "x" * 1999 + "…\n2|next\n"
    assert result["truncated"]


async def test_read_directory_lists_entries(call, sample):
    (sample.parent / "folder").mkdir()
    assert (await call("read_file", path="."))["entries"] == ["folder/", "home/", "sample.txt"]


async def test_read_binary_is_refused(call, sample):
    sample.write_bytes(b"binary\x00content")
    assert str(sample.stat().st_size) in (await call("read_file", path=sample.name))["error"]


async def test_read_missing_file_is_error(call):
    assert (await call("read_file", path="missing"))["error"]


async def test_tilde_and_relative_paths(call, sample, monkeypatch):
    monkeypatch.setenv("HOME", str(sample.parent))
    assert await call("read_file", path=f"~/{sample.name}") == await call(
        "read_file", path=sample.name,
    )


async def test_write_creates_parents_and_reports_created(call, tmp_path):
    assert await call("write_file", path="a/b/file", content="中文") == {
        "bytes_written": 6, "created": True,
    }
    assert (tmp_path / "a/b/file").read_bytes() == "中文".encode()


async def test_write_overwrites(call, sample):
    assert await call("write_file", path=sample.name, content="x") == {
        "bytes_written": 1, "created": False,
    }
    assert sample.read_bytes() == b"x"


async def test_patch_single_replacement_returns_diff(call, sample):
    result = await call("patch", path=sample.name, old_string="two", new_string="second")
    assert result["success"] and result["replacements"] == 1
    assert "-two\n+second\n" in result["diff"] and "@@" in result["diff"]
    assert sample.read_text() == "one\nsecond\nthree\nfour\n"


async def test_patch_not_found(call, sample):
    original = sample.read_bytes()
    assert (await call("patch", path=sample.name, old_string="absent", new_string="x"))["error"]
    assert sample.read_bytes() == original


async def test_patch_ambiguous_reports_count(call, sample):
    sample.write_text("hit hit hit")
    result = await call("patch", path=sample.name, old_string="hit", new_string="x")
    assert "3" in result["error"]
    assert sample.read_text() == "hit hit hit"


async def test_patch_replace_all(call, sample):
    sample.write_text("hit hit hit")
    result = await call("patch", path=sample.name, old_string="hit", new_string="x",
                        replace_all=True)
    assert result["success"] and result["replacements"] == 3
    assert sample.read_text() == "x x x"


async def test_patch_identical_strings(call, sample):
    original = sample.read_bytes()
    assert (await call("patch", path=sample.name, old_string="one", new_string="one"))["error"]
    assert sample.read_bytes() == original


async def test_search_content_with_file_glob(call, sample):
    (sample.parent / "other.md").write_text("two\n")
    result = await call("search_files", pattern="^t.o$", file_glob="*.txt")
    assert result == {
        "matches": [{"path": sample.name, "line": 2, "text": "two"}],
        "total_count": 1, "truncated": False,
    }


async def test_search_files_by_glob(call, sample):
    (sample.parent / "other.md").touch()
    assert await call("search_files", pattern="*.txt", target="files") == {
        "files": [sample.name], "total_count": 1, "truncated": False,
    }


async def test_search_pagination_is_stable(call, tmp_path):
    for name in ("z.txt", "a.txt", "b.txt"):
        (tmp_path / name).touch()
    first = await call("search_files", pattern="*.txt", target="files", limit=1)
    second = await call("search_files", pattern="*.txt", target="files", offset=1, limit=1)
    assert first == {"files": ["a.txt"], "total_count": 3, "truncated": True}
    assert second == {"files": ["b.txt"], "total_count": 3, "truncated": True}


async def test_search_skips_vcs_and_binary(call, sample):
    for name in (".git", ".venv", "node_modules", "__pycache__"):
        directory = sample.parent / name
        directory.mkdir()
        (directory / "ignored.txt").write_text("two")
    (sample.parent / "binary.txt").write_bytes(b"two\x00")
    (sample.parent / "large.txt").write_bytes(b"two\n" + b"x" * (5 * 1024 * 1024))
    result = await call("search_files", pattern="two")
    assert [match["path"] for match in result["matches"]] == [sample.name]
    assert (await call("search_files", pattern="*.txt", target="files"))["files"] == [sample.name]


@pytest.mark.parametrize("obstacle", ["loop", "long-target", "no-execute"])
async def test_search_continues_past_unusable_entries(call, sample, obstacle):
    blocker = sample.parent / "blocker"
    if obstacle == "no-execute":
        blocker.mkdir()
        (blocker / "child.txt").write_text("two", encoding="utf-8")
        blocker.chmod(0o600)
    else:
        blocker.symlink_to(blocker.name if obstacle == "loop" else "x" * 300)
    try:
        assert await call("search_files", pattern="two") == {
            "matches": [{"path": sample.name, "line": 2, "text": "two"}],
            "total_count": 1,
            "truncated": False,
        }
    finally:
        if obstacle == "no-execute":
            blocker.chmod(0o700)


async def test_search_invalid_regex(call):
    assert (await call("search_files", pattern="["))["error"]


async def test_search_context_lines(call, sample):
    result = await call("search_files", pattern="two", context=1)
    assert result["matches"] == [{"path": sample.name, "line": 2, "text": "one\ntwo\nthree"}]
    assert result["total_count"] == 1


SECRET_ERROR = {"error": "Access to the agent's secrets file is not allowed"}


async def test_env_file_cannot_be_read_written_or_patched(call, ctx):
    path = str(ctx.home.env_file)
    ctx.home.env_file.write_text("token")
    assert await call("read_file", path=path) == SECRET_ERROR
    assert await call("write_file", path=path, content="changed") == SECRET_ERROR
    assert await call("patch", path=path, old_string="token", new_string="changed") == SECRET_ERROR
    assert ctx.home.env_file.read_text() == "token"
    ctx.services["approvals"].check.assert_not_awaited()


async def test_env_file_via_symlink_and_dotdot_is_still_refused(call, ctx, tmp_path):
    ctx.home.env_file.write_text("token")
    alias = tmp_path / "alias"
    alias.symlink_to(ctx.home.env_file)
    for path in (alias, ctx.home.pairing_dir / ".." / ".env"):
        assert await call("read_file", path=str(path)) == SECRET_ERROR
        assert await call("write_file", path=str(path), content="changed") == SECRET_ERROR
    assert ctx.home.env_file.read_text() == "token"


async def test_search_never_returns_env_contents(call, ctx, tmp_path):
    ctx.home.env_file.write_text("token")
    alias = tmp_path / "alias"
    alias.symlink_to(ctx.home.env_file)
    assert await call("search_files", path=str(alias), pattern="token") == SECRET_ERROR
    assert (await call("search_files", pattern="token"))["matches"] == []
    files = (await call("search_files", pattern="*", target="files"))["files"]
    assert files == []


async def test_env_identity_is_protected_under_another_name(call, ctx, tmp_path):
    ctx.home.env_file.write_text("TOKEN=hidden", encoding="utf-8")
    alias = tmp_path / "different-name"
    alias.hardlink_to(ctx.home.env_file)
    assert await call("read_file", path=str(alias)) == SECRET_ERROR
    assert await call("write_file", path=str(alias), content="changed") == SECRET_ERROR
    assert (await call("search_files", path=str(tmp_path), pattern="TOKEN"))["matches"] == []


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Data volume alias")
async def test_env_is_hidden_from_alternate_volume_search(call, ctx):
    ctx.home.env_file.write_text("TOKEN=hidden", encoding="utf-8")
    root = Path("/System/Volumes/Data") / ctx.home.root.relative_to("/")
    assert root.samefile(ctx.home.root)
    aliases = [root / ".env"]
    if (ctx.home.root / ".ENV").exists():
        aliases.append(ctx.home.root / ".ENV")
    for alias in aliases:
        assert await call("read_file", path=str(alias)) == SECRET_ERROR
        assert await call("search_files", path=str(alias), pattern="TOKEN") == SECRET_ERROR
    assert (await call("search_files", path=str(root), pattern="TOKEN"))["matches"] == []


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Data volume alias")
async def test_writes_through_volume_alias_require_approval(call, ctx):
    root = Path("/System/Volumes/Data") / ctx.home.root.relative_to("/")
    ctx.home.config_file.write_text("old", encoding="utf-8")
    ctx.services["approvals"].check.return_value = False
    config = root / ctx.home.config_file.name
    pairing = root / "pairing" / "new"
    assert (await call("patch", path=str(config), old_string="old", new_string="new"))["status"] == "denied"
    assert (await call("write_file", path=str(pairing), content="new"))["status"] == "denied"
    assert ctx.home.config_file.read_text(encoding="utf-8") == "old"
    assert not (ctx.home.pairing_dir / "new").exists()


@pytest.mark.parametrize("relative", ["pairing", "cron", "plugins", "kanban"])
async def test_missing_guarded_directory_blocks_case_variant(call, ctx, relative):
    root = ctx.home.root / relative
    if root.exists():
        root.rmdir()
    ctx.services["approvals"].check.return_value = False
    path = ctx.home.root / relative.capitalize() / "new.json"
    assert (await call("write_file", path=str(path), content="new")).get("status") == "denied"
    assert not root.exists() and not path.exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Data volume alias")
@pytest.mark.parametrize("relative", [
    "pairing", "cron", "plugins", "kanban", "skills", "profiles/future/skills", "cache/skill-sources",
])
async def test_missing_protected_directory_blocks_alias_and_dangling_link(call, ctx, tmp_path, relative):
    root = ctx.home.root / relative
    if root.exists():
        root.rmdir()
    volume = Path("/System/Volumes/Data") / ctx.home.root.relative_to("/")
    assert volume.samefile(ctx.home.root)
    alternate = volume / relative
    alias = tmp_path / "dangling"
    alias.symlink_to(alternate, target_is_directory=True)
    skill_path = relative.startswith(("skills", "profiles/", "cache/"))
    ctx.config = replace(ctx.config, dm_skills={"local:chat": ()})
    ctx.services["approvals"].check.return_value = False
    for path in (alternate, alias):
        result = await call("write_file", path=str(path / "new.json"), content="new")
        if skill_path:
            assert result == {"error": "无法访问此技能路径"}
        else:
            assert result.get("status") == "denied"
        assert not root.exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Data volume alias")
async def test_missing_secret_file_is_protected_through_alias(call, ctx):
    assert not ctx.home.env_file.exists()
    alias = Path("/System/Volumes/Data") / ctx.home.env_file.relative_to("/")
    assert alias.parent.samefile(ctx.home.env_file.parent)
    assert await call("write_file", path=str(alias), content="TOKEN=hidden") == SECRET_ERROR
    assert not ctx.home.env_file.exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Data volume alias")
async def test_existing_kanban_root_requires_approval_through_alias(call, ctx):
    root = ctx.home.kanban_dir
    root.mkdir(exist_ok=True)
    alias = Path("/System/Volumes/Data") / root.relative_to("/")
    assert alias.samefile(root)
    ctx.services["approvals"].check.return_value = False
    assert (await call("write_file", path=str(alias / "new"), content="x")).get("status") == "denied"
    assert not (root / "new").exists()


async def test_writing_config_requires_self_modify_approval(call, ctx):
    path = ctx.home.config_file

    async def approve(*args, **kwargs):
        assert not path.exists()
        return True

    check = ctx.services["approvals"].check
    check.side_effect = approve
    assert (await call("write_file", path=str(path), content="new"))["created"]
    check.assert_awaited_once_with(ctx, action=f"写入 {path.resolve()}", risk=SELF_MODIFY)
    assert path.read_text() == "new"


async def test_writing_pairing_file_denied_leaves_file_unchanged(call, ctx):
    path = ctx.home.pairing_dir / "identity"
    path.write_text("old")
    check = ctx.services["approvals"].check
    check.return_value = False
    assert (await call("write_file", path=str(path), content="new"))["status"] == "denied"
    assert (await call("patch", path=str(path), old_string="old",
                       new_string="new"))["status"] == "denied"
    assert check.await_count == 2
    check.assert_awaited_with(ctx, action=f"写入 {path.resolve()}", risk=SELF_MODIFY)
    assert path.read_text() == "old"


async def test_other_profiles_are_protected_too(call, ctx):
    env = {"PION_AGENT_HOME": str(ctx.home.root)}
    other = resolve_home("other", env)
    other.ensure()
    other.env_file.write_text("token")
    other.config_file.write_text("old")
    ctx.home = resolve_home("current", env)
    ctx.home.ensure()
    assert await call("read_file", path=str(other.env_file)) == SECRET_ERROR
    assert await call("read_file", path=str(ctx.home.root.parent.parent / ".env")) == SECRET_ERROR
    check = ctx.services["approvals"].check
    check.return_value = False
    assert (await call("write_file", path=str(other.config_file), content="new"))["error"]
    check.assert_awaited_once_with(
        ctx, action=f"写入 {other.config_file.resolve()}", risk=SELF_MODIFY,
    )
    assert other.config_file.read_text() == "old"


async def test_config_is_readable_without_approval(call, ctx):
    ctx.home.config_file.write_text("key: value\n")
    result = await call("read_file", path=str(ctx.home.config_file))
    assert result["content"] == "1|key: value\n"
    ctx.services["approvals"].check.assert_not_awaited()


async def test_search_timeout_returns_collected_matches(call, tmp_path, monkeypatch):
    from pion_agent.tools import files

    (tmp_path / "a.txt").write_text("match")
    (tmp_path / "b.txt").write_text("match")
    real_find = files._find
    elapsed = 0

    def find(*args):
        nonlocal elapsed
        yield from real_find(*args)
        elapsed = 21

    monkeypatch.setattr(files, "time", type("Clock", (), {"monotonic": lambda: elapsed}))
    monkeypatch.setattr(files, "_find", find)
    assert await call("search_files", pattern="match") == {
        "matches": [{"path": "a.txt", "line": 1, "text": "match"}],
        "total_count": 1,
        "truncated": True,
    }


async def test_approval_cannot_be_reused_after_symlink_changes(call, ctx, tmp_path):
    original = ctx.home.config_file
    original.write_text("old")
    other = ctx.home.pairing_dir / "identity"
    other.write_text("identity")
    alias = tmp_path / "alias"
    alias.symlink_to(original)

    async def approve(*args, **kwargs):
        alias.unlink()
        alias.symlink_to(other)
        return True

    ctx.services["approvals"].check.side_effect = approve
    assert (await call("write_file", path=str(alias), content="new"))["error"]
    assert original.read_text() == "old"
    assert other.read_text() == "identity"


async def test_cron_dir_is_guarded(call, ctx):
    path = ctx.home.cron_dir / "jobs.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text("[]")
    check = ctx.services["approvals"].check
    check.return_value = False
    assert (await call("write_file", path=str(path), content="new"))["status"] == "denied"
    assert (await call("patch", path=str(path), old_string="[]", new_string="new"))["status"] == "denied"
    assert check.await_count == 2
    check.assert_awaited_with(ctx, action=f"写入 {path.resolve()}", risk=SELF_MODIFY)
    assert path.read_text() == "[]"


async def test_plugins_dir_is_guarded(call, ctx):
    path = ctx.home.plugins_dir / "example" / "plugin.py"
    path.parent.mkdir()
    path.write_text("original")
    check = ctx.services["approvals"].check
    check.return_value = False
    result = await call("write_file", path=str(path), content="replacement")
    assert result["status"] == "denied"
    check.assert_awaited_once_with(ctx, action=f"写入 {path.resolve()}", risk=SELF_MODIFY)
    assert path.read_text() == "original"
