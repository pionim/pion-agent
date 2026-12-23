"""规划和执行技能市场操作。"""

import fcntl
import os
import shutil
import stat
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from pion_agent.config import SkillSource
from pion_agent.errors import UserFacingError
from pion_agent.gitio import redact_url
from pion_agent.paths import Home, _mkdir_private
from pion_agent.skillhub.audit import Audit, Rejected, audit_skill
from pion_agent.skillhub.fetch import Candidate, Checkout, fetch_source, find_skills
from pion_agent.skillhub.records import Record, Records, hash_tree, local_changes
from pion_agent.skills import (
    _NAME_PATTERN,
    SkillError,
    SkillLibrary,
    _read_frontmatter,
)


@dataclass(frozen=True)
class Plan:
    name: str
    candidate: Candidate
    checkout: Checkout
    audit: Audit
    changes: tuple[str, ...]

    @property
    def previous_commit(self) -> str | None:
        return None

    @property
    def overwritten_edits(self) -> tuple[str, ...]:
        return ()


@dataclass(frozen=True)
class SkillApproval:
    plan: Plan
    id: str
    outcome: str


def _approval_id(plan: Plan, approval: SkillApproval | None) -> str | None:
    if approval is None:
        return None
    if approval.plan is not plan or approval.outcome != "once":
        raise UserFacingError("技能来源或版本需要重新审批")
    return approval.id


@dataclass(frozen=True)
class _PreparedPlan(Plan):
    files: dict[str, str]
    previous: Record | None
    local_files: dict[str, str]
    local_edits: tuple[str, ...]

    @property
    def previous_commit(self) -> str | None:
        return self.previous.commit if self.previous is not None else None

    @property
    def overwritten_edits(self) -> tuple[str, ...]:
        return self.local_edits


def search(home: Home, sources: Sequence[SkillSource], query: str, *, refresh: bool = False
           ) -> tuple[list[tuple[SkillSource, Candidate]], list[str]]:
    terms = query.casefold().split()
    results = []
    errors = []
    for source in sources:
        try:
            candidates = find_skills(fetch_source(home, source, refresh=refresh))
        except UserFacingError as error:
            errors.append(redact_url(f"{source.name}：{error}"))
            continue
        for candidate in candidates:
            name, description = candidate.name.casefold(), candidate.description.casefold()
            if len(results) < 50 and all(term in name or term in description for term in terms):
                results.append((source, candidate))
    return results, errors


def _name(name: str) -> str:
    if not _NAME_PATTERN.fullmatch(name):
        raise UserFacingError("技能名字不符合要求")
    return name


def _check_install_slot(library: SkillLibrary, candidate: Candidate, checkout: Checkout) -> None:
    target = library.root / candidate.name
    record = Records(library.root)._read().get(candidate.name)
    if record and (record.url, record.path) == (checkout.source.url, candidate.relative):
        raise UserFacingError(f"技能 {candidate.name} 已有安装记录，请使用 skills update")
    if record or target.exists() or target.is_symlink() or library.get(candidate.name):
        raise UserFacingError(f"技能 {candidate.name} 与本地已有技能冲突")


def _audit(candidate: Candidate) -> Audit:
    if candidate.relative != "." and candidate.directory.name != candidate.name:
        raise Rejected("SKILL.md 中的技能名字与目录名不同")
    audit = audit_skill(candidate.directory)
    if _read_frontmatter(candidate.directory / "SKILL.md")["name"] != candidate.name:
        raise Rejected("SKILL.md 中的技能名字发生变化")
    return audit


def _included(path: str) -> bool:
    return all(part.lower() != ".git" for part in Path(path).parts)


def _source_files(directory: Path) -> dict[str, str]:
    return {path: digest for path, digest in hash_tree(directory).items() if _included(path)}


def plan_install(home: Home, source: SkillSource, *, name: str | None = None) -> Plan:
    checkout = fetch_source(home, source)
    candidates = find_skills(checkout)
    if not candidates:
        raise UserFacingError("技能源里没有可安装的技能")
    selected = candidates if name is None else [item for item in candidates if item.name == name]
    if len(selected) != 1:
        choices = "、".join(sorted({item.name for item in candidates}))
        raise UserFacingError(f"请用 --name 指定唯一的技能，可选名字：{choices}")
    candidate = selected[0]
    _check_install_slot(SkillLibrary(home.skills_dir, env={}, toolsets=()), candidate, checkout)
    audit = _audit(candidate)
    files = _source_files(candidate.directory)
    return _PreparedPlan(candidate.name, candidate, checkout, audit, tuple(files),
                         files, None, {}, ())


def plan_update(home: Home, name: str, *, force: bool = False) -> Plan | None:
    name = _name(name)
    target = home.skills_dir / name
    record = Records(home.skills_dir)._read().get(name)
    if record is None:
        raise UserFacingError(f"技能 {name} 不是从技能市场安装的")
    edits = tuple(local_changes(target, record))
    if edits and not force:
        raise UserFacingError(redact_url(
            f"技能 {name} 有本地改动：{'、'.join(edits)}。请用 --force 覆盖。"
        ))
    source = SkillSource(name, record.url, "" if record.path == "." else record.path, record.ref)
    checkout = fetch_source(home, source, refresh=True)
    candidates = [item for item in find_skills(checkout)
                  if item.name == name and item.relative == record.path]
    if not candidates:
        raise UserFacingError(f"新版本在原路径没有技能 {name}")
    candidate = candidates[0]
    audit = _audit(candidate)
    files = _source_files(candidate.directory)
    if checkout.commit == record.commit and files == record.files and not edits:
        return None
    changes = tuple(sorted(
        item for item in files.keys() | record.files.keys() if files.get(item) != record.files.get(item)
    ))
    return _PreparedPlan(name, candidate, checkout, audit, changes, files, record,
                         hash_tree(target), edits)


