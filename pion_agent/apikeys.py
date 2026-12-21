import fcntl
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import tempfile
import time
import unicodedata
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from pion_agent.errors import UserFacingError
from pion_agent.gitio import redact_url

API_KEY_PATTERN = re.compile(r"bak_[A-Za-z0-9_-]{43}")

# 命令行和工具输出里内联的凭据。只认名字明确的写法，避免误伤普通文字。
# 值可以是单引号、双引号、JSON 转义的双引号或不带引号的一串；以 $ 开头的变量引用保留原样。
_VALUE = r"""(?:'(?!\$)[^'\n]*'|\\"(?!\$)[^"\\\n]*\\"|"(?!\$)[^"\n]*"|(?![$'"\\])[^\s'"\\;&|)]+)"""
_SECRET_NAME = r"[A-Za-z0-9_]*(?:PASSWORD|PASSWD|SECRET(?:_?KEY)?|TOKEN|API_?KEY|ACCESS_KEY|PRIVATE_KEY)"
_INLINE_CREDENTIALS = (
    re.compile(rf"(\b{_SECRET_NAME}=){_VALUE}"),
    re.compile(rf"(--[a-z-]*(?:password|passwd|secret|token|api-key)(?:=|\s+)){_VALUE}"),
    re.compile(rf"(\b(?:mysql|mysqldump|mysqladmin|mariadb)\b[^\n;&|]*?\s-p)(?![$\s]){_VALUE}"),
    re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s/:@'\"]*:)[^\s/@'\"]+(?=@)", re.IGNORECASE),
)


def redactable_values(values: Iterable[str]) -> frozenset[str]:
    return frozenset(value for value in values if len(value) >= 6)


def redact_credentials(text: str) -> str:
    text = API_KEY_PATTERN.sub("***", redact_url(text))
    for pattern in _INLINE_CREDENTIALS:
        text = pattern.sub(r"\g<1>***", text)
    return text


def redact_secrets(text: str, values: Iterable[str]) -> str:
    secrets = sorted(redactable_values(values), key=len, reverse=True)
    text = redact_credentials(text)
    return re.sub("|".join(map(re.escape, secrets)), "***", text) if secrets else text


@dataclass(frozen=True)
class ApiKey:
    id: str
    name: str
    owner: bool
    created_at: float


def _validate_name(name: str) -> None:
    if not name.strip():
        raise UserFacingError("访问密钥名称不能为空")
    if len(name) > 64:
        raise UserFacingError("访问密钥名称不能超过 64 个字符")
    if any(unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for char in name):
        raise UserFacingError("访问密钥名称不能包含控制字符")


@dataclass(frozen=True)
class _Record:
    key: ApiKey
    sha256: str

    @classmethod
    def parse(cls, raw: dict) -> "_Record":
        if not isinstance(raw, dict) or set(raw) != {"id", "name", "owner", "created_at", "sha256"}:
            raise ValueError
        key_id, name, owner, created_at, digest = (
            raw["id"], raw["name"], raw["owner"], raw["created_at"], raw["sha256"],
        )
        if (
            not isinstance(key_id, str) or not re.fullmatch(r"[0-9a-f]{8}", key_id)
            or not isinstance(name, str) or not isinstance(owner, bool)
            or type(created_at) not in (int, float) or not math.isfinite(created_at)
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            raise ValueError
        _validate_name(name)
        return cls(ApiKey(key_id, name, owner, float(created_at)), digest)


def _stamp(stat: os.stat_result) -> tuple[int, ...]:
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


class ApiKeyStore:
    def __init__(self, path):
        self._path = Path(path)
        self._stamp: tuple[int, ...] | None = None
        self._records: list[_Record] = []

    def _load(self) -> list[_Record]:
        try:
            if _stamp(self._path.stat()) == self._stamp:
                return self._records
            with self._path.open(encoding="utf-8") as file:
                stamp = _stamp(os.fstat(file.fileno()))
                raw = json.load(file)
            if not isinstance(raw, list):
                raise TypeError
            records = [_Record.parse(record) for record in raw]
            if (
                len({record.key.id for record in records}) != len(records)
                or len({record.key.name for record in records}) != len(records)
            ):
                raise ValueError
        except FileNotFoundError:
            self._stamp, self._records = None, []
        except (OSError, TypeError, ValueError, OverflowError, RecursionError, UserFacingError):
            raise UserFacingError("无法读取访问密钥文件") from None
        else:
            self._stamp, self._records = stamp, records
        return self._records

    @contextmanager
    def _locked(self) -> Iterator[None]:
        directory = self._path.parent
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                # 锁住目录，原子替换密钥文件时锁仍然有效。
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(fd)
        except OSError:
            raise UserFacingError("无法保存访问密钥文件") from None

    def _save(self, records: list[_Record]) -> None:
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._path.parent, delete=False,
            ) as file:
                temporary = Path(file.name)
                os.fchmod(file.fileno(), 0o600)
                json.dump(
                    [dict(asdict(record.key), sha256=record.sha256) for record in records],
                    file, ensure_ascii=False,
                )
                file.flush()
                os.fsync(file.fileno())
            temporary.replace(self._path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def create(self, name: str, *, owner: bool = False) -> tuple[ApiKey, str]:
        _validate_name(name)
        with self._locked():
            records = self._load()
            if any(record.key.name == name for record in records):
                raise UserFacingError("该访问密钥名称已存在")
            ids = {record.key.id for record in records}
            key_id = secrets.token_hex(4)
            while key_id in ids:
                key_id = secrets.token_hex(4)
            key = ApiKey(key_id, name, owner, time.time())
            secret = "bak_" + secrets.token_urlsafe(32)
            record = _Record(key, hashlib.sha256(secret.encode()).hexdigest())
            self._save([*records, record])
        return key, secret

    def list(self) -> list[ApiKey]:
        return [record.key for record in self._load()]

    def revoke(self, key_id: str) -> bool:
        with self._locked():
            records = self._load()
            remaining = [record for record in records if record.key.id != key_id]
            if len(remaining) == len(records):
                return False
            self._save(remaining)
            return True

    def verify(self, secret: str) -> ApiKey | None:
        if not API_KEY_PATTERN.fullmatch(secret):
            return None
        digest = hashlib.sha256(secret.encode()).hexdigest()
        try:
            records = self._load()
        except UserFacingError:
            return None
        return next(
            (record.key for record in records if hmac.compare_digest(record.sha256, digest)),
            None,
        )
