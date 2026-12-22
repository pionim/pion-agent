from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import tempfile
import time
from collections.abc import Iterator
from difflib import unified_diff
from fnmatch import fnmatchcase
from itertools import islice
from pathlib import Path
from threading import Lock
from typing import Literal
from unicodedata import normalize

from pion_agent.approval import SELF_MODIFY, ApprovalManager
from pion_agent.errors import UserFacingError
from pion_agent.grants import skill_grant
from pion_agent.paths import DEFAULT_PROFILE, Home
from pion_agent.service import service_spec
from pion_agent.skills import SkillLibrary
from pion_agent.tools.registry import MAX_RESULT_CHARS, Tool, ToolContext

_SECRET_ERROR = "Access to the agent's secrets file is not allowed"
SKILL_PATH_ERROR = "无法访问此技能路径"
_MAX_LINES = 2000
_MAX_LINE_CHARS = 2000
_MAX_SEARCH_SIZE = 5 * 1024 * 1024
_SEARCH_SECONDS = 20
_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv"}
_WRITE_LOCK = Lock()


def _absolute_path(raw: str, ctx: ToolContext) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        cwd = Path(ctx.config.terminal_cwd).expanduser() if ctx.config.terminal_cwd else Path.home()
        path = cwd / path
    return path.absolute()


def _folded_parts(path: Path) -> tuple[str, ...]:
    return tuple(normalize("NFC", part).casefold() for part in path.parts)


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        metadata = path.stat()
    except OSError:
        return None
    return metadata.st_dev, metadata.st_ino


def _identities(paths: set[Path]) -> set[tuple[int, int]]:
    return {identity for path in paths if (identity := _identity(path)) is not None}


class _PathRoots:
    def __init__(self, paths: set[Path]):
        self.prefixes = {_folded_parts(path) for path in paths}
        self.anchors: dict[tuple[int, int], set[tuple[str, ...]]] = {}
        for path in paths:
            parts = _folded_parts(path)
            for depth, ancestor in enumerate((path, *path.parents)):
                if (identity := _identity(ancestor)) is not None:
                    self.anchors.setdefault(identity, set()).add(parts[len(parts) - depth:])
                    break

    def matches(self, lineage: list[tuple[Path, tuple[int, int] | None]]) -> set[int]:
        parts = _folded_parts(lineage[0][0])
        matches = set()
        for index, (_, identity) in enumerate(lineage):
            length = len(parts) - index
            if parts[:length] in self.prefixes:
                matches.add(index)
            if identity is not None:
                for suffix in self.anchors.get(identity, ()):
                    if parts[length:length + len(suffix)] == suffix:
                        matches.add(index - len(suffix))
        return matches


