import json
import os
import shutil
import stat

import pytest

from pion_agent import selfupdate
from pion_agent.gitio import GitError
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


@pytest.fixture(scope="module")
def repo_template(tmp_path_factory):
    directory = tmp_path_factory.mktemp("selfupdate")
    source = make_repo(directory, {"tracked.txt": "old"})
    template = directory / "template"
    git(directory, "clone", "--", str(source), str(template))
    previous = git(template, "rev-parse", "HEAD")
    target = commit(source, {"tracked.txt": "new"}, "new version")
    return template, source, previous, target


@pytest.fixture
def checkout(tmp_path, repo_template):
    template, source, previous, target = repo_template
    root = shutil.copytree(template, tmp_path / "install with space")
    return root, source, previous, target


@pytest.fixture
def steps():
    calls = []
    return selfupdate.Steps(
        reinstall=lambda root: calls.append(("reinstall", root)),
        selfcheck=lambda root: calls.append(("selfcheck", root)),
    ), calls


def test_check_reports_new_commits(checkout):
    root, source, previous, target = checkout
    status = selfupdate.check(root, str(source))
    assert status == selfupdate.Status(previous, target, (f"{target[:7]} new version",))


def test_check_up_to_date(checkout, steps, tmp_path):
    _, source, _, target = checkout
    root = shutil.copytree(source, tmp_path / "current")
    callbacks, calls = steps
    state = tmp_path / "update.json"
    expected = selfupdate.Status(target, target, ())
    assert selfupdate.check(root, str(source)) == expected
    assert selfupdate.update(root, str(source), steps=callbacks, state_file=state) == (
        expected, True,
    )
    assert not state.exists()
    assert calls == []


def test_check_does_not_touch_worktree(checkout):
    root, source, previous, target = checkout
    tracked = root / "tracked.txt"
    tracked.write_text("my changes")
    assert selfupdate.check(root, str(source)).latest == target
    assert git(root, "rev-parse", "HEAD") == previous
    assert tracked.read_text() == "my changes"


def test_update_fast_forwards_and_runs_steps(checkout, tmp_path):
    root, source, previous, target = checkout
    state = tmp_path / "update.json"
    calls = []

    def reinstall(path):
        record = json.loads(state.read_text())
        assert record["previous"] == previous
        assert record["target"] == target
        assert record["time"]
        calls.append(("reinstall", path, (path / "tracked.txt").read_text()))

    def selfcheck(path):
        calls.append(("selfcheck", path, (path / "tracked.txt").read_text()))

    status, success = selfupdate.update(
        root, str(source), steps=selfupdate.Steps(reinstall, selfcheck), state_file=state,
    )
    assert status.latest == target
    assert success is True
    assert git(root, "rev-parse", "HEAD") == target
    assert calls == [("reinstall", root, "new"), ("selfcheck", root, "new")]


def _assert_blocked(root, source, steps, state, message):
    callbacks, calls = steps
    before = git(root, "rev-parse", "HEAD")
    index = git(root, "status", "--porcelain")
    tracked = (root / "tracked.txt").read_bytes()
    with pytest.raises(selfupdate.UpdateBlocked, match=message):
        selfupdate.update(root, str(source), steps=callbacks, state_file=state)
    assert git(root, "rev-parse", "HEAD") == before
    assert git(root, "status", "--porcelain") == index
    assert (root / "tracked.txt").read_bytes() == tracked
    assert not state.exists()
    assert calls == []


def test_blocked_by_dirty_tree(checkout, steps, tmp_path):
    root, source, _, _ = checkout
    (root / "tracked.txt").write_text("edited")
    _assert_blocked(root, source, steps, tmp_path / "update.json", "改动")


def test_untracked_files_do_not_block(checkout, steps, tmp_path):
    root, source, previous, target = checkout
    callbacks, calls = steps
    tracked = root / "tracked.txt"
    untracked = root / "notes.txt"
    untracked.write_text("keep")
    state = tmp_path / "update.json"
    status, success = selfupdate.update(root, str(source), steps=callbacks, state_file=state)
    assert success is True
    assert status.current == previous
    assert git(root, "rev-parse", "HEAD") == target
    assert tracked.read_text() == "new"
    assert untracked.read_text() == "keep"
    assert calls == [("reinstall", root), ("selfcheck", root)]


def test_blocked_off_main(checkout, steps, tmp_path):
    root, source, _, _ = checkout
    git(root, "switch", "-c", "local")
    _assert_blocked(root, source, steps, tmp_path / "update.json", "main")
    assert git(root, "branch", "--show-current") == "local"


def test_blocked_by_local_commits(checkout, steps, tmp_path):
    root, source, _, _ = checkout
    commit(root, {"tracked.txt": "local"}, "local commit")
    _assert_blocked(root, source, steps, tmp_path / "update.json", "本地有额外的提交")


