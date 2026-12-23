"""保存技能来源与版本，并对照已安装文件的内容。"""

import fcntl
import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from pion_agent.errors import UserFacingError
from pion_agent.paths import _mkdir_private


@dataclass(frozen=True)
class Record:
    name: str
    url: str = field(repr=False)
    path: str
    ref: str | None
    commit: str
    installed_at: str
    files: dict[str, str]
    approval_id: str | None = None


def _disk_record(record: Record) -> dict:
    data = asdict(record)
    del data["approval_id"]
    return data


def _version_key(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


class Records:
    def __init__(self, skills_dir: Path):
        self._directory = skills_dir
        self._path = skills_dir / ".installed.json"
        self._approvals = skills_dir / ".installed-approvals.json"

    @contextmanager
    def _locked(self, *, write: bool) -> Iterator[None]:
        try:
            _mkdir_private(self._directory)
            descriptor = os.open(
                self._directory / ".installed.lock",
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600,
            )
            with os.fdopen(descriptor, "r+") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
                yield
        except OSError:
            raise UserFacingError("无法读写技能安装记录，请检查目录权限和磁盘空间") from None

    @staticmethod
    def _read_json(path: Path) -> dict:
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return {}
        with os.fdopen(descriptor, encoding="utf-8") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError
            data = json.load(stream)
        if not isinstance(data, dict):
            raise TypeError
        return data

    def _read(self) -> dict[str, Record]:
        try:
            data = self._read_json(self._path)
            approvals = self._read_json(self._approvals) if data else {}
            records = {}
            for name, value in data.items():
                record = Record(**value)
                if record.approval_id is None and approvals:
                    record = replace(record, approval_id=approvals.get(_version_key(_disk_record(record))))
                if (
                    record.name != name
                    or not all(isinstance(item, str) for item in (
                        record.url, record.path, record.commit, record.installed_at,
                    ))
                    or record.ref is not None and not isinstance(record.ref, str)
                    or record.approval_id is not None and not isinstance(record.approval_id, str)
                    or not isinstance(record.files, dict)
                    or not all(isinstance(digest, str) for digest in record.files.values())
                ):
                    raise ValueError
                records[name] = record
            return records
        except (ValueError, TypeError, RecursionError):
            raise UserFacingError("技能安装记录 .installed.json 已损坏") from None

    def _write(self, records: dict[str, Record]) -> None:
        data = {name: _disk_record(record) for name, record in records.items()}
        links = {
            _version_key(data[name]): record.approval_id
            for name, record in records.items() if record.approval_id is not None
        }
        if links:
            previous = self._read_json(self._approvals)
            if any(previous.get(key) != value for key, value in links.items()):
                # Publish links first so a failed record write preserves the old version's link.
                self._write_json(self._approvals, previous | links)
        self._write_json(self._path, data)

    def _write_json(self, path: Path, data: dict) -> None:
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._directory, delete=False,
            ) as stream:
                temporary = Path(stream.name)
                json.dump(data, stream, ensure_ascii=False, sort_keys=True, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def all(self) -> dict[str, Record]:
        if not self._directory.exists():
            return {}
        with self._locked(write=False):
            return self._read()

    def get(self, name: str) -> Record | None:
        return self.all().get(name)

    def put(self, record: Record) -> None:
        with self._locked(write=True):
            records = self._read()
            records[record.name] = record
            self._write(records)

    def remove(self, name: str) -> None:
        if not self._directory.exists():
            return
        with self._locked(write=True):
            records = self._read()
            if name in records:
                del records[name]
                self._write(records)


def _tree_entries(directory: Path) -> Iterator[tuple[str, Path, int]]:
    if directory.is_symlink() or not directory.exists():
        return
    for root, dirs, files in os.walk(directory, onerror=_raise_walk_error):
        for name in dirs + files:
            path = Path(root) / name
            yield path.relative_to(directory).as_posix(), path, path.lstat().st_mode


def _raise_walk_error(error: OSError) -> None:
    raise error


def hash_tree(directory: Path) -> dict[str, str]:
    hashes = {}
    try:
        for relative, path, mode in _tree_entries(directory):
            if stat.S_ISREG(mode):
                with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
                    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        raise OSError
                    hashes[relative] = hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        raise UserFacingError("无法读取技能文件以计算哈希") from None
    return dict(sorted(hashes.items()))


def local_changes(directory: Path, record: Record) -> list[str]:
    actual = hash_tree(directory)
    try:
        changes = {
            relative for relative, _, mode in _tree_entries(directory)
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode))
        }
    except OSError:
        raise UserFacingError("无法检查技能目录中的本地改动") from None
    changes.update(
        path for path in actual.keys() | record.files.keys()
        if actual.get(path) != record.files.get(path)
    )
    return sorted(changes)
