"""管理主目录中的技能及其支持文件。"""

from __future__ import annotations

import fcntl
import io
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import yaml

_SKILL_FILE = "SKILL.md"
_NAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_MAX_FILE_CHARS = 100_000
_MAX_SUPPORT_CHARS = 1_000_000
_SUPPORT_DIRS = {"references", "templates", "scripts", "assets"}
_PLATFORMS = {"macos": "darwin", "linux": "linux", "windows": "win32"}


class SkillError(Exception):
    pass


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    directory: Path
    category: str | None
    missing: tuple[str, ...]
    frontmatter: dict


@dataclass(frozen=True)
class BrokenSkill:
    directory: Path
    reason: str


def _mapping(value: object) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _names(value: object, *, allow_mapping: bool = False) -> Iterator[str]:
    if isinstance(value, list):
        for item in value:
            if allow_mapping and isinstance(item, Mapping):
                item = item.get("name")
            if isinstance(item, str) and item.strip() and "\x00" not in item:
                yield item


def _relative_path(file_path: str) -> Path:
    if not isinstance(file_path, str) or not file_path:
        raise SkillError("Expected a nonempty skill file path")
    relative = Path(file_path)
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        raise SkillError("Expected a relative skill file path without parent segments")
    return relative


def _checked_path(directory: Path, file_path: str, *, allow_missing: bool = False) -> Path:
    relative = _relative_path(file_path)
    try:
        resolved = (directory / relative).resolve(strict=not allow_missing)
        if not resolved.is_relative_to(directory):
            raise SkillError("Skill file path escapes the skill directory")
        if (not allow_missing or resolved.exists()) and not resolved.is_file():
            raise SkillError("Skill file path must point to a regular file")
    except (OSError, ValueError, RuntimeError) as error:
        raise SkillError("Could not resolve skill file path") from error
    return resolved


