import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from pion_agent.agent import TurnContext
from pion_agent.approval import SELF_MODIFY
from pion_agent.config import Config
from pion_agent.identity import Role
from pion_agent.paths import resolve_home
from pion_agent.tools.files import TOOLS, resolve_path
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


async def test_tilde_and_relative_paths(ctx, call, sample, monkeypatch):
    monkeypatch.setenv("HOME", str(sample.parent))
    assert resolve_path(sample.name, ctx) == resolve_path(f"~/{sample.name}", ctx) == sample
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