class _ProtectedPaths:
    def __init__(self, home: Home, grant: frozenset[str] | None = None):
        base = home.base_root
        homes = [home, Home(base, DEFAULT_PROFILE)]
        homes.extend(Home(path, path.name) for path in (base / "profiles").glob("*")
                     if path.is_dir())
        secrets = self._paths(
            path for profile in homes
            for path in (profile.env_file, profile.browser_state_file)
        )
        guarded = self._paths(
            path for profile in homes
            for path in (profile.config_file, profile.root / "approvals.log")
        )
        protected_files = {base / "update.json"}
        platforms = ("darwin", "linux")
        # 服务目录属于用户，可能含有从其他根目录安装的单元。
        for platform in platforms:
            unit = service_spec(Home(base, DEFAULT_PROFILE), platform=platform).unit_path
            protected_files.update(unit.parent.glob(unit.name.replace(DEFAULT_PROFILE, "*")))
        for profile in set(homes):
            try:
                for platform in platforms:
                    protected_files.add(service_spec(profile, platform=platform).unit_path)
            except UserFacingError:
                # 忽略 profiles 目录中不符合 profile 命名规则的目录。
                continue
        guarded.update(self._paths(iter(protected_files)))
        self.kanban_dirs = _PathRoots(self._paths(iter((home.kanban_dir,))))
        self.guarded_dirs = _PathRoots(self._paths(
            path for profile in homes
            for path in (profile.pairing_dir, profile.cron_dir, profile.plugins_dir)
        ))
        self.secret_entries = _PathRoots(secrets)
        self.guarded_entries = _PathRoots(guarded)
        self.skill_roots = set()
        if grant is not None:
            self.skill_roots = self._paths(iter((home.skills_dir,)))
            other_skill_roots = self._paths(
                profile.skills_dir for profile in homes if profile.root != home.root
            )
            caches = self._paths(profile.cache_dir / "skill-sources" for profile in homes)
            self.denied_skills = _PathRoots(other_skill_roots | caches)
            profile_roots = self._paths(iter((base / "profiles",)))
            self.profiles = _PathRoots(profile_roots)
            self.current_skills = _PathRoots(self.skill_roots)
            skills, _ = SkillLibrary(home.skills_dir, env={}, toolsets=()).with_allowed(grant).scan()
            self.allowed_skills = self._paths(skill.directory for skill in skills)
            self.allowed_skill_ids = _identities(self.allowed_skills)
            self.allowed_skill_relatives = {skill.directory.relative_to(home.skills_dir) for skill in skills}

    @staticmethod
    def _paths(paths: Iterator[Path]) -> set[Path]:
        return {candidate for path in paths for candidate in (path.absolute(), path.resolve())}

    def _denies_skill_path(
        self, lineage: list[tuple[Path, tuple[int, int] | None]], *, writing: bool, search_root: bool,
    ) -> bool:
        path, _ = lineage[0]
        parts = _folded_parts(path)
        if parts[:2] == ("/", ".vol"):
            return True
        ids = {identity for _, identity in lineage}
        if self.denied_skills.matches(lineage):
            return True
        roots = self.current_skills.matches(lineage)
        profiles = (len(parts) - depth for depth in self.profiles.matches(lineage))
        in_profile_skills = any(
            parts[index + 1:index + 2] == ("skills",)
            or parts[index + 1:index + 3] == ("cache", "skill-sources")
            for index in profiles
        )
        if not (roots or in_profile_skills):
            return False
        if writing:
            return True
        if search_root and 0 in roots:
            return False
        if any(path.is_relative_to(root) for root in self.skill_roots):
            return not any(path.is_relative_to(directory) for directory in self.allowed_skills)
        return not (ids & self.allowed_skill_ids and any(
            path.relative_to(lineage[depth][0]).is_relative_to(directory)
            for depth in roots for directory in self.allowed_skill_relatives
        ))

    def classify(
        self, path: Path, *, resolved: Path | None = None,
        writing: bool = False, search_root: bool = False,
    ) -> Literal["secret", "guarded", "skill"] | None:
        candidates = (Path(os.path.abspath(path)), path.resolve() if resolved is None else resolved)
        if self.skill_roots and _folded_parts(path.absolute())[:2] == ("/", ".vol"):
            return "skill"
        lineages = [
            [(ancestor, _identity(ancestor)) for ancestor in (candidate, *candidate.parents)]
            for candidate in dict.fromkeys(candidates)
        ]
        if any(0 in self.secret_entries.matches(lineage) for lineage in lineages):
            return "secret"
        if self.skill_roots and any(
            self._denies_skill_path(lineage, writing=writing, search_root=search_root)
            for lineage in lineages
        ):
            return "skill"
        for lineage in lineages:
            if 0 in self.guarded_entries.matches(lineage) or self.guarded_dirs.matches(lineage):
                return "guarded"
            for depth in self.kanban_dirs.matches(lineage):
                parts = lineage[0][0].parts[-depth:] if depth else ()
                if len(parts) < 3 or parts[0] != "boards" or parts[2] != "workspaces":
                    return "guarded"
        return None