def test_blocked_when_not_a_checkout(checkout, steps, tmp_path):
    clone, source, previous, _ = checkout
    root = clone / "nested"
    root.mkdir()
    (root / "tracked.txt").write_text("outside install")
    callbacks, calls = steps
    state = tmp_path / "update.json"
    with pytest.raises(selfupdate.UpdateBlocked, match="Git"):
        selfupdate.update(root, str(source), steps=callbacks, state_file=state)
    assert git(clone, "rev-parse", "HEAD") == previous
    assert list(root.iterdir()) == [root / "tracked.txt"]
    assert (root / "tracked.txt").read_text() == "outside install"
    assert (clone / "tracked.txt").read_text() == "old"
    assert not state.exists()
    assert calls == []


def _assert_failed_update(checkout, state, failing_step):
    root, source, previous, target = checkout
    calls = []

    def run(step, path):
        head = git(path, "rev-parse", "HEAD")
        calls.append((step, head))
        if head == target and step == failing_step:
            raise RuntimeError("dependency or import failed")

    callbacks = selfupdate.Steps(
        lambda path: run("reinstall", path), lambda path: run("selfcheck", path),
    )
    status, success = selfupdate.update(root, str(source), steps=callbacks, state_file=state)
    assert status.latest == target
    assert success is False
    assert git(root, "rev-parse", "HEAD") == previous
    assert (root / "tracked.txt").read_text() == "old"
    expected = [("reinstall", target)]
    if failing_step == "selfcheck":
        expected.append(("selfcheck", target))
    assert calls == [*expected, ("reinstall", previous)]
    reason = json.loads(state.read_text())["failure"]
    assert "dependency or import failed" in reason
    assert ("重装" if failing_step == "reinstall" else "自检") in reason


def test_reinstall_failure_rolls_back(checkout, tmp_path):
    _assert_failed_update(checkout, tmp_path / "update.json", "reinstall")


def test_selfcheck_failure_rolls_back(checkout, tmp_path):
    _assert_failed_update(checkout, tmp_path / "update.json", "selfcheck")


def test_fetch_needing_credentials_fails_fast(checkout, tmp_path, monkeypatch):
    root, source, previous, _ = checkout

    fake = tmp_path / "git"
    fake.write_text(
        "#!/bin/sh\n"
        'while [ "$1" = "-c" ]; do shift 2; done\n'
        'case "$1 $2" in\n'
        '  "rev-parse --is-inside-work-tree") printf "true\\n\\n";;\n'
        f'  "rev-parse --verify") printf "%s\\n" "{previous}";;\n'
        '  "fetch --")\n'
        '    if [ "$GIT_TERMINAL_PROMPT" != 0 ]; then\n'
        '      echo "interactive prompt enabled" >&2\n'
        '      exit 2\n'
        '    fi\n'
        '    echo "credentials required" >&2\n'
        '    exit 1;;\n'
        '  *) exit 3;;\n'
        'esac\n',
    )
    fake.chmod(0o700)
    with monkeypatch.context() as patched:
        patched.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
        patched.setenv("GIT_TERMINAL_PROMPT", "1")
        with pytest.raises(GitError, match="^credentials required$"):
            selfupdate.check(root, str(source))
    assert git(root, "rev-parse", "HEAD") == previous


def test_rollback_command_path(checkout, steps, tmp_path):
    root, source, previous, _ = checkout
    callbacks, calls = steps
    state = tmp_path / "update.json"
    selfupdate.update(root, str(source), steps=callbacks, state_file=state)
    assert selfupdate.rollback(root, steps=callbacks, state_file=state) == previous
    assert git(root, "rev-parse", "HEAD") == previous
    assert (root / "tracked.txt").read_text() == "old"
    assert calls == [("reinstall", root), ("selfcheck", root), ("reinstall", root)]


def test_rollback_requires_clean_tree(checkout, steps, tmp_path):
    _, source, previous, target = checkout
    root = shutil.copytree(source, tmp_path / "updated-install")
    callbacks, calls = steps
    state = tmp_path / "update.json"
    state.write_text(json.dumps({"previous": previous, "target": target, "time": "2026-12-14"}))
    (root / "tracked.txt").write_text("keep my edits")
    with pytest.raises(selfupdate.UpdateBlocked, match="改动"):
        selfupdate.rollback(root, steps=callbacks, state_file=state)
    assert git(root, "rev-parse", "HEAD") == target
    assert (root / "tracked.txt").read_text() == "keep my edits"
    assert calls == []


def test_state_file_mode(checkout, steps, tmp_path):
    root, source, _, _ = checkout
    callbacks, _ = steps
    state = tmp_path / "private" / "update.json"
    selfupdate.update(root, str(source), steps=callbacks, state_file=state)
    assert stat.S_IMODE(state.stat().st_mode) == 0o600
    assert stat.S_IMODE(state.parent.stat().st_mode) == 0o700


def test_repo_url_is_official_github_address():
    from pion_agent import REPO_URL

    assert REPO_URL == "https://github.com/pionim/pion-agent.git"