def _copy_tree(source: Path, staged: Path) -> None:
    if source.is_symlink():
        raise Rejected("技能目录是符号链接")
    def raise_walk_error(error: OSError) -> None:
        raise error

    for parent, directories, files, descriptor in os.fwalk(source, onerror=raise_walk_error):
        destination = staged / Path(parent).relative_to(source)
        directories[:] = [name for name in directories if name.lower() != ".git"]
        for name in directories + [name for name in files if name.lower() != ".git"]:
            mode = os.stat(name, dir_fd=descriptor, follow_symlinks=False).st_mode
            target = destination / name
            if stat.S_ISDIR(mode):
                target.mkdir(mode=0o700)
            elif stat.S_ISREG(mode):
                _copy_file(descriptor, name, target)
            else:
                raise Rejected("复制时发现符号链接或非普通文件")


def _copy_file(directory: int, name: str, target: Path) -> None:
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(descriptor, "rb") as source:
        mode = os.fstat(source.fileno()).st_mode
        if not stat.S_ISREG(mode):
            raise Rejected("复制时发现非普通文件")
        descriptor = os.open(
            target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700 if mode & 0o111 else 0o600,
        )
        with os.fdopen(descriptor, "wb") as destination:
            shutil.copyfileobj(source, destination)


@contextmanager
def _staged(library: SkillLibrary, plan: Plan) -> Iterator[tuple[Path, dict[str, str]]]:
    with tempfile.TemporaryDirectory(prefix=".staging-", dir=library.root) as temporary:
        staged = Path(temporary)
        _copy_tree(plan.candidate.directory, staged)
        audited = audit_skill(staged)
        if _read_frontmatter(staged / "SKILL.md")["name"] != plan.name:
            raise Rejected("复制后的技能名字与计划不同")
        files = hash_tree(staged)
        expected_files = tuple(path for path in plan.audit.files if _included(path))
        expected_scripts = tuple(path for path in plan.audit.scripts if _included(path))
        if (
            audited.files != expected_files or audited.scripts != expected_scripts
            or (expected_files == plan.audit.files and audited != plan.audit)
            or (isinstance(plan, _PreparedPlan) and files != plan.files)
        ):
            raise Rejected("技能内容在计划后发生变化，请重新审查")
        yield staged, files


@contextmanager
def _market_mutation(home: Home) -> Iterator[SkillLibrary]:
    try:
        _mkdir_private(home.root)
        descriptor = os.open(home.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield SkillLibrary(home.skills_dir, env={}, toolsets=())
        finally:
            os.close(descriptor)
    except (OSError, SkillError) as error:
        raise UserFacingError("无法修改技能目录，请检查目录权限、磁盘空间与技能名字") from error


def _record(plan: Plan, files: dict[str, str], approval_id: str | None) -> Record:
    checkout = plan.checkout
    return Record(plan.name, checkout.source.url, plan.candidate.relative, checkout.source.ref,
                  checkout.commit, datetime.now(UTC).isoformat(), files, approval_id)


def apply_install(home: Home, plan: Plan, *, approval: SkillApproval | None = None) -> Record:
    approval_id = _approval_id(plan, approval)
    target = home.skills_dir / _name(plan.name)
    if plan.name != plan.candidate.name:
        raise Rejected("技能名字与安装计划不同")
    with _market_mutation(home) as library:
        _mkdir_private(library.root)
        with library._mutation():
            _check_install_slot(library, plan.candidate, plan.checkout)
            with _staged(library, plan) as (staged, files):
                record = _record(plan, files, approval_id)
                staged.rename(target)
                try:
                    Records(library.root).put(record)
                except BaseException:
                    target.rename(staged)
                    raise
    return record


def apply_update(home: Home, plan: Plan, *, approval: SkillApproval | None = None) -> Record:
    approval_id = _approval_id(plan, approval)
    target = home.skills_dir / _name(plan.name)
    with _market_mutation(home) as library, library._mutation():
        records = Records(library.root)
        previous = records._read().get(plan.name)
        if (
            not isinstance(plan, _PreparedPlan) or previous is None or previous != plan.previous
            or tuple(local_changes(target, previous)) != plan.local_edits
            or hash_tree(target) != plan.local_files
        ):
            raise UserFacingError("本地技能在计划后发生变化，请重新检查更新")
        with _staged(library, plan) as (staged, files):
            record = _record(plan, files, approval_id)
            trash = library.root / ".trash"
            _mkdir_private(trash)
            library._directory(trash)
            timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
            old = trash / f"{plan.name}-{timestamp}"
            target.rename(old)
            try:
                staged.rename(target)
            except BaseException:
                old.rename(target)
                raise
            try:
                records.put(record)
            except BaseException:
                target.rename(staged)
                old.rename(target)
                raise
    return record


def remove(home: Home, name: str) -> Path:
    _name(name)
    with _market_mutation(home) as library:
        skill = library.get(name)
        if skill is None:
            raise UserFacingError(f"找不到技能 {name}")
        _mkdir_private(library.root / ".trash")
        moved = library.delete(name)
        try:
            Records(library.root).remove(name)
        except BaseException:
            moved.rename(skill.directory)
            raise
    return moved
