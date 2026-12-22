import asyncio
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import ExitStack, closing

import pytest
from fakes.model_server import FakeModelServer, reply
from test_run import configure_model

from pion_agent import selfupdate
from pion_agent.agent import TurnContext
from pion_agent.cli import update_cmd
from pion_agent.cli.main import build_runtime, main
from pion_agent.config import update_config
from pion_agent.console.transport import SocketBackend
from pion_agent.identity import Role
from pion_agent.lock import GatewayLock
from pion_agent.paths import resolve_home
from pion_agent.service import service_spec
from pion_agent.tools.files import _ProtectedPaths
from pion_agent.tools.registry import ToolContext, toolsets_for
from tests.fakes.git_repos import commit, git, make_repo, skill_md


@pytest.fixture(autouse=True)
def local_environment(home, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    monkeypatch.setenv("PION_AGENT_PROFILE", "default")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "maintenance.auto")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")


async def test_install_skill_from_git_source(home, tmp_path, capsys):
    first = "alpha/SKILL.md"
    original = skill_md("alpha", "skill-search") + "第一版\n"
    source = make_repo(tmp_path, {first: original, "beta/SKILL.md": skill_md("beta", "其他")})
    update_config(home, "skills.sources", [])
    assert main(["skills", "sources", "add", source.as_uri(), "--name", "local"]) == 0
    assert main(["skills", "search", "skill-search"]) == 0
    result = capsys.readouterr().out
    assert "alpha  skill-search" in result and "beta" not in result
    assert main(["skills", "install", "source:local", "--path", "alpha", "--yes"]) == 0
    installed = home.skills_dir / first
    assert installed.read_text() == original

    runtime = build_runtime(home)
    try:
        turn = TurnContext("local:dm:local", "local", "local", Role.OWNER, "主人")
        ctx = ToolContext(turn, 1, home, runtime.config, runtime.secrets,
                          asyncio.Event(), runtime._services)
        allowed = toolsets_for(Role.OWNER, runtime.config, runtime.registry)
        result = json.loads(await runtime.registry.dispatch("skills_list", "{}", ctx, allowed))
        assert [skill["name"] for skill in result["skills"]] == ["alpha"]
    finally:
        await runtime.aclose()
        runtime.store.close()

    latest = original.replace("第一版", "第二版")
    target = commit(source, {first: latest}, "new skill")
    assert main(["skills", "update", "--yes"]) == 0
    assert installed.read_text() == latest
    assert json.loads((home.skills_dir / ".installed.json").read_text())["alpha"]["commit"] == target

    from pion_agent.cli.doctor_cmd import _diagnose

    update_config(home, "browser.executable_path", "/missing/chromium")
    _, lines = await _diagnose(home)
    assert "已从市场安装 1 个" in lines


async def _wait_for_gateway(process):
    async with asyncio.timeout(5):
        output = b""
        while "网关已启动".encode() not in output:
            line = await process.stdout.readline()
            assert line, output.decode()
            output += line


async def _ask_console(home, question):
    backend = SocketBackend(home.console_socket)
    events = []

    async def receive(event):
        if event["event"] == "text":
            events.append(event["delta"])

    try:
        async with asyncio.timeout(3):
            await backend.connect(receive)
            assert await backend.request("send", text=question) == {}
            while (await backend.request("status"))["busy"]:
                await asyncio.sleep(0.01)
            return "".join(events)
    finally:
        await backend.close()


@pytest.fixture
def short_socket_dir(monkeypatch):
    # 两个 profile 的套接字使用私有短路径，避免落入公共的回退目录。
    with (
        tempfile.TemporaryDirectory(prefix="pion-e2e-", dir="/tmp") as directory,
        monkeypatch.context() as patch,
    ):
        patch.setattr(tempfile, "tempdir", directory)
        patch.setenv("TMPDIR", directory)
        yield


