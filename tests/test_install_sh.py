"""install.sh 的测试：全部使用假的 uv/curl/git/uname，不联网、不碰真实 HOME 和终端。"""

from __future__ import annotations

import errno
import os
import pty
import re
import select
import shutil
import stat
import subprocess
import termios
import time
from pathlib import Path

import pytest

import pion_agent

INSTALL_SH = Path(__file__).resolve().parent.parent / "install.sh"
# macOS 上 /bin/bash 是 3.2，测试要在它下面跑。
BASH = "/bin/bash" if os.path.exists("/bin/bash") else (shutil.which("bash") or "bash")
REPO = "file:///fake/repo.git"
TOOLS = ("mkdir", "ln", "readlink", "env", "sh", "cp", "chmod", "cat", "rm", "ls", "mktemp", "sed", "grep", "tail", "date", "sleep")

UV_STUB = """#!/bin/bash
echo "$0 $*" >> "$PION_TEST_LOG"
if [ "$1" = python ]; then echo "UV_PYTHON_INSTALL_BIN=${UV_PYTHON_INSTALL_BIN:-unset}" >> "$PION_TEST_LOG"; fi
if [ "$1" = venv ]; then
  venv="${@: -1}"
  # 与真实 uv 一致：目录已存在且非空时，没有 UV_VENV_CLEAR 就报错
  if [ -d "$venv" ] && [ -n "$(ls -A "$venv")" ]; then
    if [ "${UV_VENV_CLEAR:-}" = 1 ]; then
      rm -rf "$venv"
    else
      echo "A directory already exists at: $venv" >&2
      exit 2
    fi
  fi
  mkdir -p "$venv/bin"
  printf '#!/bin/bash\\necho "$0 $*" >> "$PION_TEST_LOG"\\n' > "$venv/bin/python"
  cat > "$venv/bin/pion-agent" <<'INNER'
#!/bin/bash
echo "$0 $*" >> "$PION_TEST_LOG"
case "$1" in
  update) echo "update-failure-reason" >&2; exit "${FAKE_UPDATE_RC:-0}" ;;
  setup) IFS= read -r line; printf "stdin:%s\\nlang:%s\\n" "$line" "${PION_AGENT_LANG:-unset}" >> "$PION_TEST_LOG"; exit "${FAKE_SETUP_RC:-0}" ;;
esac
INNER
  chmod +x "$venv/bin/python" "$venv/bin/pion-agent"
fi
"""

GIT_STUB = """#!/bin/bash
echo "git $*" >> "$PION_TEST_LOG"
if [ "$1" = clone ]; then
  if [ -n "${FAKE_CLONE_DELAY:-}" ]; then sleep "$FAKE_CLONE_DELAY"; fi
  if [ -n "${FAKE_CLONE_OUTPUT:-}" ]; then printf '%s\\n' "$FAKE_CLONE_OUTPUT"; fi
  [ "${FAKE_CLONE_RC:-0}" -eq 0 ] || exit "$FAKE_CLONE_RC"
  mkdir -p "${@: -1}/.git"
fi
"""

CURL_STUB = """#!/bin/bash
echo "curl $*" >> "$PION_TEST_LOG"
cat <<'INNER'
echo "installer UV_NO_MODIFY_PATH=$UV_NO_MODIFY_PATH" >> "$PION_TEST_LOG"
echo "bootstrap-marker"
mkdir -p "$HOME/.local/bin"
cp "$PION_TEST_UV_SRC" "$HOME/.local/bin/uv"
chmod +x "$HOME/.local/bin/uv"
INNER
"""