def resolve_protected_path(
    raw: str, ctx: ToolContext, grant: frozenset[str] | None,
) -> tuple[Path, Literal["secret", "guarded", "skill"] | None]:
    original = _absolute_path(raw, ctx)
    resolved = original.resolve()
    risk = _ProtectedPaths(ctx.home, grant).classify(
        resolved if grant is None else original, resolved=resolved,
    )
    return resolved, risk


def _serialized_length(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False))


def _integer(args: dict, key: str, default: int, minimum: int | None = None) -> int:
    value = args.get(key, default)
    if type(value) is not int or (minimum is not None and value < minimum):
        raise ValueError(key)
    return value


def _file_size(path: Path) -> int:
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("只支持普通文件")
    return info.st_size


def _read(path: Path, args: dict, protected: _ProtectedPaths) -> dict:
    if path.is_dir():
        entries = (
            entry.name + ("/" if entry.is_dir() else "") for entry in sorted(path.iterdir())
            if not protected.skill_roots or protected.classify(entry) != "skill"
        )
        result = []
        budget = MAX_RESULT_CHARS - 100
        for entry in islice(entries, 500):
            budget -= _serialized_length(entry) + 2
            if budget < 0:
                break
            result.append(entry)
        return {"entries": result}

    offset = _integer(args, "offset", 1)
    limit = min(_integer(args, "limit", _MAX_LINES, 1), _MAX_LINES)
    size = _file_size(path)
    with path.open("rb") as probe:
        if b"\0" in probe.read(8192):
            return {"error": f"无法读取二进制文件（{size} 字节）"}
    with path.open(encoding="utf-8", errors="replace") as stream:
        start = max(1, offset)
        if offset < 0:
            start = max(1, sum(1 for _ in stream) + offset + 1)
            stream.seek(0)
        content = []
        total = 0
        clipped = False
        next_offset = None
        budget = MAX_RESULT_CHARS - 160
        for total, line in enumerate(stream, 1):
            if total < start or total >= start + limit or next_offset is not None:
                continue
            line = line.removesuffix("\n")
            if len(line) > _MAX_LINE_CHARS:
                line = line[:_MAX_LINE_CHARS - 1] + "…"
                clipped = True
            numbered = f"{total}|{line}\n"
            budget -= _serialized_length(numbered) - 2
            if budget < 0:
                next_offset = total
                continue
            content.append(numbered)

    result = {
        "content": "".join(content),
        "total_lines": total,
        "truncated": clipped or next_offset is not None or total >= start + limit,
    }
    if next_offset is not None:
        result["next_offset"] = next_offset
    return result


