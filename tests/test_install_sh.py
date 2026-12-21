"""install.sh 的测试：全部使用假的 uv/curl/git/uname，不联网、不碰真实 HOME 和终端。"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

import pion_agent

INSTALL_SH = Path(__file__).resolve().parent.parent / "install.sh"
# macOS 上 /bin/bash 是 3.2，测试要在它下面跑。
BASH = "/bin/bash" if os.path.exists("/bin/bash") else (shutil.which("bash") or "bash")
REPO = "file:///fake/repo.git"
TOOLS = ("mkdir", "ln", "readlink", "env", "sh", "cp", "chmod", "cat", "rm", "ls")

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
  setup) IFS= read -r line; echo "stdin:$line" >> "$PION_TEST_LOG"; exit "${FAKE_SETUP_RC:-0}" ;;
esac
INNER
  chmod +x "$venv/bin/python" "$venv/bin/pion-agent"
fi
"""

GIT_STUB = """#!/bin/bash
echo "git $*" >> "$PION_TEST_LOG"
if [ "$1" = clone ]; then
  mkdir -p "${@: -1}/.git"
fi
"""

CURL_STUB = """#!/bin/bash
echo "curl $*" >> "$PION_TEST_LOG"
cat <<'INNER'
echo "installer UV_NO_MODIFY_PATH=$UV_NO_MODIFY_PATH" >> "$PION_TEST_LOG"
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
    assert "只支持 macOS 和 Linux" in r.stderr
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
    assert "不是 Git 检出" not in out(r)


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
    assert "PION_AGENT_INSTALL_DIR 必须是绝对路径" in r.stderr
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


def test_upgrade_restores_missing_link(e):
    e.seed_checkout()
    e.seed_venv()
    r = e.install()
    assert r.returncode == 0, out(r)
    assert e.lines() == [f"{e.root}/venv/bin/pion-agent update --yes"]
    link = e.home / ".local" / "bin" / "pion-agent"
    assert os.readlink(link) == f"{e.root}/venv/bin/pion-agent"
    assert "不在 PATH 中" in r.stdout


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
    assert "不是 Git 检出" in r.stderr
    assert e.lines() == []


def test_existing_link_not_overwritten(e):
    link = e.home / ".local" / "bin" / "pion-agent"
    link.parent.mkdir(parents=True)
    link.write_text("mine")
    r = e.install()
    assert r.returncode == 0, out(r)
    assert link.read_text() == "mine" and not link.is_symlink()
    assert "没有覆盖" in out(r)


def test_path_hint_when_bindir_not_on_path(e):
    r = e.install(SHELL="/bin/zsh")
    assert 'export PATH="$HOME/.local/bin:$PATH"' in out(r)
    assert "~/.zshrc" in out(r)
    r = e.call('path_hint "$HOME/.local/bin"', SHELL="/usr/bin/fish")
    assert "fish_add_path ~/.local/bin" in out(r)


def test_no_path_hint_when_bindir_on_path(e):
    r = e.install(PATH=f"{e.home}/.local/bin:{e.env['PATH']}")
    assert r.returncode == 0, out(r)
    assert "export PATH" not in out(r)


def test_no_setup_without_tty(e):
    r = e.install()
    assert r.returncode == 0, out(r)
    assert "尚未配置" in out(r)
    assert not any(x.endswith(" setup") for x in e.lines())


def test_no_setup_env_skips(e):
    e.make_tty()
    r = e.install(PION_AGENT_NO_SETUP="1")
    assert r.returncode == 0, out(r)
    assert "尚未配置" in out(r)
    assert not any(x.endswith(" setup") for x in e.lines())


def test_runs_setup_with_tty(e):
    e.make_tty().write_text("tty-marker\n")
    r = e.install()
    assert r.returncode == 0, out(r)
    assert e.lines()[-2:] == [
        f"{e.root}/venv/bin/pion-agent setup",
        "stdin:tty-marker",
    ]
    assert "尚未配置" not in out(r)


def test_setup_failure_keeps_install_and_hints(e):
    e.make_tty()
    r = e.install(FAKE_SETUP_RC="130")
    assert r.returncode == 130
    assert (e.root / "venv" / "bin" / "python").exists()
    assert (e.home / ".local" / "bin" / "pion-agent").is_symlink()
    assert "请运行 pion-agent setup" in out(r)
    assert r.stdout.rstrip().endswith("export PATH=\"$HOME/.local/bin:$PATH\"    # 写入 ~/.bashrc")
    assert r.stdout.count("不在 PATH 中") == 1


def test_path_hint_is_last_output_without_setup(e):
    r = e.install()
    assert r.returncode == 0, out(r)
    assert r.stdout.index("尚未配置") < r.stdout.index("不在 PATH 中")
    assert r.stdout.count("不在 PATH 中") == 1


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
    assert "共用同一套 profile" in out(r)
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
