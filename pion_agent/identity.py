import fcntl
import json
import math
import os
import secrets
import tempfile
import time
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path

from pion_agent.errors import UserFacingError

_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_CODE_TTL = 3600
_REQUEST_INTERVAL = 600
_MAX_PENDING = 3
_MAX_FAILURES = 5
_LOCKOUT_DURATION = 3600


class Role(Enum):
    UNKNOWN = "unknown"
    RESTRICTED = "restricted"
    OWNER = "owner"


@dataclass(frozen=True)
class Pending:
    channel: str
    user_id: str
    user_name: str
    chat_id: str
    code: str
    expires_at: float


@dataclass(frozen=True)
class Approved:
    channel: str
    user_id: str
    user_name: str
    chat_id: str
    approved_at: float


@dataclass(frozen=True)
class PendingGroup:
    channel: str
    chat_id: str
    title: str
    code: str
    expires_at: float


@dataclass(frozen=True)
class ApprovedGroup:
    channel: str
    chat_id: str
    title: str
    approved_at: float


class PairingError(UserFacingError):
    """配对或主人管理失败。"""


def _record_fields(record: dict) -> dict:
    return {key: value for key, value in record.items() if key != "kind"}


def _matches(record: dict, channel: str, user_id: str) -> bool:
    return record["kind"] == "user" and (record["channel"], record["user_id"]) == (channel, user_id)


