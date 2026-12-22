import asyncio
import json
import sys
from contextlib import asynccontextmanager, closing
from pathlib import Path

import pytest
from fakes.model_server import FakeModelServer, reply, tool_calls
from fakes.subprocesses import (
    LOOPBACK_FENCE,
    RUN_PION,
    SUBPROCESS_TIMEOUT,
    subprocess_env,
)
from test_run import configure_model

from pion_agent.config import update_config
from pion_agent.kanban.boards import open_board
from pion_agent.lock import GatewayLock


@pytest.fixture
async def worker_case(home):
    async with FakeModelServer() as model:
        with closing(open_board(home)) as board:
            task, _ = board.create_task("worker task", created_by="owner", assignee="default")
            _, run = board.claim_ready(1)[0]
            yield home, model, board, task, run


@asynccontextmanager
async def launch(case, *, configure=True, stdout=asyncio.subprocess.PIPE, check_imports=False):
    home, model, board, task, run = case
    if configure:
        configure_model(home, model.base_url)
    script = RUN_PION
    if check_imports:
        forbidden = {"textual", "playwright", "mcp"}
        if not configure:
            forbidden.add("openai")
        script = LOOPBACK_FENCE + f"""
import runpy

try:
    runpy.run_module("pion_agent", run_name="__main__", alter_sys=True)
finally:
    unexpected = {forbidden!r} & sys.modules.keys()
    assert not unexpected, unexpected
"""
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", script, "--profile", home.profile, "kanban-worker",
        "--board", board.slug, "--task", str(task.id), "--run", str(run.id),
        cwd=home.root, env={**subprocess_env(), "PION_AGENT_HOME": str(home.base_root)},
        stdout=stdout, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        yield process
    finally:
        if process.returncode is None:
            process.kill()
            await process.communicate()


async def finish(process):
    output, _ = await asyncio.wait_for(process.communicate(), SUBPROCESS_TIMEOUT)
    return process.returncode, output.decode() if output is not None else ''


async def wait_for(condition):
    async with asyncio.timeout(SUBPROCESS_TIMEOUT):
        while not condition():
            await asyncio.sleep(0.01)


async def test_worker_completes_task(worker_case):
    home, model, board, task, _ = worker_case
    (home.root / "artifact.txt").write_text("delivery")
    model.script(tool_calls(
        ("kanban_complete", '{"summary":"delivered","artifacts":["artifact.txt"]}'),
        text="output test-model-secret",
    ))
    log = home.root / "worker.log"
    with log.open("wb") as stream:
        async with launch(worker_case, stdout=stream, check_imports=True) as process:
            code, _ = await finish(process)
    output = log.read_text()
    assert code == 0
    assert "output ***" in output and "test-model-secret" not in output
    result = board.get(task.id)
    assert result.status == "done" and result.result == "delivered"
    assert Path(result.artifacts[0]).read_text() == "delivery"
    assert len(model.requests) == 1


async def test_worker_requests_review(worker_case):
    _, model, board, task, _ = worker_case
    model.script(tool_calls(("kanban_request_review", '{"summary":"for review","reviewer":"default"}')))
    async with launch(worker_case) as process:
        assert (await finish(process))[0] == 0
    result = board.get(task.id)
    assert (result.status, result.result, result.reviewer) == ("review", "for review", "default")


async def test_review_run_requests_changes(worker_case):
    home, model, board, task, run = worker_case
    board.request_review(task.id, "implementation", run_id=run.id, reviewer="default")
    _, review = board.claim_reviews(1)[0]
    model.script(tool_calls(("kanban_request_changes", '{"reason":"fix this"}')))
    async with launch((home, model, board, task, review)) as process:
        assert (await finish(process))[0] == 0
    assert board.get(task.id).status == "ready"
    assert board.comments(task.id)[-1].body == "fix this"
    assert "implementation" in json.dumps(model.requests[0]["messages"])


async def test_worker_without_report_exits_zero_and_task_still_running(worker_case):
    _, model, board, task, _ = worker_case
    model.script(reply("unfinished"))
    async with launch(worker_case) as process:
        assert (await finish(process)) == (0, "unfinished\n")
    assert board.get(task.id).status == "running"


async def test_no_model_exits_78(worker_case):
    async with launch(worker_case, configure=False) as process:
        assert (await finish(process))[0] == 78


async def test_worker_avoids_ui_and_unused_sdks(worker_case):
    async with launch(worker_case, configure=False, check_imports=True) as process:
        code, output = await finish(process)
        assert code == 78, output
        assert "没有配置对话模型" in output


