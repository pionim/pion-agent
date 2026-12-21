import os
import shutil
import subprocess
import sys

import pytest

from pion_agent import gitio, selfupdate
from pion_agent.cli import main, update_cmd
from tests.fakes.git_repos import commit, git, make_repo


@pytest.fixture(autouse=True)
def isolated_environment(home, monkeypatch):
    monkeypatch.setenv("HOME", str(home.root))
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    monkeypatch.setenv("PION_AGENT_PROFILE", "default")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "maintenance.auto")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")
    home.config_file.write_text("browser:\n  executable_path: /missing/chromium\n")

    def forbid_pip():
        pytest.fail("命令测试不应运行真实的 pip")

    monkeypatch.setattr(selfupdate, "default_steps", forbid_pip)


@pytest.fixture(scope="module")
def repo_template(tmp_path_factory):
    directory = tmp_path_factory.mktemp("update-cli")
    source = make_repo(directory, {"tracked.txt": "old"})
    template = directory / "template"
    git(directory, "clone", "--", str(source), str(template))
    previous = git(template, "rev-parse", "HEAD")
    target = commit(source, {"tracked.txt": "new"}, "new version")
    return template, source, previous, target


@pytest.fixture
def installation(tmp_path, monkeypatch, repo_template):
    template, source, previous, target = repo_template
    root = shutil.copytree(template, tmp_path / "install")
    monkeypatch.setattr(selfupdate, "install_root", lambda: root)
    monkeypatch.setattr(update_cmd, "REPO_URL", str(source))
    return root, source, previous, target


def test_update_non_git_install(monkeypatch, capsys):
    monkeypatch.setattr(selfupdate, "install_root", lambda: None)
    assert main.main(["update"]) == 1
    assert "这种安装方式不支持自更新" in capsys.readouterr().err


def test_update_check_prints_commits(installation, home, capsys):
    root, _, previous, target = installation
    assert main.main(["update", "--check"]) == 0
    assert f"{target[:7]} new version" in capsys.readouterr().out
    assert git(root, "rev-parse", "HEAD") == previous
    assert not (home.root / "update.json").exists()


def test_update_declined(installation, home, monkeypatch, capsys):
    root, _, previous, target = installation
    prompts = []

    def decline(prompt):
        prompts.append(prompt)
        assert f"{target[:7]} new version" in capsys.readouterr().out
        return "n"

    monkeypatch.setattr("builtins.input", decline)
    assert main.main(["update"]) == 0
    assert len(prompts) == 1
    assert "已取消" in capsys.readouterr().out
    assert git(root, "rev-parse", "HEAD") == previous
    assert (root / "tracked.txt").read_text() == "old"
    assert not (home.root / "update.json").exists()


def test_update_failure_prints_rollback(installation, monkeypatch, capsys):
    root, _, previous, _ = installation

    def fail(_):
        raise RuntimeError("test import failed")

    monkeypatch.setattr(selfupdate, "default_steps", lambda: selfupdate.Steps(lambda _: None, fail))
    assert main.main(["update", "--yes"]) == 1
    captured = capsys.readouterr()
    assert "自检" in captured.err and "test import failed" in captured.err
    assert "已退回" in captured.err and previous[:7] in captured.err
    assert git(root, "rev-parse", "HEAD") == previous


def test_selfcheck_hidden(home, capsys):
    assert main.main(["--help"]) == 0
    assert "selfcheck" not in capsys.readouterr().out
    command = [sys.executable, "-m", "pion_agent", "selfcheck"]
    result = subprocess.run(command, check=False, capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    home.config_file.write_text("invalid: [")
    assert main.main(["selfcheck"]) == 1
    assert "config.yaml" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("state", "message"),
    [
        ("new", "有 1 个新提交，运行 pion-agent update"),
        ("latest", "已是最新"),
        ("failed", "检查更新失败"),
    ],
)
def test_doctor_check_update(state, message, installation, monkeypatch, capsys):
    root, source, _, _ = installation
    if state == "latest":
        current = shutil.copytree(source, root.parent / "current")
        monkeypatch.setattr(selfupdate, "install_root", lambda: current)
    elif state == "failed":
        monkeypatch.setattr(update_cmd, "REPO_URL", str(source / "missing"))
    ordinary_status = main.main(["doctor"])
    capsys.readouterr()
    assert main.main(["doctor", "--check-update"]) == ordinary_status
    output = capsys.readouterr().out
    assert sum(message in line for line in output.splitlines()) == 1


def test_doctor_without_flag_only_reads_local_head(installation, monkeypatch, capsys):
    _, _, previous, _ = installation
    run_git = gitio.run_git

    def local_head_only(args, **kwargs):
        assert args[-3:] == ["rev-parse", "--verify", "HEAD"]
        return run_git(args, **kwargs)

    monkeypatch.setattr(gitio, "run_git", local_head_only)
    assert main.main(["doctor"]) in (0, 1)
    output = capsys.readouterr().out
    assert previous[:7] in output
    assert "检查更新" not in output


def test_update_dirty_tree_does_not_fetch(installation, monkeypatch, capsys):
    root, _, previous, _ = installation
    (root / "tracked.txt").write_text("keep my edits")
    run_git = gitio.run_git

    def no_fetch(args, **kwargs):
        assert "fetch" not in args
        return run_git(args, **kwargs)

    monkeypatch.setattr(gitio, "run_git", no_fetch)
    assert main.main(["update", "--yes"]) == 1
    assert "改动" in capsys.readouterr().err
    assert git(root, "rev-parse", "HEAD") == previous
