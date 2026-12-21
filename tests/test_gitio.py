import fcntl
import os
import shlex
import shutil
import subprocess
import sys
import time

import pytest
from fakes.git_repos import make_repo

from pion_agent import gitio


def test_redact_url():
    assert gitio.redact_url("https://user:tok@h/x") == "https://***@h/x"
    assert gitio.redact_url("ssh://git@h/x") == "ssh://git@h/x"
    assert gitio.redact_url("https://h/x@main") == "https://h/x@main"


def test_rejects_dash_arguments():
    with pytest.raises(gitio.GitError):
        gitio.check_ref("--upload-pack=x")


@pytest.fixture
def real_git_env(monkeypatch):
    if not shutil.which("git"):
        pytest.skip("本机没有 git")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def test_ext_protocol_blocked(tmp_path, real_git_env):
    marker = tmp_path / "ran"
    with pytest.raises(gitio.GitError, match="transport 'ext' not allowed"):
        gitio.run_git(["clone", "--", f"ext::touch {marker}", str(tmp_path / "clone")])
    assert not marker.exists()


def test_hooks_not_run(tmp_path, real_git_env):
    repo = make_repo(tmp_path, {"a": "contents"})
    template = tmp_path / "template"
    hooks = template / "hooks"
    hooks.mkdir(parents=True)
    hook = hooks / "post-checkout"
    marker = tmp_path / "ran"
    hook.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(marker))}\n")
    hook.chmod(0o700)
    destination = tmp_path / "clone"
    gitio.run_git(["clone", f"--template={template}", "--", repo.as_uri(), str(destination)])
    assert (destination / ".git/hooks/post-checkout").is_file()
    gitio.run_git(["checkout", "--detach", "HEAD"], cwd=destination)
    assert (destination / "a").read_text() == "contents"
    assert not marker.exists()


@pytest.fixture
def fake_git(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))

    def write(body, *, interpreter=sys.executable):
        path = tmp_path / "git"
        path.write_text(f"#!{interpreter}\n{body}")
        path.chmod(0o700)
        return path

    return write


def test_env_stripped(fake_git, monkeypatch):
    fake_git(
        "import os\n"
        "print(os.getenv('SECRET_X'), os.getenv('GIT_TERMINAL_PROMPT'),"
        " os.getenv('GIT_SSH_COMMAND'))\n"
    )
    monkeypatch.setenv("SECRET_X", "sensitive")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "1")
    assert gitio.run_git(["status"], exclude_env=["SECRET_X"]).strip() == (
        "None 0 ssh -oBatchMode=yes"
    )


def test_timeout_kills(fake_git, tmp_path):
    pid_file = tmp_path / "pid"
    executable = fake_git(
        '[ "$1" = warmup ] && exit 0\n'
        f"echo $$ > {shlex.quote(str(pid_file))}\nexec /bin/sleep 30\n",
        interpreter="/bin/sh",
    )
    subprocess.run([executable, "warmup"], check=True, timeout=3)
    start = time.monotonic()
    try:
        with pytest.raises(gitio.GitError, match="^Git 操作超时$"):
            gitio.run_git(["status"], timeout=0.3)
        assert time.monotonic() - start < 1
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)
    finally:
        if pid_file.is_file():
            try:
                os.kill(int(pid_file.read_text()), 9)
            except ProcessLookupError:
                pass


def test_timeout_kills_descendant(fake_git, tmp_path):
    pid_file = tmp_path / "child"
    lock_file = tmp_path / "locked"
    executable = fake_git(
        "import fcntl, os, sys, time\n"
        "if sys.argv[1] == 'warmup': sys.exit()\n"
        "if os.fork() == 0:\n"
        f"    with open({str(lock_file)!r}, 'w') as lock:\n"
        "        fcntl.flock(lock, fcntl.LOCK_EX)\n"
        f"        with open({str(pid_file)!r}, 'w') as stream:\n"
        "            print(os.getpid(), file=stream)\n"
        "        time.sleep(30)\n"
        "    os._exit(0)\n"
        "os.wait()\n"
    )
    subprocess.run([executable, "warmup"], check=True, timeout=3)
    start = time.monotonic()
    try:
        with pytest.raises(gitio.GitError, match="^Git 操作超时$"):
            gitio.run_git(["status"], timeout=0.3)
        assert time.monotonic() - start < 1
        assert int(pid_file.read_text()) > 0
        with lock_file.open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        if pid_file.is_file():
            try:
                os.kill(int(pid_file.read_text()), 9)
            except ProcessLookupError:
                pass


def test_error_message_redacted(fake_git, monkeypatch):
    fake_git(
        "import sys\n"
        "print('earlier line', file=sys.stderr)\n"
        "sys.exit('fatal: https://user:tok@h/x sensitive')\n"
    )
    monkeypatch.setenv("SECRET_X", "sensitive")
    with pytest.raises(gitio.GitError, match=r"^fatal: https://\*\*\*@h/x \*\*\*$"):
        gitio.run_git(["status"], exclude_env=["SECRET_X"])


def test_missing_git(monkeypatch):
    monkeypatch.setenv("PATH", "")
    assert not gitio.git_available()
    with pytest.raises(gitio.GitError, match="安装 Git"):
        gitio.run_git(["status"])