async def test_stale_run_exits_immediately(worker_case):
    _, model, board, task, run = worker_case
    board.release_run(run.id, "expired")
    async with launch(worker_case) as process:
        code, output = await finish(process)
    assert code == 0 and "运行" in output and not model.requests
    assert board.get(task.id).status == "ready"


async def test_sigterm_cancels_turn(worker_case):
    _, model, board, task, _ = worker_case
    model.script(hang_step)
    async with launch(worker_case) as process:
        await wait_for(lambda: model.requests)
        assert process.returncode is None
        process.terminate()
        assert (await finish(process))[0] == 0
    assert board.get(task.id).status == "running"


async def hang_step(request, payload):
    await asyncio.Future()


async def test_heartbeat_advances(worker_case):
    home, model, board, _, run = worker_case
    update_config(home, "kanban.heartbeat_timeout", 1)
    model.script(hang_step)
    async with launch(worker_case) as process:
        await wait_for(lambda: model.requests)
        heartbeat = board.get_run(run.id).heartbeat_at
        await wait_for(lambda: board.get_run(run.id).heartbeat_at > heartbeat)
        process.terminate()
        assert (await finish(process))[0] == 0


async def test_prompt_contains_parent_results_and_feedback(worker_case):
    _, model, board, task, _ = worker_case
    parent, _ = board.create_task("dependency", created_by="owner")
    board.complete(parent.id, "dependency result", actor="owner")
    board.link(parent.id, task.id, actor="owner")
    board.comment(task.id, "owner", "review feedback")
    model.script(reply("ok"))
    async with launch(worker_case) as process:
        assert (await finish(process))[0] == 0
    messages = json.dumps(model.requests[0]["messages"])
    assert "dependency result" in messages and "review feedback" in messages


async def test_worker_index_is_limited_by_subagent_list(worker_case):
    from test_skills import make_skill

    home, model, _, _, _ = worker_case
    update_config(home, "skills.subagent", ["a"])
    make_skill(home.skills_dir, "a")
    make_skill(home.skills_dir, "b")
    model.script(reply("ok"))
    async with launch(worker_case) as process:
        assert (await finish(process))[0] == 0
    prompt = model.requests[0]["messages"][0]["content"]
    assert "- a:" in prompt
    assert "- b:" not in prompt


async def test_worker_delegation_inherits_subagent_skill_grant(worker_case):
    from test_skills import make_skill

    home, model, board, task, _ = worker_case
    update_config(home, "skills.subagent", ["a"])
    for name in ("a", "b"):
        make_skill(home.skills_dir, name)
    model.script(
        tool_calls(("delegate_task", '{"goal":"检查技能授权"}')),
        tool_calls(("skill_view", '{"name":"b"}')),
        reply("清单外技能不可用"),
        tool_calls(("kanban_complete", '{"summary":"委派检查完成"}')),
    )
    async with launch(worker_case) as process:
        assert (await finish(process))[0] == 0
    parent, child, result, _ = model.requests
    for request in (parent, child):
        prompt = request["messages"][0]["content"]
        assert "- a:" in prompt and "- b:" not in prompt
    assert "delegated task" in child["messages"][0]["content"]
    error, = [json.loads(message["content"]) for message in result["messages"] if message["role"] == "tool"]
    assert error == {"error": "Unknown skill"}
    assert board.get(task.id).status == "done"


async def test_worker_does_not_take_gateway_lock(worker_case):
    home, model, _, _, _ = worker_case
    model.script(reply("lock independent"))
    lock = GatewayLock(home.lock_file)
    lock.acquire()
    try:
        async with launch(worker_case) as process:
            assert (await finish(process)) == (0, "lock independent\n")
    finally:
        lock.release()


async def test_worker_starts_mcp_before_first_turn(worker_case, monkeypatch):
    from fakes.mcp_server import http_server

    from pion_agent.kanban.worker import run

    home, model, board, task, current = worker_case
    monkeypatch.chdir(home.root)
    configure_model(home, model.base_url)
    echo = "mcp__fake__echo"
    model.script(tool_calls((echo, '{"text":"看板回显"}')), reply("完成"))
    async with http_server(handshake_delay=0.5) as (url, _):
        update_config(home, "mcp_servers", {"fake": {"url": url}})
        assert await run(home, board.slug, task.id, current.id) == 0
    assert echo in {tool["function"]["name"] for tool in model.requests[0]["tools"]}
    assert [m["content"] for m in model.requests[1]["messages"]
            if m["role"] == "tool"] == ["看板回显"]