@pytest.mark.usefixtures("short_socket_dir")
async def test_two_profiles_run_in_parallel(capsys):
    names = ["east", "west"]
    for name in names:
        assert main(["profile", "create", name]) == 0
    profiles = [resolve_home(name) for name in names]
    processes = []
    questions = ["东边的问题", "西边的问题"]
    answers = ["东边的回答", "西边的回答"]
    async with FakeModelServer() as east, FakeModelServer() as west:
        try:
            for profile, model, answer in zip(profiles, (east, west), answers, strict=True):
                configure_model(profile, model.base_url)
                model.script(reply(answer))
                # 由内核分配两个独立的回环监听端口，对话只经控制台。
                update_config(profile, "channels.api", {"enabled": True, "port": 0})
                processes.append(await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "pion_agent", "--profile", profile.profile, "run",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                ))
            await asyncio.gather(*(_wait_for_gateway(process) for process in processes))
            assert await asyncio.gather(*(
                _ask_console(profile, question)
                for profile, question in zip(profiles, questions, strict=True)
            )) == answers

            capsys.readouterr()
            assert main(["profile", "list"]) == 0
            listing = capsys.readouterr().out.splitlines()
            for profile, process in zip(profiles, processes, strict=True):
                row, = [line for line in listing if line.startswith(f"{profile.profile}  ")]
                assert f"运行中（进程号 {process.pid}）" in row
                assert main(["profile", "delete", profile.profile, "--yes"]) == 1
                assert "网关正在运行" in capsys.readouterr().err

            for process in processes:
                process.send_signal(signal.SIGTERM)
            async with asyncio.timeout(5):
                assert await asyncio.gather(*(process.wait() for process in processes)) == [0, 0]
        finally:
            for process in processes:
                if process.returncode is None:
                    process.kill()
            await asyncio.gather(*(process.wait() for process in processes))

    for profile, question, answer in zip(profiles, questions, answers, strict=True):
        with closing(sqlite3.connect(f"{profile.state_db.as_uri()}?mode=ro", uri=True)) as db:
            (session_id, key), = db.execute("SELECT id, conversation_key FROM sessions")
            assert key == "local:dm:local"
            messages = [json.loads(body) for (body,) in db.execute(
                "SELECT message_json FROM messages WHERE session_id=? ORDER BY id", (session_id,),
            )]
            assert [(msg["role"], msg["content"]) for msg in messages] == [
                ("user", question), ("assistant", answer),
            ]

    unit = service_spec(profiles[0]).unit_path
    unit.parent.mkdir(parents=True)
    unit.write_text("已安装的测试服务")
    assert main(["profile", "delete", "east", "--yes"]) == 1
    assert "pion-agent --profile east service uninstall" in capsys.readouterr().err
    assert profiles[0].state_db.is_file()


@pytest.mark.parametrize("bad_selfcheck", [False, True])
def test_update_completes_once(home, tmp_path, monkeypatch, capsys, bad_selfcheck):
    source = make_repo(tmp_path, {
        "minimal/__init__.py": "READY = True\n",
        "selfcheck.py": "from minimal import READY\nassert READY, 'broken checkout'\n",
    })
    installed = tmp_path / "installed"
    git(tmp_path, "clone", "--", str(source), str(installed))
    previous = git(installed, "rev-parse", "HEAD")
    git(installed, "config", "user.name", "Test")
    git(installed, "config", "user.email", "test@example.invalid")
    target = commit(source, {"minimal/__init__.py": f"READY = {not bad_selfcheck}\n# new\n"},
                    "new version")
    monkeypatch.setattr(selfupdate, "install_root", lambda: installed)
    monkeypatch.setattr(update_cmd, "REPO_URL", str(source))
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    steps = selfupdate.Steps(
        reinstall=lambda _: None,
        selfcheck=lambda root: selfupdate._run_step(root, "自检脚本", ["selfcheck.py"], 3),
    )
    monkeypatch.setattr(selfupdate, "default_steps", lambda: steps)

    for name in ("active", "stopped"):
        assert main(["profile", "create", name]) == 0
    managed = resolve_home("stopped")
    unit = service_spec(managed).unit_path
    unit.parent.mkdir(parents=True)
    unit.write_text("已安装的测试服务")
    capsys.readouterr()

    lock = GatewayLock(resolve_home("active").lock_file)
    with ExitStack() as stack:
        lock.acquire()
        stack.callback(lock.release)
        assert main(["update", "--yes"]) == int(bad_selfcheck)
    output = capsys.readouterr()
    state = json.loads((home.base_root / "update.json").read_text())
    assert (state["previous"], state["target"]) == (previous, target)

    if bad_selfcheck:
        assert git(installed, "rev-parse", "HEAD") == previous
        assert "broken checkout" in state["failure"]
        assert "自检" in output.err and f"已退回到 {previous[:7]}" in output.err
        subprocess.run([sys.executable, "selfcheck.py"], cwd=installed, check=True, timeout=3)
    else:
        assert git(installed, "rev-parse", "HEAD") == target
        assert "failure" not in state
        assert f"已更新到 {target[:7]}" in output.out
        assert "正在运行网关的 profile：active" in output.out
        assert "pion-agent --profile stopped service restart" in output.out
        assert "pion-agent --profile active service restart" not in output.out


def test_service_units_and_update_state_are_guarded(home):
    assert main(["profile", "create", "worker"]) == 0
    worker = resolve_home("worker")
    assert _ProtectedPaths(worker).classify(home.base_root / "update.json") == "guarded"
    for platform in ("darwin", "linux"):
        for profile in (home, worker):
            unit = service_spec(profile, platform=platform).unit_path
            assert _ProtectedPaths(worker).classify(unit) == "guarded"
            assert _ProtectedPaths(worker).classify(unit.with_name("unrelated" + unit.suffix)) is None
        other = resolve_home("other-root", env={"PION_AGENT_HOME": str(home.root / "other")})
        unit = service_spec(other, platform=platform).unit_path
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text("另一个根目录安装的服务")
        alias = home.root / f"{platform}-alias"
        alias.symlink_to(unit)
        assert _ProtectedPaths(worker).classify(unit) == "guarded"
        assert _ProtectedPaths(worker).classify(alias) == "guarded"
