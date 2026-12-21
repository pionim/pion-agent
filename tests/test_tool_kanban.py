import asyncio
import json
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from pion_agent.agent import TurnContext
from pion_agent.config import load_config
from pion_agent.identity import Role
from pion_agent.kanban.boards import open_board
from pion_agent.paths import Home
from pion_agent.tools import build_registry
from pion_agent.tools.registry import ToolContext, toolsets_for_turn


@pytest.fixture
def setup(tmp_path):
    home = Home(tmp_path, "default")
    with closing(open_board(home)) as board:
        task, _ = board.create_task("parent", created_by="owner", assignee="default")
        _, run = board.claim_ready(1)[0]
        yield home, board, task.id, run.id


def context(setup, mode="chat", role=Role.OWNER, kind="dm", run_kind="work"):
    home, board, task, run = setup
    services = {"kanban_run": {
        "board": board, "task_id": task, "run_id": run, "kind": run_kind, "workspace": home.root,
    }} if mode == "kanban" else {}
    turn = TurnContext("test", "local", "origin", role, "owner", chat_kind=kind, mode=mode)
    return ToolContext(turn, 1, home, load_config(home), {}, asyncio.Event(), services)


def schemas(ctx):
    registry = build_registry()
    return {
        entry["function"]["name"] for entry in registry.schemas(
            ctx, toolsets_for_turn(ctx.turn, ctx.config, registry),
        )
    }


async def call(ctx, name, **args):
    registry = build_registry()
    result = await registry.dispatch(
        f"kanban_{name}", json.dumps(args), ctx, toolsets_for_turn(ctx.turn, ctx.config, registry),
    )
    return json.loads(result)


def test_unavailable_for_restricted_group_cron_delegate(setup):
    for ctx in (
        context(setup, role=Role.RESTRICTED), context(setup, kind="group"),
        context(setup, "cron"), context(setup, "delegate"),
    ):
        ctx.config = replace(ctx.config, restricted_toolsets=("kanban",))
        assert not any(name.startswith("kanban_") for name in schemas(ctx))


async def test_owner_chat_create_subscribes_origin(setup):
    result = await call(context(setup), "create", title="child", assignee="default")
    sub, = setup[1].subscriptions(task_id=result["id"])
    assert (sub.profile, sub.channel, sub.chat_id, sub.mode) == (
        "default", "local", "origin", "notify",
    )


async def test_create_rejects_unknown_assignee(setup):
    result = await call(context(setup), "create", title="child", assignee="missing")
    assert "missing" in result["error"] and "default" in result["error"]
    assert len(setup[1].list()) == 1


async def test_worker_create_inherits_parent_and_subscription(setup):
    _, board, task, _ = setup
    board.subscribe(task, "default", "telegram", "123", "both")
    result = await call(context(setup, "kanban"), "create", title="child")
    assert [parent.id for parent in board.parents(result["id"])] == [task]
    sub, = board.subscriptions(task_id=result["id"])
    assert (sub.channel, sub.chat_id, sub.mode) == ("telegram", "123", "both")


async def test_show_includes_parents_comments_runs(setup):
    _, board, task, run = setup
    parent, _ = board.create_task("dependency", created_by="owner")
    board.complete(parent.id, "result", actor="owner")
    board.link(parent.id, task, actor="owner")
    board.comment(task, "owner", "feedback")
    runs = [run]
    for _ in range(5):
        board.release_run(runs[-1], "retry")
        _, next_run = board.claim_ready(1)[0]
        runs.append(next_run.id)
    result = await call(context(setup), "show", task_id=task)
    assert result["parents"][0]["result"] == "result"
    assert result["comments"][0]["body"] == "feedback"
    assert [item["id"] for item in result["runs"]] == runs[-5:]


def test_worker_only_tools_hidden_in_chat(setup):
    names = schemas(context(setup))
    assert "kanban_show" in names
    assert not names & {"kanban_complete", "kanban_block", "kanban_request_review",
                        "kanban_request_changes"}


def test_chat_only_tools_hidden_in_worker(setup):
    names = schemas(context(setup, "kanban"))
    assert "kanban_complete" in names
    assert not names & {"kanban_assign", "kanban_unblock"}


def test_request_changes_only_in_review_run(setup):
    assert "kanban_request_changes" not in schemas(context(setup, "kanban"))
    review = schemas(context(setup, "kanban", run_kind="review"))
    assert "kanban_request_changes" in review
    assert "kanban_request_review" not in review


async def test_complete_saves_artifacts(setup):
    home, board, task, _ = setup
    source = home.root / "result.txt"
    source.write_text("delivery")
    result = await call(context(setup, "kanban"), "complete", summary="done", artifacts=[source.name])
    assert result["final"]
    saved, = board.get(task).artifacts
    assert Path(saved) != source and Path(saved).read_text() == "delivery"


async def test_complete_bad_artifact_keeps_running(setup):
    ctx = context(setup, "kanban")
    result = await call(ctx, "complete", summary="done", artifacts=["missing"])
    assert "error" in result and not ctx.cancel.is_set()
    assert setup[1].get(setup[2]).status == "running"


@pytest.mark.parametrize(("tool", "args", "state"), [
    ("complete", {"summary": "done"}, "done"),
    ("block", {"reason": "blocked"}, "blocked"),
    ("request_review", {"summary": "ready"}, "review"),
    ("request_changes", {"reason": "fix"}, "ready"),
])
async def test_report_tools_mark_final(setup, tool, args, state):
    home, board, task, run = setup
    kind = "work"
    if tool == "request_changes":
        board.request_review(task, "ready", run_id=run, reviewer="default")
        _, review = board.claim_reviews(1)[0]
        setup = home, board, task, review.id
        kind = "review"
    ctx = context(setup, "kanban", run_kind=kind)
    assert (await call(ctx, tool, **args))["final"] is True
    assert ctx.cancel.is_set() and board.get(task).status == state


async def test_stale_run_returns_error(setup):
    _, board, task, run = setup
    board.release_run(run, "expired")
    ctx = context(setup, "kanban")
    result = await call(ctx, "complete", summary="late")
    assert "error" in result and result["final"] and ctx.cancel.is_set()
    assert board.get(task).status == "ready"


def test_mode_kanban_excludes_clarify_messaging_cron(setup):
    ctx = context(setup, "kanban")
    allowed = toolsets_for_turn(ctx.turn, ctx.config, build_registry())
    assert not allowed & {"clarify", "messaging", "cron"}
