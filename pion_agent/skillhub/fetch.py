"""获取可复用的技能检出快照，并在快照内查找技能。"""

import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from pion_agent.config import SkillSource, load_env_file
from pion_agent.errors import UserFacingError
from pion_agent.gitio import check_ref, run_git
from pion_agent.paths import Home, _mkdir_private
from pion_agent.skillhub.target import _source_path
from pion_agent.skills import SkillError, _read_frontmatter

_COMMIT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_SNAPSHOT_NAME = re.compile(rf"({_COMMIT_ID.pattern})-[0-9a-f]{{32}}")


@dataclass(frozen=True)
class Checkout:
    source: SkillSource
    root: Path
    commit: str


@dataclass(frozen=True)
class Candidate:
    name: str
    description: str
    directory: Path
    relative: str


def _checkout_root(tree: Path, path: str) -> Path:
    root = tree
    for part in Path(path).parts:
        root /= part
        if root.is_symlink():
            raise UserFacingError(f"技能源路径包含符号链接：{path}")
        if not root.is_dir():
            raise UserFacingError(f"技能源中没有目录：{path}")
    return root


def _clone(source: SkillSource, destination: Path, home: Home) -> str:
    excluded = load_env_file(home).keys()
    args = ["clone", "--depth", "1", "--no-local", "--no-recurse-submodules"]
    if source.ref is not None:
        args.extend(("--branch", check_ref(source.ref)))
    run_git([*args, "--", source.url, str(destination)], exclude_env=excluded)
    commit = run_git(["rev-parse", "--verify", "HEAD"], cwd=destination, exclude_env=excluded).strip()
    if not _COMMIT_ID.fullmatch(commit):
        raise UserFacingError("Git 返回的提交号无效")
    shutil.rmtree(destination / ".git")
    for directory, _, files in os.walk(destination):
        Path(directory).chmod(0o700)
        for name in files:
            path = Path(directory) / name
            mode = path.lstat().st_mode
            if stat.S_ISREG(mode):
                path.chmod(0o700 if mode & 0o111 else 0o600)
    return commit


def fetch_source(home: Home, source: SkillSource, *, refresh: bool = False,
                 max_age: float = 3600.0) -> Checkout:
    check_ref(source.url)
    if source.ref is not None:
        check_ref(source.ref)
    path = _source_path(source.path)
    key = hashlib.sha256(json.dumps([source.url, source.ref]).encode()).hexdigest()[:16]
    cache = home.cache_dir / "skill-sources" / key
    current = cache / "current"
    try:
        _mkdir_private(cache)
        with os.fdopen(os.open(cache / ".lock", os.O_CREAT | os.O_RDWR, 0o600), "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not refresh and current.is_symlink():
                name = os.readlink(current)
                snapshot = _SNAPSHOT_NAME.fullmatch(name)
                if (
                    snapshot and (cache / name).is_dir()
                    and time.time() - current.lstat().st_mtime < max_age
                ):
                    return Checkout(source, _checkout_root(cache / name, path), snapshot[1])
            with tempfile.TemporaryDirectory(prefix=".fetch-", dir=cache) as temporary:
                staging = Path(temporary)
                tree = staging / "tree"
                commit = _clone(source, tree, home)
                _checkout_root(tree, path)
                snapshot = cache / f"{commit}-{uuid4().hex}"
                tree.rename(snapshot)
                # 快照地址绑定提交。刷新过程中等待批准的调用方仍可读原来的快照。
                pointer = staging / "current"
                try:
                    pointer.symlink_to(snapshot.name, target_is_directory=True)
                    pointer.replace(current)
                except OSError:
                    shutil.rmtree(snapshot)
                    raise
                return Checkout(source, _checkout_root(snapshot, path), commit)
    except OSError:
        raise UserFacingError("无法读取或写入技能源缓存") from None


def find_skills(checkout: Checkout) -> list[Candidate]:
    found = []
    repo_root = checkout.root
    for _ in Path(checkout.source.path).parts:
        repo_root = repo_root.parent

    def visit(directory: Path, depth: int) -> None:
        marker = directory / "SKILL.md"
        try:
            mode = marker.lstat()
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISREG(mode.st_mode) and mode.st_size <= 5 * 1024 * 1024:
                try:
                    header = _read_frontmatter(marker)
                except SkillError:
                    pass
                else:
                    found.append(Candidate(
                        header["name"], header["description"], directory,
                        directory.relative_to(repo_root).as_posix(),
                    ))
            if depth == 0:
                return
        if depth < 4:
            for child in sorted(directory.iterdir()):
                if not child.name.startswith(".") and not child.is_symlink() and child.is_dir():
                    visit(child, depth + 1)

    try:
        visit(checkout.root, 0)
    except OSError:
        raise UserFacingError("无法读取技能源检出目录") from None
    return found