def _write_exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class Env:
    def __init__(
        self, tmp: Path, *, git: bool = True, uv: bool = True, uname: str = "Linux"
    ):
        self.tmp = tmp
        self.home = tmp / "home"
        self.home.mkdir()
        self.log = tmp / "log"
        self.log.write_text("")
        self.root = self.home / ".pion-agent"
        self.stub = tmp / "stub"
        self.stub.mkdir()
        tools = tmp / "tools"
        tools.mkdir()
        for name in TOOLS:
            found = shutil.which(name)
            assert found, name
            (tools / name).symlink_to(found)
        uv_src = tmp / "uv_src"
        _write_exe(uv_src, UV_STUB)
        _write_exe(self.stub / "uname", f'#!/bin/bash\necho "{uname}"\n')
        _write_exe(self.stub / "curl", CURL_STUB)
        if git:
            _write_exe(self.stub / "git", GIT_STUB)
        if uv:
            _write_exe(self.stub / "uv", UV_STUB)
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{self.stub}:{tools}",
            "SHELL": "/bin/bash",
            "LANG": "C",
            "TMPDIR": str(tmp),
            "PION_TEST_LOG": str(self.log),
            "PION_TEST_UV_SRC": str(uv_src),
            "PION_AGENT_REPO": REPO,
            "PION_AGENT_TTY": str(tmp / "no-such-tty"),
        }

    def lines(self) -> list[str]:
        return [x for x in self.log.read_text().splitlines() if x]

    def make_tty(self) -> Path:
        tty = self.tmp / "tty"
        tty.write_text("")
        self.env["PION_AGENT_TTY"] = str(tty)
        return tty

    def install(self, **extra: str) -> subprocess.CompletedProcess[str]:
        """像 `curl | bash` 一样把脚本从 stdin 喂给 bash。"""
        return subprocess.run(
            check=False,
            args=[BASH, "-s"],
            input=INSTALL_SH.read_text(),
            env={**self.env, **extra},
            cwd=self.tmp,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def call(self, code: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            check=False,
            args=[
                BASH,
                "-c",
                f'PION_AGENT_INSTALL_SOURCED=1 . "{INSTALL_SH}"; {code}',
            ],
            env={**self.env, **extra},
            cwd=self.tmp,
            capture_output=True,
            text=True,
            timeout=60,
            stdin=subprocess.DEVNULL,
        )

    def seed_checkout(self, root: Path | None = None) -> Path:
        root = root or self.root
        (root / "src" / ".git").mkdir(parents=True)
        return root

    def seed_venv(self, root: Path | None = None) -> None:
        root = root or self.root
        py = root / "venv" / "bin" / "python"
        py.parent.mkdir(parents=True)
        _write_exe(py, "#!/bin/bash\n")
        _write_exe(
            root / "venv" / "bin" / "pion-agent",
            '#!/bin/bash\necho "$0 $*" >> "$PION_TEST_LOG"\n'
            'case "$1" in update) echo "update-failure-reason" >&2; exit "${FAKE_UPDATE_RC:-0}";; '
            'setup) exit "${FAKE_SETUP_RC:-0}";; esac\n',
        )


@pytest.fixture
def e(tmp_path: Path) -> Env:
    return Env(tmp_path)


def out(r: subprocess.CompletedProcess[str]) -> str:
    return r.stdout + r.stderr


def test_install_sh_is_bash32_safe():
    text = INSTALL_SH.read_text()
    for bad in ("declare -A", "mapfile", "readarray", ",,}", "^^}", "&>>"):
        assert bad not in text


def test_last_line_calls_main():
    lines = [x for x in INSTALL_SH.read_text().splitlines() if x.strip()]
    assert lines[-1] == '[ -n "${PION_AGENT_INSTALL_SOURCED:-}" ] || main "$@"'


def test_default_repo_matches_repo_url():
    lines = [
        x for x in INSTALL_SH.read_text().splitlines() if x.startswith("DEFAULT_REPO=")
    ]
    assert lines == [f'DEFAULT_REPO="{pion_agent.REPO_URL}"']


def test_executable_bit():
    assert os.access(INSTALL_SH, os.X_OK)


def test_rejects_unsupported_platform(tmp_path):
    e = Env(tmp_path, uname="MINGW64_NT-10.0")
    r = e.install()
    assert r.returncode == 1
    assert "Only macOS and Linux are supported" in r.stderr
    assert e.lines() == []


def test_missing_git_hints_per_platform(tmp_path):
    (tmp_path / "a").mkdir()
    mac = Env(tmp_path / "a", git=False, uname="Darwin")
    r = mac.call("require_git darwin")
    assert r.returncode == 1
    assert "xcode-select --install" in r.stderr
    (tmp_path / "b").mkdir()
    lin = Env(tmp_path / "b", git=False)
    r = lin.call("require_git linux")
    assert r.returncode == 1
    assert "apt install git" in r.stderr and "dnf install git" in r.stderr


def test_installs_uv_when_missing_and_uses_absolute_path(tmp_path):
    e = Env(tmp_path, uv=False)
    r = e.install()
    assert r.returncode == 0, out(r)
    log = e.lines()
    curl = [x for x in log if x.startswith("curl ")]
    assert len(curl) == 1 and "astral.sh/uv/install.sh" in curl[0]
    assert "installer UV_NO_MODIFY_PATH=1" in log
    uv_path = f"{e.home}/.local/bin/uv"
    assert f"{uv_path} venv --seed --python 3.11 {e.root}/venv" in log


def test_fresh_install_runs_steps_in_order(e):
    r = e.install()
    assert r.returncode == 0, out(r)
    assert "not found" not in out(r)
    assert "[1/6]" in r.stdout and "[6/6]" in r.stdout
    root = e.root
    assert e.lines() == [
        f"git clone --branch main -- {REPO} {root}/src",
        f"{e.stub}/uv python install 3.11",
        "UV_PYTHON_INSTALL_BIN=0",
        f"{e.stub}/uv venv --seed --python 3.11 {root}/venv",
        f"{root}/venv/bin/python -m pip install -e {root}/src",
        f"{root}/venv/bin/python -m pion_agent selfcheck",
    ]
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    link = e.home / ".local" / "bin" / "pion-agent"
    assert link.is_symlink()
    assert os.readlink(link) == f"{root}/venv/bin/pion-agent"


def test_partial_install_resumes(e):
    e.seed_checkout()
    r = e.install()
    assert r.returncode == 0, out(r)
    log = e.lines()
    assert not any(x.startswith("git ") for x in log)
    assert f"{e.stub}/uv venv --seed --python 3.11 {e.root}/venv" in log
    assert (e.root / "venv" / "bin" / "python").exists()
    assert "is not a Git checkout" not in out(r)


def test_partial_with_python_but_no_entrypoint_resumes(e):
    # pip install 中途失败：venv/bin/python 在，pion-agent 不在
    e.seed_checkout()
    py = e.root / "venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    _write_exe(py, "#!/bin/bash\n")
    r = e.install()
    assert r.returncode == 0, out(r)
    log = e.lines()
    assert not any(x.startswith("git ") for x in log)
    assert not any("update --yes" in x for x in log)
    assert (e.root / "venv" / "bin" / "pion-agent").exists()
    assert (e.home / ".local" / "bin" / "pion-agent").is_symlink()


def test_partial_with_junk_venv_dir_resumes(e):
    e.seed_checkout()
    junk = e.root / "venv"
    junk.mkdir()
    (junk / "junk").write_text("x")
    r = e.install()
    assert r.returncode == 0, out(r)
    assert not (junk / "junk").exists()
    assert (junk / "bin" / "pion-agent").exists()


def test_relative_install_dir_is_refused(e):
    r = e.install(PION_AGENT_INSTALL_DIR="rel/dir")
    assert r.returncode == 1
    assert "PION_AGENT_INSTALL_DIR must be an absolute path" in r.stderr
    assert e.lines() == []


def test_existing_install_upgrades(e):
    e.seed_checkout()
    e.seed_venv()
    e.make_tty()
    r = e.install()
    assert r.returncode == 0, out(r)
    assert e.lines() == [f"{e.root}/venv/bin/pion-agent update --yes"]


def test_upgrade_failure_is_propagated(e):
    e.seed_checkout()
    e.seed_venv()
    r = e.install(FAKE_UPDATE_RC="3")
    assert r.returncode == 3
    assert "update-failure-reason" in out(r)
    assert str(e.root / "install.log") in r.stderr


def test_command_output_goes_to_log_not_terminal(e):
    r = e.install(FAKE_CLONE_OUTPUT="clone-marker")
    assert r.returncode == 0, out(r)
    log = e.root / "install.log"
    assert "clone-marker" in log.read_text()
    assert "clone-marker" not in out(r)
    assert stat.S_IMODE(log.stat().st_mode) == 0o600


def test_failure_shows_log_path_and_tail(e):
    lines = [f"clone-line-{i:02}" for i in range(1, 31)]
    log = e.root / "install.log"
    r = e.install(FAKE_CLONE_RC="3", FAKE_CLONE_OUTPUT="\n".join(lines))
    assert r.returncode == 1
    assert str(log) in r.stderr
    assert "Fix the issue and rerun the same command to continue" in r.stderr
    assert all(line in r.stderr for line in lines[10:])
    assert all(line not in r.stderr for line in lines[:10])
    assert log.read_text().splitlines()[-30:] == lines


def test_failure_redacts_secret_lines_before_writing_or_showing_log(e):
    sensitive = {
        "Authorization: Bearer fixture-bearer": "fixture-bearer",
        "token=fixture-token": "fixture-token",
        "SECRET: fixture-secret": "fixture-secret",
        "PassWORD=fixture-password": "fixture-password",
        "API_KEY=fixture-key": "fixture-key",
        "Cloning https://fixture-user:fixture-credential@example.invalid/repo": "fixture-credential",
        "Unexpected value sk-fixture1234567890": "sk-fixture1234567890",
        "Unexpected value ghp_fixture12345678901234567890": "ghp_fixture12345678901234567890",
    }
    r = e.install(
        FAKE_CLONE_RC="2", FAKE_CLONE_OUTPUT="\n".join(sensitive),
        PION_AGENT_REPO="https://fixture-user:fixture-repo-credential@example.invalid/repo",
    )
    assert r.returncode == 1
    log = (e.root / "install.log").read_text()
    assert log.splitlines()[-len(sensitive):] == ["***"] * len(sensitive)
    assert r.stderr.count("***") == len(sensitive)
    for secret in (*sensitive.values(), "fixture-repo-credential"):
        assert secret not in log + out(r)


def test_log_lines_before_root_exists_are_kept(tmp_path):
    e = Env(tmp_path, uv=False)
    r = e.install(FAKE_CLONE_OUTPUT="clone-marker")
    assert r.returncode == 0, out(r)
    log = (e.root / "install.log").read_text()
    assert log.index("bootstrap-marker") < log.index("clone-marker")
    assert "bootstrap-marker" not in out(r)


def test_upgrade_path_logs_update_output(e):
    e.seed_checkout()
    e.seed_venv()
    log = e.root / "install.log"
    log.write_text("earlier-install\n")
    r = e.install()
    assert r.returncode == 0, out(r)
    assert log.read_text().startswith("earlier-install\n=== ")
    assert log.read_text().endswith("\nupdate-failure-reason\n")
    assert "update-failure-reason" not in out(r)


def test_unwritable_log_dir_gives_readable_error(e):
    e.root.mkdir(mode=0o500)
    if os.geteuid() == 0:
        # root can write to a read-only directory. Block the log path explicitly.
        (e.root / "install.log").mkdir()
    try:
        r = e.install(TMPDIR=str(e.tmp))
    finally:
        e.root.chmod(0o700)
    assert r.returncode == 1
    assert "Cannot write the install log" in r.stderr
    assert str(e.root / "install.log") in r.stderr
    (temporary_log,) = e.tmp.glob("pion-agent-install.*")
    assert str(temporary_log) in r.stderr


def test_upgrade_restores_missing_link(e):
    e.seed_checkout()
    e.seed_venv()
    r = e.install()
    assert r.returncode == 0, out(r)
    assert e.lines() == [f"{e.root}/venv/bin/pion-agent update --yes"]
    link = e.home / ".local" / "bin" / "pion-agent"
    assert os.readlink(link) == f"{e.root}/venv/bin/pion-agent"
    assert "is configured for new shell sessions" in r.stdout


def test_upgrade_failure_still_links(e):
    e.seed_checkout()
    e.seed_venv()
    r = e.install(FAKE_UPDATE_RC="3")
    assert r.returncode == 3
    assert (e.home / ".local" / "bin" / "pion-agent").is_symlink()


def test_existing_root_mode_is_kept(e):
    e.root.mkdir(mode=0o755)
    e.root.chmod(0o755)
    r = e.install()
    assert r.returncode == 0, out(r)
    assert stat.S_IMODE(e.root.stat().st_mode) == 0o755


def test_foreign_dir_is_refused(e):
    (e.root / "src").mkdir(parents=True)
    r = e.install()
    assert r.returncode == 1
    assert "is not a Git checkout" in r.stderr
    assert e.lines() == []


def test_existing_link_not_overwritten(e):
    link = e.home / ".local" / "bin" / "pion-agent"
    link.parent.mkdir(parents=True)
    link.write_text("mine")
    r = e.install()
    assert r.returncode == 0, out(r)
    assert link.read_text() == "mine" and not link.is_symlink()
    assert "was left in place" in out(r)


@pytest.mark.parametrize(
    ("shell", "config", "snippet"),
    [
        ("zsh", ".zshrc", 'export PATH="$HOME/.local/bin'),
        ("fish", ".config/fish/conf.d/pion-agent-path.fish", "fish_add_path --global --path"),
    ],
)
def test_configures_shell_path(e, shell, config, snippet):
    r = e.install(SHELL=f"/bin/{shell}")
    assert r.returncode == 0, out(r)
    assert snippet in (e.home / config).read_text()


def test_bash_path_survives_reinstall_and_early_return(e):
    bashrc = e.home / ".bashrc"
    profile = e.home / ".bash_profile"
    original = '[ -z "$PS1" ] && return\n# existing configuration\n'
    bashrc.write_text(original)
    profile.write_text("# existing login configuration\n")
    bashrc.chmod(0o640)
    r = e.install(SHELL="/bin/bash", PATH=f"{e.home}/.local/bin:{e.env['PATH']}")
    assert r.returncode == 0, out(r)
    configured = bashrc.read_text(), profile.read_text()
    assert configured[0].endswith(original)
    assert configured[1].startswith("# existing login configuration\n")
    assert stat.S_IMODE(bashrc.stat().st_mode) == 0o640

    r = e.install(SHELL="/bin/bash")
    assert r.returncode == 0, out(r)
    assert (bashrc.read_text(), profile.read_text()) == configured

    # Model sshd's non-interactive bashrc load explicitly, so the test
    # also works on Bash builds that disable the remote-shell heuristic.
    for startup in ('. "$HOME/.bashrc"', '. "$HOME/.bash_profile"'):
        r = subprocess.run(
            [BASH, "-c", f'{startup}; {startup}; command -v pion-agent; printf "%s\\n" "$PATH"'],
            env={**e.env, "SSH_CLIENT": "127.0.0.1 1234 22"},
            text=True,
            capture_output=True,
            check=True,
        )
        command, path = r.stdout.splitlines()
        assert command == str(e.home / ".local/bin/pion-agent")
        assert path.split(":").count(str(e.home / ".local/bin")) == 1


def test_no_setup_without_tty(e):
    r = e.install()
    assert r.returncode == 0, out(r)
    assert "Configuration is still pending" in out(r)
    assert not any(x.endswith(" setup") for x in e.lines())


def test_no_setup_env_skips(e):
    e.make_tty()
    r = e.install(PION_AGENT_NO_SETUP="1")
    assert r.returncode == 0, out(r)
    assert "Configuration is still pending" in out(r)
    assert not any(x.endswith(" setup") for x in e.lines())


def test_runs_setup_with_tty(e):
    e.make_tty().write_text("tty-marker\n")
    r = e.install()
    assert r.returncode == 0, out(r)
    assert e.lines()[-3:] == [
        f"{e.root}/venv/bin/pion-agent setup",
        "stdin:tty-marker",
        "lang:en",
    ]
    assert "Configuration is still pending" not in out(r)


def test_setup_failure_keeps_install_and_configures_path(e):
    e.make_tty()
    r = e.install(FAKE_SETUP_RC="130")
    assert r.returncode == 130
    assert (e.root / "venv" / "bin" / "python").exists()
    assert (e.home / ".local" / "bin" / "pion-agent").is_symlink()
    assert "Run pion-agent setup" in out(r)
    assert r.stdout.count("is configured for new shell sessions") == 1


def test_path_status_is_last_output_without_setup(e):
    r = e.install()
    assert r.returncode == 0, out(r)
    assert r.stdout.index("Configuration is still pending") < r.stdout.index("is configured for new shell sessions")
    assert r.stdout.count("is configured for new shell sessions") == 1


def test_install_dir_with_spaces(e):
    root = e.home / "My Tools" / "pion"
    r = e.install(PION_AGENT_INSTALL_DIR=str(root))
    assert r.returncode == 0, out(r)
    assert (root / "src" / ".git").is_dir()
    link = e.home / ".local" / "bin" / "pion-agent"
    assert os.readlink(link) == f"{root}/venv/bin/pion-agent"
    assert f"{root}/venv/bin/python -m pion_agent selfcheck" in e.lines()


def test_warns_about_other_install_on_path(e):
    other = e.tmp / "other"
    other.mkdir()
    _write_exe(other / "pion-agent", "#!/bin/bash\n")
    r = e.install(PATH=f"{e.env['PATH']}:{other}")
    assert r.returncode == 0, out(r)
    assert "both installations use the same profiles" in out(r)
    assert (e.root / "venv" / "bin" / "python").exists()


def test_install_state_ignores_unrelated_root_contents(e):
    # 默认 profile 的配置也在 ~/.pion-agent 下，不能因此判成 foreign
    e.root.mkdir()
    (e.root / "config.yaml").write_text("x")
    assert e.call(f'install_state "{e.root}"').stdout.strip() == "fresh"
    e.seed_checkout()
    assert e.call(f'install_state "{e.root}"').stdout.strip() == "partial"
    e.seed_venv()
    assert e.call(f'install_state "{e.root}"').stdout.strip() == "installed"


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck 未安装")
def test_shellcheck_clean():
    r = subprocess.run(
        ["shellcheck", "--shell=bash", str(INSTALL_SH)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stdout


def test_syntax_ok_under_bash():
    r = subprocess.run(
        [BASH, "-n", str(INSTALL_SH)], check=False, capture_output=True, text=True
    )
    assert r.returncode == 0, r.stderr


def run_tty(e: Env, *, redirect_stdout: bool = False, **extra: str) -> tuple[int, bytes]:
    master, slave = pty.openpty()
    attrs = termios.tcgetattr(slave)
    attrs[1] &= ~termios.ONLCR
    termios.tcsetattr(slave, termios.TCSANOW, attrs)
    with subprocess.Popen(
        [BASH, str(INSTALL_SH)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE if redirect_stdout else slave,
        stderr=slave,
        env={**e.env, "TERM": "xterm", "FAKE_CLONE_DELAY": "0.35", **extra},
        cwd=e.tmp,
    ) as process:
        os.close(slave)
        try:
            deadline = time.monotonic() + 30
            output = bytearray()
            while time.monotonic() < deadline:
                if not select.select([master], [], [], max(0, deadline - time.monotonic()))[0]:
                    break
                try:
                    chunk = os.read(master, 65536)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    break
                if not chunk:
                    break
                output.extend(chunk)
            stdout, _ = process.communicate(timeout=5)
            return process.returncode, bytes(output) + (stdout or b"")
        finally:
            os.close(master)
            if process.poll() is None:
                process.kill()


@pytest.mark.parametrize(("locale_env", "lang"), [
    ({"LANG": "zh_CN.UTF-8"}, "zh"),
    ({"LANG": "en_US.UTF-8"}, "en"),
    ({"LANG": "C"}, "en"),
    ({"LANG": "C", "PION_AGENT_LANG": "zh"}, "zh"),
    ({"LANG": "zh_CN.UTF-8", "PION_AGENT_LANG": "en"}, "en"),
    ({}, "en"),
    ({"LANG": "zh_CN.UTF-8", "LC_ALL": "en_US"}, "en"),
    ({"LANG": "ZH_CN.UTF-8", "LC_ALL": ""}, "zh"),
    ({"LANG": "en_US.UTF-8", "LC_MESSAGES": "zh_CN.UTF-8"}, "zh"),
])
def test_locale_detection(e, locale_env, lang):
    e.env.pop("LANG")
    r = e.install(**locale_env)
    assert r.returncode == 0, out(r)
    expected = "[1/6] 检查环境… 完成" if lang == "zh" else "[1/6] Checking environment... done"
    assert expected in r.stdout


def test_non_tty_output_is_plain(e):
    r = e.install(TERM="xterm", LANG="en_US.UTF-8")
    assert r.returncode == 0, out(r)
    steps = [line for line in r.stdout.splitlines() if re.match(r"\[\d/6\]", line)]
    assert len(steps) == 7
    assert steps[-2] == "[6/6] Configuration wizard..."
    assert all(line.endswith(" done") for line in steps[:5] + steps[-1:])
    assert "\r" not in out(r) and "\x1b" not in out(r)


def test_non_tty_failure_is_plain_and_shows_failed_step(e):
    r = e.install(TERM="xterm", FAKE_CLONE_RC="3", FAKE_CLONE_OUTPUT="\x1b[31mclone-error\x1b[0m\r")
    assert r.returncode == 1
    assert "[3/6] Getting source code... failed" in r.stderr
    assert "clone-error" in r.stderr
    assert "\r" not in out(r) and "\x1b" not in out(r)


def test_tty_progress_uses_carriage_return(e):
    rc, output = run_tty(e, LANG="en_US.UTF-8")
    assert rc == 0, output
    assert b"\r\x1b[K" in output
    assert re.search(rb"\[3/6\][^\n]* [0-9]+s\n\r\x1b\[K\[#####-----\] 3/6", output)
    assert b"[6/6] Configuration wizard...\n[##########] 6/6\n" in output
    assert b"\x1b[32m" in output
    assert "✓".encode() in output


@pytest.mark.parametrize("redirect_stdout", [False, True])
def test_tty_degrades_when_dumb_or_stdout_redirected(e, redirect_stdout):
    mode = {"TERM": "xterm" if redirect_stdout else "dumb"}
    rc, output = run_tty(e, redirect_stdout=redirect_stdout, **mode)
    assert rc == 0, output
    assert b"\r" not in output and b"\x1b" not in output
    assert b"[6/6] Configuration wizard... done" in output


def test_no_color_env(e):
    rc, output = run_tty(e, NO_COLOR="1", LANG="en_US.UTF-8")
    assert rc == 0, output
    assert b"\r\x1b[K" in output
    assert b"\x1b[3" not in output


def test_ascii_spinner_in_non_utf8_locale(e):
    rc, output = run_tty(e, LANG="C")
    assert rc == 0, output
    assert output.isascii()
    assert b"OK" in output
    assert re.search(rb"[|/\\-] \[3/6\].* [0-9]+s", output)


@pytest.mark.parametrize(("locale_name", "language"), [("C", "en"), ("zh_CN.UTF-8", "zh")])
def test_setup_receives_lang(e, locale_name, language):
    e.make_tty().write_text("fixture\n")
    r = e.install(LANG=locale_name, PION_AGENT_LANG="wrong")
    assert r.returncode == 0, out(r)
    assert e.lines()[-1] == f"lang:{language}"


def test_install_log_has_timestamped_header_for_each_run(e):
    assert e.install().returncode == 0
    assert e.install().returncode == 0
    headers = re.findall(
        r"^=== (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z) pion-agent install \(pid \d+\) ===$",
        (e.root / "install.log").read_text(),
        flags=re.MULTILINE,
    )
    assert len(headers) == 2