def _read_frontmatter(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8") as stream:
            return _parse_frontmatter(iter(stream))
    except UnicodeError as error:
        raise SkillError("SKILL.md must be UTF-8 text") from error
    except OSError as error:
        raise SkillError("Could not read SKILL.md") from error


def _parse_frontmatter(lines: Iterator[str]) -> dict:
    if next(lines, "").rstrip("\r\n") != "---":
        raise SkillError("Missing YAML frontmatter")
    header = []
    for line in lines:
        if line.rstrip("\r\n") == "---":
            break
        header.append(line)
    else:
        raise SkillError("Unclosed YAML frontmatter")

    try:
        data = yaml.safe_load("".join(header))
    except (yaml.YAMLError, ValueError, OverflowError, RecursionError) as error:
        raise SkillError("Invalid YAML frontmatter") from error

    if not isinstance(data, dict):
        raise SkillError("YAML frontmatter must be a mapping")
    name = data.get("name")
    if not isinstance(name, str) or _NAME_PATTERN.fullmatch(name) is None:
        raise SkillError("Invalid skill name")
    description = data.get("description")
    if not isinstance(description, str) or not description.strip() or len(description) > 1024:
        raise SkillError("Skill description must contain 1 to 1024 characters")
    return data


def _validate_text(content: str, limit: int) -> None:
    if not isinstance(content, str) or "\x00" in content:
        raise SkillError("content must be UTF-8 text")
    if len(content) > limit:
        raise SkillError(f"File content exceeds {limit} characters")
    try:
        content.encode("utf-8")
    except UnicodeError as error:
        raise SkillError("content must be UTF-8 text") from error


def _validate_marker(name: str, content: str) -> dict:
    _validate_text(content, _MAX_FILE_CHARS)
    data = _parse_frontmatter(iter(io.StringIO(content, newline=None)))
    if data["name"] != name:
        raise SkillError("SKILL.md name must match the skill name")
    return data


def _atomic_write(path: Path, content: str) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", dir=path.parent, delete=False,
        ) as stream:
            temporary = Path(stream.name)
            if path.exists():
                os.fchmod(stream.fileno(), path.stat().st_mode & 0o777)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class SkillLibrary:
    def __init__(
        self,
        root: Path,
        *,
        env: Mapping[str, str],
        toolsets: Collection[str],
        platform: str = sys.platform,
    ):
        self.root = root
        self._env = env
        self._toolsets = toolsets
        self._platform = platform
        self._allowed: frozenset[str] | None = None

    def with_allowed(self, names: frozenset[str] | None) -> SkillLibrary:
        library = copy(self)
        library._allowed = names
        return library

    def with_toolsets(self, toolsets: Collection[str]) -> SkillLibrary:
        library = copy(self)
        library._toolsets = toolsets
        return library

    def _missing(self, data: dict) -> tuple[str, ...]:
        missing = []
        raw_platforms = data.get("platforms")
        platforms = [raw_platforms] if isinstance(raw_platforms, str) else list(
            _names(raw_platforms)
        )
        if platforms and all(_PLATFORMS.get(p, p) != self._platform for p in platforms):
            missing.append("platform: " + ", ".join(platforms))

        prerequisites = _mapping(data.get("prerequisites"))
        for variables in (data.get("required_environment_variables"), prerequisites.get("env_vars")):
            missing.extend(
                f"env: {name}" for name in _names(variables, allow_mapping=True)
                if not self._env.get(name)
            )
        missing.extend(
            f"command: {name}" for name in _names(prerequisites.get("commands"))
            if shutil.which(name) is None
        )
        missing.extend(f"toolset: {name}" for name in _names(data.get("requires_toolsets"))
                       if name not in self._toolsets)
        return tuple(dict.fromkeys(missing))

    def scan(self) -> tuple[list[Skill], list[BrokenSkill]]:
        skills: dict[str, Skill] = {}
        broken = []

        def visit(parent: Path, depth: int, category: str | None) -> None:
            try:
                children = sorted(parent.iterdir())
            except FileNotFoundError:
                return
            except OSError:
                broken.append(BrokenSkill(parent, "Could not list skill directory"))
                return

            for directory in children:
                if directory.name.startswith(".") or directory.is_symlink() or not directory.is_dir():
                    continue
                marker = directory / _SKILL_FILE
                if marker.exists() or marker.is_symlink():
                    try:
                        data = _read_frontmatter(_checked_path(self._directory(directory), _SKILL_FILE))
                        name = data["name"]
                        if name in skills:
                            raise SkillError(f"Duplicate skill name: {name}")
                        skills[name] = Skill(
                            name, data["description"], directory, category, self._missing(data), data,
                        )
                    except SkillError as error:
                        broken.append(BrokenSkill(directory, str(error)))
                elif depth < 3:
                    visit(directory, depth + 1, category if depth > 1 else directory.name)

        visit(self.root, 1, None)
        if self._allowed is not None:
            return [skills[name] for name in sorted(self._allowed & skills.keys())], []
        return sorted(skills.values(), key=lambda skill: skill.name), broken

    def get(self, name: str) -> Skill | None:
        skills, _ = self.scan()
        return next((skill for skill in skills if skill.name == name), None)

    def _require(self, name: str) -> Skill:
        skill = self.get(name)
        if skill is None:
            raise SkillError("Unknown skill")
        return skill

    def _directory(self, path: Path) -> Path:
        try:
            root = self.root.resolve(strict=True)
            expected = root / path.relative_to(self.root)
            directory = path.resolve(strict=True)
        except (OSError, ValueError, RuntimeError) as error:
            raise SkillError("Could not resolve skill directory") from error
        if directory != expected:
            raise SkillError("Skill directory path changed")
        return directory

    def read(self, name: str, file_path: str | None = None) -> str:
        directory = self._directory(self._require(name).directory)
        content, count = self._read(directory, file_path)
        if count > len(content):
            return content + f"\n[skill file truncated: {count} chars total]"
        return content

    def _read(self, directory: Path, file_path: str | None) -> tuple[str, int]:
        path = _checked_path(directory, _SKILL_FILE if file_path is None else file_path)
        try:
            with path.open(encoding="utf-8", newline="") as stream:
                prefix = stream.read(_MAX_FILE_CHARS)
                count = len(prefix)
                if "\x00" in prefix:
                    raise SkillError("Skill file must be UTF-8 text")
                while chunk := stream.read(_MAX_FILE_CHARS):
                    if "\x00" in chunk:
                        raise SkillError("Skill file must be UTF-8 text")
                    count += len(chunk)
        except UnicodeError as error:
            raise SkillError("Skill file must be UTF-8 text") from error
        except OSError as error:
            raise SkillError("Could not read skill file") from error
        return prefix, count

    def files(self, name: str) -> list[str]:
        return self._files(self._directory(self._require(name).directory))

    def _files(self, directory: Path) -> list[str]:
        files = []
        for parent, _, names in os.walk(directory):
            for name in names:
                relative = (Path(parent) / name).relative_to(directory).as_posix()
                if relative == _SKILL_FILE:
                    continue
                try:
                    _checked_path(directory, relative)
                except SkillError:
                    continue
                files.append(relative)
        return sorted(files)

    @contextmanager
    def _mutation(self, *, create_root: bool = False) -> Iterator[None]:
        try:
            if create_root:
                self.root.mkdir(parents=True, exist_ok=True)
            # 锁定目录，文件和技能目录被替换时锁仍有效。
            descriptor = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                yield
            finally:
                os.close(descriptor)
        except (OSError, UnicodeError, ValueError) as error:
            raise SkillError("Could not modify skill files") from error

    def _ensure_mutation_directory(self, path: Path) -> None:
        path.mkdir(exist_ok=True)
        self._directory(path)

    def create(self, name: str, content: str, *, category: str | None = None) -> Skill:
        if not isinstance(name, str) or _NAME_PATTERN.fullmatch(name) is None:
            raise SkillError("Invalid skill name")
        if category is not None and (
            not isinstance(category, str) or _NAME_PATTERN.fullmatch(category) is None
        ):
            raise SkillError("Invalid skill category")
        data = _validate_marker(name, content)

        with self._mutation(create_root=True):
            if self.with_allowed(None).get(name) is not None:
                raise SkillError("A skill with this name already exists")
            missing = self._missing(data)
            parent = self.root
            if category is not None:
                parent = self.root / category
                self._ensure_mutation_directory(parent)
                marker = parent / _SKILL_FILE
                if marker.exists() or marker.is_symlink():
                    raise SkillError("The category is already a skill directory")
            directory = parent / name
            if directory.exists() or directory.is_symlink():
                raise SkillError("The skill directory already exists")
            with tempfile.TemporaryDirectory(prefix=".create-", dir=parent) as staging:
                staged = Path(staging) / name
                staged.mkdir()
                _atomic_write(staged / _SKILL_FILE, content)
                staged.rename(directory)
        return Skill(name, data["description"], directory, category, missing, data)

    def edit(self, name: str, content: str) -> Skill:
        data = _validate_marker(name, content)
        with self._mutation():
            skill = self._require(name)
            directory = self._directory(skill.directory)
            missing = self._missing(data)
            _atomic_write(_checked_path(directory, _SKILL_FILE), content)
        return Skill(name, data["description"], skill.directory, skill.category,
                     missing, data)

    def patch(
        self, name: str, old_string: str, new_string: str, *, file_path: str | None = None
    ) -> None:
        if not isinstance(old_string, str) or not old_string:
            raise SkillError("old_string must be a nonempty string")
        if not isinstance(new_string, str):
            raise SkillError("new_string must be a string")
        with self._mutation():
            directory = self._directory(self._require(name).directory)
            marker = _checked_path(directory, _SKILL_FILE)
            path = marker if file_path is None else _checked_path(directory, file_path)
            with path.open(encoding="utf-8", newline="") as stream:
                content = stream.read()
            if "\x00" in content:
                raise SkillError("Skill file must be UTF-8 text")
            first = content.find(old_string)
            if first == -1 or content.find(old_string, first + 1) != -1:
                raise SkillError("old_string must occur exactly once")
            updated = content.replace(old_string, new_string, 1)
            if path.samefile(marker):
                _validate_marker(name, updated)
            else:
                _validate_text(updated, _MAX_SUPPORT_CHARS)
            _atomic_write(path, updated)

    def write_file(self, name: str, file_path: str, content: str) -> None:
        relative = _relative_path(file_path)
        if len(relative.parts) < 2 or relative.parts[0] not in _SUPPORT_DIRS:
            raise SkillError("Expected a file under references, templates, scripts, or assets")
        _validate_text(content, _MAX_SUPPORT_CHARS)
        with self._mutation():
            directory = self._directory(self._require(name).directory)
            path = _checked_path(directory, file_path, allow_missing=True)
            resolved_parts = path.relative_to(directory).parts
            if (
                len(resolved_parts) < 2 or resolved_parts[0] not in _SUPPORT_DIRS
                or (path.exists() and path.samefile(_checked_path(directory, _SKILL_FILE)))
            ):
                raise SkillError("Resolved file must stay in an allowed supporting directory")
            path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(path, content)

    def remove_file(self, name: str, file_path: str) -> None:
        relative = _relative_path(file_path)
        with self._mutation():
            directory = self._directory(self._require(name).directory)
            path = _checked_path(directory, file_path)
            if relative == Path(_SKILL_FILE) or path.samefile(_checked_path(directory, _SKILL_FILE)):
                raise SkillError("Cannot remove SKILL.md")
            (directory / relative).unlink()

    def delete(self, name: str) -> Path:
        with self._mutation():
            directory = self._directory(self._require(name).directory)
            trash = self.root / ".trash"
            self._ensure_mutation_directory(trash)
            timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
            destination = trash / f"{name}-{timestamp}"
            if destination.exists() or destination.is_symlink():
                raise SkillError("The trash destination already exists")
            directory.rename(destination)
        return destination