def _atomic_write(path: Path, data: bytes) -> dict:
    try:
        mode = stat.S_IMODE(path.stat().st_mode) & 0o777
        created = False
    except FileNotFoundError:
        mode = 0o600
        created = True
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temp = Path(stream.name)
            stream.write(data)
            os.fchmod(stream.fileno(), mode)
        temp.replace(path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    return {"bytes_written": len(data), "created": created}


def _patch(path: Path, args: dict) -> dict:
    old = args["old_string"]
    new = args["new_string"]
    if old == new:
        return {"error": "新旧字符串相同"}
    if not old:
        return {"error": "待替换字符串不能为空"}
    _file_size(path)
    original = path.read_bytes().decode("utf-8")
    count = original.count(old)
    if not count:
        return {"error": "未找到待替换字符串"}
    if count > 1 and not args.get("replace_all", False):
        return {"error": f"待替换字符串出现 {count} 次，请启用 replace_all 或提供更多上下文"}
    changed = original.replace(old, new)
    diff = unified_diff(original.splitlines(keepends=True), changed.splitlines(keepends=True),
                        fromfile=str(path), tofile=str(path))
    lines = []
    budget = MAX_RESULT_CHARS - 160
    for index, line in enumerate(diff):
        line = line if line.endswith("\n") else line + "\n"
        budget -= _serialized_length(line) - 2
        if index == 200:
            lines[-1] = "…（差异已截断）\n"
            break
        if budget < 0:
            lines.append("…（差异已截断）\n")
            break
        lines.append(line)
    _atomic_write(path, changed.encode("utf-8"))
    return {"success": True, "replacements": count, "diff": "".join(lines)}


def _search_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _walk(path: Path, deadline: float) -> Iterator[Path]:
    if not path.is_dir():
        yield path
        return
    # 用带斜杠的目录名排序，保持完整相对路径的字典序。
    stack = [iter([path])]
    while stack and time.monotonic() < deadline:
        entry = next(stack[-1], None)
        if entry is None:
            stack.pop()
            continue
        if _search_is_dir(entry):
            if entry.name in _SKIP_DIRS or entry.is_symlink():
                continue
            try:
                children = sorted(entry.iterdir(), key=lambda p: p.name + ("/" if _search_is_dir(p) else ""))
            except OSError:
                if entry == path:
                    raise
                continue
            stack.append(iter(children))
        else:
            yield entry


def _glob(path: str, pattern: str) -> bool:
    return fnmatchcase(path, pattern) or fnmatchcase(Path(path).name, pattern)


def _find(path: Path, relative: str, regex: re.Pattern | None, context: int,
          deadline: float) -> Iterator[dict | str]:
    try:
        if _file_size(path) > _MAX_SEARCH_SIZE:
            return
        with path.open("rb") as stream:
            prefix = stream.read(8192)
            if b"\0" in prefix:
                return
            if regex is None:
                yield relative
                return
            data = prefix + stream.read(_MAX_SEARCH_SIZE + 1 - len(prefix))
    except (OSError, ValueError):
        return
    if len(data) > _MAX_SEARCH_SIZE:
        return
    lines = data.decode("utf-8", errors="replace").splitlines()
    for index, line in enumerate(lines):
        if time.monotonic() >= deadline:
            return
        if regex.search(line):
            text = "\n".join(lines[max(0, index - context):index + context + 1])
            if len(text) > _MAX_LINE_CHARS:
                text = text[:_MAX_LINE_CHARS - 1] + "…"
            yield {"path": relative, "line": index + 1, "text": text}


def _search(path: Path, args: dict, protected: _ProtectedPaths) -> dict:
    target = args.get("target", "content")
    if target not in ("content", "files"):
        return {"error": "搜索目标必须是 content 或 files"}
    pattern = args["pattern"]
    regex = re.compile(pattern) if target == "content" else None
    limit = _integer(args, "limit", 50, 1)
    offset = _integer(args, "offset", 0, 0)
    context = _integer(args, "context", 0, 0)
    file_glob = args.get("file_glob")
    deadline = time.monotonic() + _SEARCH_SECONDS
    root = path if path.is_dir() else path.parent
    path.stat()
    results = []
    total = 0
    budget = MAX_RESULT_CHARS - 160
    for candidate in _walk(path, deadline):
        if time.monotonic() >= deadline:
            break
        try:
            risk = protected.classify(candidate)
        except (OSError, RuntimeError):
            # 旧版 pathlib 在解析坏链接时会抛异常。
            continue
        if risk in ("secret", "skill"):
            continue
        relative = candidate.relative_to(root).as_posix()
        if file_glob is not None and not _glob(relative, file_glob):
            continue
        if regex is None and not _glob(relative, pattern):
            continue
        for match in _find(candidate, relative, regex, context, deadline):
            total += 1
            if total <= offset or len(results) >= limit or budget < 0:
                continue
            budget -= _serialized_length(match) + 2
            if budget >= 0:
                results.append(match)
    return {
        "files" if regex is None else "matches": results,
        "total_count": total,
        "truncated": time.monotonic() >= deadline or total > offset + len(results),
    }


def _mutate(original: Path, path: Path, args: dict, ctx: ToolContext, operation: str,
            risk: str | None) -> dict:
    with _WRITE_LOCK:
        resolved = original.resolve()
        grant = skill_grant(ctx.turn, ctx.config)
        current = _ProtectedPaths(ctx.home, grant).classify(original, resolved=resolved, writing=True)
        if current == "secret":
            return {"error": _SECRET_ERROR}
        if current == "skill":
            return {"error": SKILL_PATH_ERROR}
        if resolved != path or current != risk or ctx.cancel.is_set():
            return {"error": "目标路径或权限已变化，或操作已取消"}
        if operation == "patch":
            return _patch(path, args)
        return _atomic_write(path, args["content"].encode("utf-8"))


async def _invoke(operation: str, args: dict, ctx: ToolContext) -> dict:
    try:
        original = _absolute_path(args.get("path", "."), ctx)
        path = original.resolve()
        grant = skill_grant(ctx.turn, ctx.config)
        protected = _ProtectedPaths(ctx.home, grant)
        risk = protected.classify(
            original, resolved=path, writing=operation in ("write_file", "patch"),
            search_root=operation == "search_files",
        )
        if risk == "secret":
            return {"error": _SECRET_ERROR}
        if risk == "skill":
            return {"error": SKILL_PATH_ERROR}
        if operation == "read_file":
            return await asyncio.to_thread(_read, path, args, protected)
        if operation == "search_files":
            return await asyncio.to_thread(_search, path, args, protected)
        if risk == "guarded":
            approvals: ApprovalManager | None = ctx.services.get("approvals")
            if approvals is None or not await approvals.check(
                ctx, action=f"写入 {path}", risk=SELF_MODIFY,
            ):
                return {"error": f"主人拒绝：{SELF_MODIFY.reason}", "status": "denied"}
        return await asyncio.to_thread(_mutate, original, path, args, ctx, operation, risk)
    except re.error:
        return {"error": "正则表达式无效"}
    except FileNotFoundError:
        return {"error": "路径不存在"}
    except (OSError, RuntimeError):
        return {"error": "无法访问路径或完成文件操作"}
    except (ValueError, TypeError, AttributeError):
        return {"error": "文件内容或工具参数无效"}


def _tool(name: str, description: str, properties: dict, required: list[str],
          *, read_only: bool = False) -> Tool:
    async def handler(args: dict, ctx: ToolContext) -> dict:
        for key, value in args.items():
            schema = properties[key]
            expected = {"string": str, "integer": int, "boolean": bool}[schema["type"]]
            if type(value) is not expected:
                return {"error": f"参数 {key} 的类型无效"}
        return await _invoke(name, args, ctx)

    return Tool(name, "file", description, {
        "type": "object", "properties": properties, "required": required,
    }, handler, read_only=read_only)


_STRING = {"type": "string"}
TOOLS: list[Tool] = [
    _tool("read_file", "Read numbered lines from a text file or list directory entries.", {
        "path": _STRING,
        "offset": {"type": "integer", "default": 1},
        "limit": {"type": "integer", "default": 2000, "minimum": 1, "maximum": 2000},
    }, ["path"], read_only=True),
    _tool("write_file", "Create or replace a UTF-8 text file.", {
        "path": _STRING, "content": _STRING,
    }, ["path", "content"]),
    _tool("patch", "Replace exact text in a file and return a unified diff.", {
        "path": _STRING, "old_string": _STRING, "new_string": _STRING,
        "replace_all": {"type": "boolean", "default": False},
    }, ["path", "old_string", "new_string"]),
    _tool("search_files", "Search file contents by regex or file names by glob.", {
        "pattern": _STRING,
        "target": {"type": "string", "enum": ["content", "files"], "default": "content"},
        "path": {"type": "string", "default": "."},
        "file_glob": _STRING,
        "limit": {"type": "integer", "default": 50, "minimum": 1},
        "offset": {"type": "integer", "default": 0, "minimum": 0},
        "context": {"type": "integer", "default": 0, "minimum": 0},
    }, ["pattern"], read_only=True),
]
