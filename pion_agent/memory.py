import fcntl
import os
import tempfile
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pion_agent.paths import Home

ENTRY_DELIMITER = "\n§\n"
_Target = Literal["memory", "user"]


class MemoryError_(Exception):
    def __init__(self, message: str):
        super().__init__(message)


@dataclass(frozen=True)
class MemorySnapshot:
    memory: tuple[str, ...]
    user: tuple[str, ...]
    memory_usage: tuple[int, int]
    user_usage: tuple[int, int]


def _validate_content(content: str) -> str:
    if not isinstance(content, str):
        raise MemoryError_("content must be a string.")
    if "§" in content:
        raise MemoryError_("Entries cannot contain the § delimiter.")
    for char in content:
        category = unicodedata.category(char)
        if category == "Cc" and char not in "\n\t":
            raise MemoryError_(f"Entries cannot contain control characters (U+{ord(char):04X}).")
        if category == "Cf":
            raise MemoryError_(f"Entries cannot contain invisible characters (U+{ord(char):04X}).")
    content = content.strip()
    if not content:
        raise MemoryError_("content must be a non-empty string.")
    return content


def _match(entries: list[str], old_text: str) -> int:
    if not isinstance(old_text, str) or not old_text.strip():
        raise MemoryError_("old_text must be a non-empty string.")
    matches = [index for index, entry in enumerate(entries) if old_text in entry]
    if not matches:
        raise MemoryError_("No entries match old_text.")
    if len(matches) > 1:
        previews = ", ".join(repr(entries[index][:60]) for index in matches)
        raise MemoryError_(f"old_text matches multiple entries: {previews}. Use a unique substring.")
    return matches[0]


def _write(path: Path, text: str) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False,
        ) as file:
            temporary = Path(file.name)
            os.fchmod(file.fileno(), 0o600)
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class MemoryStore:
    def __init__(self, home: Home, *, memory_char_limit: int, user_char_limit: int):
        self._files = {"memory": home.memory_file, "user": home.user_file}
        self._limits = {"memory": memory_char_limit, "user": user_char_limit}

    def _path(self, target: _Target) -> Path:
        if target not in ("memory", "user"):
            raise MemoryError_("target must be memory or user.")
        return self._files[target]

    def entries(self, target: Literal["memory", "user"]) -> list[str]:
        path = self._path(target)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except (OSError, UnicodeError) as error:
            raise MemoryError_(f"Could not read {path.name} as UTF-8.") from error
        return [entry for part in text.split(ENTRY_DELIMITER) if (entry := part.strip())]

    def usage(self, target: _Target) -> tuple[int, int]:
        return len(ENTRY_DELIMITER.join(self.entries(target))), self._limits[target]

    @contextmanager
    def _locked_directory(self, target: _Target) -> Iterator[Path]:
        path = self._path(target)
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            # 锁定目录，原子替换数据文件时锁仍有效。
            descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                yield path
            finally:
                os.close(descriptor)
        except (OSError, UnicodeError) as error:
            raise MemoryError_(f"Could not save {path.name}.") from error

    def _save(
        self, path: Path, target: _Target, entries: list[str], current: int, *,
        allow_shrink: bool = False,
    ) -> None:
        text = ENTRY_DELIMITER.join(entries)
        required = len(text)
        limit = self._limits[target]
        if required > limit and not (allow_shrink and required < current):
            raise MemoryError_(
                f"Memory limit exceeded. Current usage: {current}, limit: {limit}, "
                f"required total: {required} characters. Merge or remove old entries first."
            )
        _write(path, text)

    def add(self, target: _Target, content: str) -> None:
        content = _validate_content(content)
        with self._locked_directory(target) as path:
            entries = self.entries(target)
            if content in entries:
                return
            current = len(ENTRY_DELIMITER.join(entries))
            self._save(path, target, [*entries, content], current)

    def replace(self, target: _Target, old_text: str, content: str) -> None:
        content = _validate_content(content)
        with self._locked_directory(target) as path:
            entries = self.entries(target)
            current = len(ENTRY_DELIMITER.join(entries))
            entries[_match(entries, old_text)] = content
            self._save(path, target, entries, current, allow_shrink=True)

    def remove(self, target: _Target, old_text: str) -> None:
        with self._locked_directory(target) as path:
            entries = self.entries(target)
            del entries[_match(entries, old_text)]
            _write(path, ENTRY_DELIMITER.join(entries))

    def snapshot(self) -> MemorySnapshot:
        memory = tuple(self.entries("memory"))
        user = tuple(self.entries("user"))
        return MemorySnapshot(
            memory,
            user,
            (len(ENTRY_DELIMITER.join(memory)), self._limits["memory"]),
            (len(ENTRY_DELIMITER.join(user)), self._limits["user"]),
        )