class Identity:
    def __init__(
        self,
        pairing_dir: Path,
        allow_users: Mapping[str, Collection[str]] | None = None,
        clock: Callable[[], float] = time.time,
        *,
        allow_groups: Mapping[str, Collection[str]] | None = None,
    ):
        self._dir = pairing_dir
        self._path = pairing_dir / "identity.json"
        self._allow_users = {} if allow_users is None else allow_users
        self._allow_groups = {} if allow_groups is None else allow_groups
        self._clock = clock

    def _load(self) -> dict:
        try:
            with self._path.open(encoding="utf-8") as file:
                return json.load(file)
        except FileNotFoundError:
            return {"pending": [], "approved": [], "owners": [], "issued_at": {}, "failures": {}}
        except (OSError, ValueError) as error:
            raise PairingError("无法读取配对状态") from error

    @contextmanager
    def _locked_state(self) -> Iterator[dict]:
        self._dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        # 锁定不会被原子改名替换的目录，让网关与 CLI 串行修改同一份状态。
        descriptor = os.open(self._dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield self._load()
        finally:
            os.close(descriptor)

    def _save(self, state: dict) -> None:
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._dir, delete=False
            ) as file:
                temporary = Path(file.name)
                os.fchmod(file.fileno(), 0o600)
                json.dump(state, file, ensure_ascii=False)
                file.flush()
                os.fsync(file.fileno())
            temporary.replace(self._path)
        except OSError as error:
            raise PairingError("无法保存配对状态") from error
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _role(self, state: dict, channel: str, user_id: str) -> Role:
        if any(_matches(record, channel, user_id) for record in state["owners"]):
            return Role.OWNER
        if user_id in self._allow_users.get(channel, ()) or any(
            _matches(record, channel, user_id) for record in state["approved"]
        ):
            return Role.RESTRICTED
        return Role.UNKNOWN

    def request_code(self, channel: str, user_id: str, user_name: str, chat_id: str) -> str | None:
        with self._locked_state() as state:
            if self._role(state, channel, user_id) is not Role.UNKNOWN:
                return None
            return self._issue_code(state, {
                "channel": channel, "kind": "user", "user_id": user_id,
                "user_name": user_name, "chat_id": chat_id,
            }, "user_id", "issued_at")

    def request_group_code(self, channel: str, chat_id: str, title: str) -> str | None:
        with self._locked_state() as state:
            if self._group_approved(state, channel, chat_id):
                return None
            return self._issue_code(state, {
                "channel": channel, "kind": "group", "chat_id": chat_id, "title": title,
            }, "chat_id", "group_issued_at")

    def _issue_code(self, state: dict, subject: dict, id_field: str, issued_key: str) -> str | None:
        channel, subject_id = subject["channel"], subject[id_field]
        now = self._clock()
        issued = state.setdefault(issued_key, {})
        recent = {
            key: at for key, at in issued.get(channel, {}).items()
            if now - at < _REQUEST_INTERVAL
        }
        if subject_id in recent:
            return None

        active = [record for record in state["pending"] if record["expires_at"] > now]
        channel_records = [record for record in active if record["channel"] == channel]
        if len(channel_records) >= _MAX_PENDING:
            return None

        existing_codes = {record["code"] for record in channel_records}
        code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))
        while code in existing_codes:
            code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))
        others = [
            record for record in active
            if not (
                (record["channel"], record["kind"]) == (channel, subject["kind"])
                and record[id_field] == subject_id
            )
        ]
        state["pending"] = [*others, dict(subject, code=code, expires_at=now + _CODE_TTL)]
        issued[channel] = {**recent, subject_id: now}
        self._save(state)
        return code

    def approve(self, channel: str, code: str, *, owner: bool = False) -> Approved | ApprovedGroup:
        with self._locked_state() as state:
            now = self._clock()
            failures = state["failures"]
            failure = failures.get(channel, {})
            lock_until = failure.get("lock_until")
            if lock_until is not None and now < lock_until:
                minutes = math.ceil((lock_until - now) / 60)
                raise PairingError(f"失败次数过多，请 {minutes} 分钟后再试")

            code = code.upper()
            match = next(
                (
                    record for record in state["pending"]
                    if record["channel"] == channel
                    and record["code"] == code and record["expires_at"] > now
                ),
                None,
            )
            if match is None:
                count = 1 if lock_until is not None else failure.get("count", 0) + 1
                failure = {"count": count}
                if count >= _MAX_FAILURES:
                    failure["lock_until"] = now + _LOCKOUT_DURATION
                failures[channel] = failure
                self._save(state)
                raise PairingError("配对码无效或已过期")

            if match["kind"] == "group":
                if owner:
                    raise PairingError("群不能被指定为主人")
                group = ApprovedGroup(channel, match["chat_id"], match["title"], now)
                state["pending"].remove(match)
                state["approved"].append(dict(asdict(group), kind="group"))
                failures.pop(channel, None)
                self._save(state)
                return group

            approved = Approved(channel, match["user_id"], match["user_name"], match["chat_id"], now)
            record = dict(asdict(approved), kind="user")
            state["pending"].remove(match)
            state["approved"].append(record)
            owners = state["owners"]
            for index, existing in enumerate(owners):
                if _matches(existing, channel, approved.user_id):
                    owners[index] = record
                    break
            else:
                if owner:
                    owners.append(record)
            failures.pop(channel, None)
            self._save(state)
            return approved

    def revoke(self, channel: str, user_id: str) -> bool:
        with self._locked_state() as state:
            changed = False
            for key in ("approved", "owners"):
                records = state[key]
                state[key] = [
                    record for record in records if not _matches(record, channel, user_id)
                ]
                changed |= len(state[key]) != len(records)
            if changed:
                self._save(state)
            return changed

    def pending(self, channel: str | None = None) -> list[Pending]:
        now = self._clock()
        return [
            Pending(**_record_fields(record))
            for record in self._load()["pending"]
            if record["kind"] == "user" and record["expires_at"] > now
            and (channel is None or record["channel"] == channel)
        ]

    def approved(self, channel: str | None = None) -> list[Approved]:
        return [
            Approved(**_record_fields(record))
            for record in self._load()["approved"]
            if record["kind"] == "user" and (channel is None or record["channel"] == channel)
        ]

    def role(self, channel: str, user_id: str) -> Role:
        return self._role(self._load(), channel, user_id)

    def _group_approved(self, state: dict, channel: str, chat_id: str) -> bool:
        return chat_id in self._allow_groups.get(channel, ()) or any(
            record["kind"] == "group" and (record["channel"], record["chat_id"]) == (channel, chat_id)
            for record in state["approved"]
        )

    def group_approved(self, channel: str, chat_id: str) -> bool:
        return self._group_approved(self._load(), channel, chat_id)

    def revoke_group(self, channel: str, chat_id: str) -> bool:
        with self._locked_state() as state:
            records = state["approved"]
            state["approved"] = [
                record for record in records
                if not (
                    record["kind"] == "group"
                    and (record["channel"], record["chat_id"]) == (channel, chat_id)
                )
            ]
            if len(state["approved"]) == len(records):
                return False
            self._save(state)
            return True

    def pending_groups(self, channel: str | None = None) -> list[PendingGroup]:
        now = self._clock()
        return [
            PendingGroup(**_record_fields(record))
            for record in self._load()["pending"]
            if record["kind"] == "group" and record["expires_at"] > now
            and (channel is None or record["channel"] == channel)
        ]

    def approved_groups(self, channel: str | None = None) -> list[ApprovedGroup]:
        return [
            ApprovedGroup(**_record_fields(record))
            for record in self._load()["approved"]
            if record["kind"] == "group" and (channel is None or record["channel"] == channel)
        ]

    def owner_add(self, channel: str, user_id: str) -> None:
        with self._locked_state() as state:
            role = self._role(state, channel, user_id)
            if role is Role.UNKNOWN:
                raise PairingError(f"用户 {user_id} 还没有获得批准，请先批准再指定为主人")
            if role is Role.OWNER:
                return
            record = next(
                (record for record in state["approved"] if _matches(record, channel, user_id)),
                None,
            )
            if record is None:
                # 配置只提供用户 ID，渠道私聊 ID 必须来自实际配对记录。
                record = dict(asdict(Approved(channel, user_id, "", "", self._clock())), kind="user")
            state["owners"].append(record)
            self._save(state)

    def owner_remove(self, channel: str, user_id: str) -> bool:
        with self._locked_state() as state:
            records = state["owners"]
            state["owners"] = [record for record in records if not _matches(record, channel, user_id)]
            if len(state["owners"]) == len(records):
                return False
            self._save(state)
            return True

    def owners(self) -> list[Approved]:
        return [
            Approved(**_record_fields(record))
            for record in self._load()["owners"]
            if record["kind"] == "user"
        ]
