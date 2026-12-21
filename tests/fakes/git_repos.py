import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest


def git(repo: Path, *args: str, **extra_env: str) -> str:
    executable = shutil.which("git")
    if executable is None:
        pytest.skip("本机没有 git")
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_ALLOW_PROTOCOL="file",
        GIT_AUTHOR_NAME="Test",
        GIT_AUTHOR_EMAIL="test@example.invalid",
        GIT_COMMITTER_NAME="Test",
        GIT_COMMITTER_EMAIL="test@example.invalid",
    )
    env.update(extra_env)
    return subprocess.run(
        [executable, "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo, env=env, capture_output=True, text=True, check=True, timeout=5,
    ).stdout.strip()


def make_repo(tmp_path, files: dict[str, str | bytes], *, branch="main") -> Path:
    repo = tmp_path / "source"
    repo.mkdir(parents=True)
    git(repo, "init", "--initial-branch", branch, "--template=")
    commit(repo, files, "initial")
    return repo


def commit(repo, files, message) -> str:
    for name, body in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body.encode() if isinstance(body, str) else body)
    git(repo, "add", "--all")
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def skill_md(name, description) -> str:
    return f"---\nname: {json.dumps(name)}\ndescription: {json.dumps(description)}\n---\n"
