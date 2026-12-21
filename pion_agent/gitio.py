"""Git 命令入口。"""

import os
import re
import shutil
import signal
import subprocess
import unicodedata
from collections.abc import Iterable, Sequence
from pathlib import Path

from pion_agent.errors import UserFacingError

_URL_CREDENTIALS = re.compile(r"(https://)[^/\s?#]*@", re.IGNORECASE)


class GitError(UserFacingError):
    pass


def git_available() -> bool:
    return shutil.which("git") is not None


def redact_url(url: str) -> str:
    return _URL_CREDENTIALS.sub(r"\g<1>***@", url)


def run_git(args: Sequence[str], *, cwd: Path | None = None, timeout: float = 120.0,
            exclude_env: Iterable[str] = ()) -> str:
    env = os.environ.copy()
    excluded = {env.pop(name, "") for name in exclude_env} - {""}
    for name in tuple(env):
        if name.startswith("GIT_TRACE") or name == "GIT_CURL_VERBOSE":
            del env[name]
    env.update(GIT_TERMINAL_PROMPT="0", GIT_SSH_COMMAND="ssh -oBatchMode=yes")
    executable = shutil.which("git", path=env.get("PATH", os.defpath))
    if executable is None:
        raise GitError("没有找到 git 命令，请先安装 Git")
    command = [
        os.path.abspath(executable), "-c", "protocol.ext.allow=never",
        "-c", "core.hooksPath=/dev/null", *args,
    ]
    try:
        with subprocess.Popen(
            command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
            encoding="utf-8", errors="replace", umask=0o077,
        ) as process:
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise GitError("Git 操作超时") from None
    except OSError:
        raise GitError("无法运行 Git，请检查 Git 安装和工作目录") from None
    if process.returncode:
        lines = stderr.rstrip().splitlines()
        message = redact_url(lines[-1]) if lines else "Git 操作失败"
        for value in sorted(excluded, key=len, reverse=True):
            message = message.replace(value, "***")
        raise GitError(message)
    return stdout


def check_ref(value: str) -> str:
    if not value or value.startswith("-") or any(
        c.isspace() or unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in value
    ):
        raise GitError("Git 地址、引用或路径为空，或包含选项前缀、空白或控制字符")
    return value
