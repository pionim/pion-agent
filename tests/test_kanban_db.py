from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from functools import partial
from threading import Barrier

import pytest

from pion_agent.kanban.db import Board, KanbanError, StaleRun


@pytest.fixture
def board(tmp_path):
    with closing(Board(tmp_path / "board.db", "test")) as board:
        yield board


def create(board, **kwargs):
    return board.create_task("任务", created_by="owner", **kwargs)[0]


def claim(board):
    [(task, run)] = board.claim_ready(1)
    return task, run


def review(board, reviewer="reviewer"):
    create(board, assignee="worker")
    task, run = claim(board)
    return board.request_review(task.id, "待验收", run_id=run.id, reviewer=reviewer)


def race(path, operation, rounds=1):
    barrier = Barrier(2, timeout=5)

    def participant():
        with closing(Board(path, "test")) as connection:
            results = []
            for _ in range(rounds):
                barrier.wait()
                results.append(operation(connection))
            return results

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(participant) for _ in range(2)]
        first, second = (future.result(timeout=8) for future in futures)
    return list(zip(first, second, strict=True))


def test_create_initial_states(board):
    parent = create(board)
    assert parent.status == "ready"
    assert create(board, parents=[parent.id]).status == "todo"
    assert create(board, triage=True, parents=[parent.id]).status == "triage"
    board.complete(parent.id, "", actor="owner")
    assert create(board, parents=[parent.id]).status == "ready"


@pytest.mark.parametrize(("title", "kwargs"), [
    ("", {}), ("  ", {}), ("文" * 201, {}), ("任务", {"body": "文" * 20001}),
    ("任务", {"workspace": "other"}), ("任务", {"workspace": "dir:relative"}),
    ("任务", {"workspace": "worktree:relative"}), ("任务", {"parents": [999]}),
])
def test_create_validation(board, title, kwargs):
    with pytest.raises(KanbanError):
        board.create_task(title, created_by="owner", **kwargs)
    assert board.list() == []
    assert board.events() == []


@pytest.mark.parametrize("workspace", ["scratch", "dir:/test", "worktree:/test"])
def test_workspace_and_text_limits(board, workspace):
    title, body = "文" * 200, "文" * 20000
    task, created = board.create_task(title, body=body, created_by="owner", workspace=workspace)
    assert created and (task.title, task.body, task.workspace) == (title, body, workspace)


def test_idempotency_key_returns_existing(board):
    task = create(board, idempotency_key="same")
    assert board.create_task("新标题", created_by="other", idempotency_key="same") == (task, False)
    assert [event.kind for event in board.events()] == ["created"]
    board.archive(task.id, actor="owner")
    new, created = board.create_task("新标题", created_by="owner", idempotency_key="same")
    assert created and new.id != task.id
    assert create(board, idempotency_key="").id != create(board, idempotency_key="").id


def test_idempotency_race(tmp_path):
    path = tmp_path / "board.db"

    def insert(connection):
        return connection.create_task("任务", created_by="owner", idempotency_key="same")

    [((a, made_a), (b, made_b))] = race(path, insert)
    assert a == b and made_a != made_b
    with closing(Board(path, "test")) as board:
        assert board.list() == [a]
        assert [event.kind for event in board.events()] == ["created"]


def test_promote_when_parents_done(board):
    a, b = create(board), create(board)
    child = create(board, parents=[a.id, b.id])
    board.complete(a.id, "", actor="owner")
    assert board.promote_ready() == []
    board.complete(b.id, "", actor="owner")
    assert board.promote_ready() == [child.id]
    assert board.get(child.id).status == "ready"
    assert board.promote_ready() == []


def test_link_rejects_cycle_and_self(board):
    a, b, c = [create(board).id for _ in range(3)]
    board.link(a, b, actor="owner")
    board.link(b, c, actor="owner")
    baseline = board.events()
    for parent, child in [(a, a), (c, a), (999, a), (a, 999)]:
        with pytest.raises(KanbanError):
            board.link(parent, child, actor="owner")
    assert [task.id for task in board.parents(c)] == [b]
    assert [task.id for task in board.children(a)] == [b]
    assert board.parents(a) == []
    assert board.events() == baseline


def test_link_demotes_ready_child(board):
    parent, child = create(board), create(board)
    board.link(parent.id, child.id, actor="owner")
    assert board.get(child.id).status == "todo"
    assert [event.kind for event in board.events(task_id=child.id)] == ["created", "linked"]
    board.unlink(parent.id, child.id, actor="owner")
    assert board.parents(child.id) == []
    assert board.promote_ready() == [child.id]


def test_archived_parent_does_not_gate(board):
    parent = create(board)
    child = create(board, parents=[parent.id])
    board.archive(parent.id, actor="owner")
    assert board.promote_ready() == [child.id]
    assert board.get(child.id).status == "ready"


def test_claim_orders_by_priority_then_age(tmp_path):
    now = datetime(2026, 12, 14, 8, tzinfo=timezone(timedelta(hours=7)))
    with closing(Board(tmp_path / "board.db", "test", clock=lambda: now)) as board:
        low = create(board, assignee="a", priority=1)
        older = create(board, assignee="b", priority=2)
        now += timedelta(seconds=1)
        newer = create(board, assignee="c", priority=2)
        claims = board.claim_ready(2)
        assert [task.id for task, _ in claims] == [older.id, newer.id]
        assert [run.profile for _, run in claims] == ["b", "c"]
        assert claims[0][1].started_at == now
        assert claims[0][1].started_at.tzinfo is UTC
        assert board.get(low.id).status == "ready"


def test_claim_skips_unassigned(board):
    unassigned = create(board, priority=100)
    assigned = create(board, assignee="worker")
    task, run = claim(board)
    assert task.id == assigned.id
    assert task.current_run == run.id and run.kind == "work"
    assert board.get(unassigned.id).status == "ready"
    assert board.claim_ready(10) == []


def test_concurrent_claim_single_winner(tmp_path):
    path = tmp_path / "board.db"
    with closing(Board(path, "test")) as board:
        ids = [create(board, assignee="worker").id for _ in range(50)]
        # 两个线程每轮竞争同一个候选，下一轮开始前由获胜线程放入新候选。
        for task_id in ids[1:]:
            board.move(task_id, "triage", actor="owner")
        tasks = iter(ids[1:])

        def compete(connection):
            return connection.claim_ready(1)

        gate = Barrier(2, timeout=5)

        def round_claim(connection):
            result = compete(connection)
            gate.wait()
            if result:
                next_id = next(tasks, None)
                if next_id is not None:
                    connection.move(next_id, "ready", actor="owner")
            return result

        results = race(path, round_claim, rounds=50)
        for task_id, (left, right) in zip(ids, results, strict=True):
            assert len(left) + len(right) == 1
            [(task, run)] = left + right
            assert task.id == task_id
            assert board.runs(task_id) == [run]


def transition(board, task, kind, goal, operation):
    before = board.events(task_id=task.id)
    result = operation()
    updated = board.get(task.id)
    assert updated.status == goal
    assert [(event.kind, event.task_id) for event in board.events(after=before[-1].id)] == [
        (kind, task.id)
    ]
    return updated, result


def test_review_claim_and_complete(board):
    task = review(board)
    assert task.implementer == "worker" and task.reviewer == "reviewer"
    assert task.result == "待验收" and task.current_run is None
    assert board.runs(task.id)[0].status == "completed"
    task, claims = transition(board, task, "claimed", "review", lambda: board.claim_reviews(1))
    [(claimed, run)] = claims
    assert claimed == task and run.profile == "reviewer" and run.kind == "review"
    assert board.claim_reviews(1) == []
    transition(board, task, "completed", "done", lambda: board.complete(
        task.id, "通过", actor="reviewer", run_id=run.id, artifacts=["/result"],
    ))
    assert board.get(task.id).artifacts == ("/result",)
    assert board.get_run(run.id).summary == "通过"


def test_review_without_reviewer_is_not_claimed(board):
    task = review(board, None)
    assert board.claim_reviews(1) == []
    assert board.get(task.id) == task


def test_manual_approval_releases_active_review(board):
    task = review(board)
    [(_, run)] = board.claim_reviews(1)
    transition(board, task, "approved", "done", lambda: board.approve(task.id, actor="owner"))
    assert board.get_run(run.id).status == "released"
    with pytest.raises(StaleRun):
        board.heartbeat(run.id)


@pytest.mark.parametrize("source", ["ready", "blocked", "review", "running"])
def test_complete_from_allowed_states(board, source):
    run_id = None
    if source == "review":
        task = review(board)
    else:
        task = create(board, assignee="worker")
        if source == "blocked":
            task = board.block(task.id, "等待", actor="owner")
        elif source == "running":
            task, run = claim(board)
            run_id = run.id
    updated, _ = transition(board, task, "completed", "done", lambda: board.complete(
        task.id, "完成", actor="owner", run_id=run_id,
    ))
    assert updated.result == "完成" and updated.current_run is None


@pytest.mark.parametrize("source", ["ready", "todo", "review", "running"])
def test_block_from_allowed_states(board, source):
    if source == "review":
        task = review(board)
    elif source == "todo":
        parent = create(board)
        task = create(board, parents=[parent.id])
    else:
        task = create(board, assignee="worker")
        if source == "running":
            task, _ = claim(board)
    updated, _ = transition(board, task, "blocked", "blocked", lambda: board.block(
        task.id, "缺少信息", actor="owner", run_id=task.current_run,
    ))
    assert updated.block_reason == "缺少信息" and updated.current_run is None


def test_move_allowed_transitions(board):
    task = create(board, triage=True)
    for destination in ("todo", "triage", "ready", "triage", "ready"):
        task, _ = transition(board, task, "moved", destination, partial(board.move, task.id, destination, actor="owner"))
    task = board.complete(task.id, "", actor="owner")
    task, _ = transition(board, task, "moved", "ready", lambda: board.move(
        task.id, "ready", actor="owner",
    ))
    task = board.archive(task.id, actor="owner")
    transition(board, task, "moved", "todo", lambda: board.move(task.id, "todo", actor="owner"))


@pytest.mark.parametrize("action", [
    "complete", "block", "unblock", "approve", "request_review",
    "request_changes", "move", "fail_run", "release_run", "heartbeat", "run_started",
])
def test_invalid_transition_leaves_state_unchanged(board, action):
    task = create(board, assignee="worker", triage=True)
    before = board.events()
    operations = {
        "complete": lambda: board.complete(task.id, "", actor="owner"),
        "block": lambda: board.block(task.id, "原因", actor="owner"),
        "unblock": lambda: board.unblock(task.id, actor="owner"),
        "approve": lambda: board.approve(task.id, actor="owner"),
        "request_review": lambda: board.request_review(task.id, "", run_id=999, reviewer=None),
        "request_changes": lambda: board.request_changes(task.id, "原因", actor="owner"),
        "move": lambda: board.move(task.id, "running", actor="owner"),
        "fail_run": lambda: board.fail_run(999, "crashed", "", failure_limit=3),
        "release_run": lambda: board.release_run(999, ""),
        "heartbeat": lambda: board.heartbeat(999),
        "run_started": lambda: board.run_started(999, 100),
    }
    with pytest.raises(KanbanError):
        operations[action]()
    assert board.get(task.id) == task and board.events() == before
    assert board.claim_ready(1) == board.claim_reviews(1) == []
    assert board.promote_ready() == []


def test_stale_run_reports_rejected(board):
    task = create(board, assignee="worker")
    _, old = claim(board)
    board.fail_run(old.id, "crashed", "异常退出", failure_limit=3)
    for _ in range(2):
        baseline = board.get(task.id), board.events(), board.runs(task.id)
        for report in (
            lambda: board.complete(task.id, "", actor="worker", run_id=old.id),
            lambda: board.request_review(task.id, "", run_id=old.id, reviewer=None),
            lambda: board.block(task.id, "原因", actor="worker", run_id=old.id),
            lambda: board.request_changes(task.id, "原因", actor="worker", run_id=old.id),
            lambda: board.heartbeat(old.id),
        ):
            with pytest.raises(StaleRun):
                report()
            assert (board.get(task.id), board.events(), board.runs(task.id)) == baseline
        if baseline[0].status == "ready":
            claim(board)


def test_fail_run_counts_and_gives_up(board):
    create(board, assignee="worker")
    for number, outcome in enumerate(("crashed", "timed_out", "violation", "spawn_failed"), 1):
        task, run = claim(board)
        last = number == 4
        task, _ = transition(
            board, task, "gave_up" if last else outcome, "blocked" if last else "ready",
            partial(board.fail_run, run.id, outcome, "原因", failure_limit=4),
        )
        assert task.failures == number and task.current_run is None
        assert board.get_run(run.id).status == outcome
    assert "原因" in task.block_reason
    assert board.claim_ready(1) == []


def test_complete_resets_failures(board):
    create(board, assignee="worker")
    _, run = claim(board)
    assert board.fail_run(run.id, "crashed", "原因", failure_limit=2).failures == 1
    task, run = claim(board)
    assert board.complete(task.id, "完成", actor="worker", run_id=run.id).failures == 0


@pytest.mark.parametrize("waiting", [False, True])
def test_unblock_resets_failures(board, waiting):
    create(board, assignee="worker")
    task, run = claim(board)
    task = board.fail_run(run.id, "crashed", "原因", failure_limit=1)
    if waiting:
        board.link(create(board).id, task.id, actor="owner")
    updated, _ = transition(
        board, task, "unblocked", "todo" if waiting else "ready",
        lambda: board.unblock(task.id, actor="owner"),
    )
    assert updated.failures == 0 and updated.block_reason is None


def test_review_run_failure_keeps_review(board):
    task = review(board)
    for number in (1, 2):
        [(_, run)] = board.claim_reviews(1)
        task = board.fail_run(run.id, "timed_out", "超时", failure_limit=2)
        assert task.status == ("review" if number == 1 else "blocked")
        assert task.failures == number and task.current_run is None
    assert board.claim_reviews(1) == []


@pytest.mark.parametrize("waiting", [False, True])
def test_request_changes_restores_implementer(board, waiting):
    task = review(board)
    board.assign(task.id, "other", actor="owner")
    if waiting:
        board.link(create(board).id, task.id, actor="owner")
    [(_, failed)] = board.claim_reviews(1)
    board.fail_run(failed.id, "crashed", "原因", failure_limit=2)
    [(_, run)] = board.claim_reviews(1)
    updated, _ = transition(
        board, task, "changes_requested", "todo" if waiting else "ready",
        lambda: board.request_changes(task.id, "请修改", actor="reviewer", run_id=run.id),
    )
    assert updated.assignee == "worker" and updated.failures == 1
    assert [(c.author, c.body) for c in board.comments(task.id)] == [("reviewer", "请修改")]


def test_assign_while_running_releases(board):
    create(board, assignee="worker")
    _, failed = claim(board)
    board.fail_run(failed.id, "crashed", "原因", failure_limit=2)
    task, run = claim(board)
    updated, _ = transition(board, task, "assigned", "ready", lambda: board.assign(
        task.id, "replacement", actor="owner",
    ))
    assert updated.assignee == "replacement" and updated.failures == 0
    assert updated.current_run is None and board.get_run(run.id).status == "released"


def test_archive_releases_run(board):
    create(board, assignee="worker")
    task, run = claim(board)
    updated, _ = transition(board, task, "archived", "archived", lambda: board.archive(
        task.id, actor="owner",
    ))
    assert updated.current_run is None and board.get_run(run.id).status == "released"
    assert not board.active_runs() and not board.list()
    assert board.list(include_archived=True) == [updated]


def test_release_run_and_lease_timestamps(tmp_path):
    now = datetime(2026, 12, 14, tzinfo=UTC)
    with closing(Board(tmp_path / "board.db", "test", clock=lambda: now)) as board:
        create(board, assignee="worker")
        task, run = claim(board)
        now += timedelta(seconds=1)
        board.run_started(run.id, 100)
        assert board.get_run(run.id).pid == 100
        assert board.events(task_id=task.id)[-1].kind == "spawned"
        now += timedelta(seconds=1)
        board.heartbeat(run.id)
        assert board.get_run(run.id).heartbeat_at == now
        updated, _ = transition(board, task, "released", "ready", lambda: board.release_run(
            run.id, "收回",
        ))
        assert updated.failures == 0 and not board.active_runs()
        assert board.get_run(run.id).finished_at == now


def test_claim_events_advances_cursor(board):
    task = create(board)
    subscription = board.subscribe(task.id, "default", "api", "chat", "notify")
    board.block(task.id, "原因", actor="owner")
    board.unblock(task.id, actor="owner")
    board.complete(task.id, "完成", actor="owner")
    claimed = board.claim_events(subscription.id)
    assert [event.kind for event in claimed] == ["blocked", "completed"]
    [updated] = board.subscriptions(profile="default", task_id=task.id)
    assert updated.last_event_id == claimed[-1].id
    assert board.claim_events(subscription.id) == []
    assert board.subscriptions(profile="other") == []


def test_claim_events_concurrent_no_duplicates(tmp_path):
    path = tmp_path / "board.db"
    with closing(Board(path, "test")) as board:
        task = create(board)
        subscription = board.subscribe(task.id, "default", "api", "chat", "wake")
        board.block(task.id, "原因", actor="owner")
        board.complete(task.id, "完成", actor="owner")
        [(a, b)] = race(path, lambda db: db.claim_events(subscription.id))
        assert [event.kind for event in a + b] == ["blocked", "completed"]
        assert len({event.id for event in a + b}) == 2
        assert board.claim_events(subscription.id) == []


def test_rewind(board):
    task = create(board)
    sub = board.subscribe(task.id, "default", "api", "chat", "both")
    board.block(task.id, "原因", actor="owner")
    board.complete(task.id, "完成", actor="owner")
    first, second = board.claim_events(sub.id)
    board.rewind(sub.id, first.id)
    assert board.claim_events(sub.id) == [second]


def test_unsubscribed_events(board):
    a, b = create(board), create(board)
    board.subscribe(a.id, "worker", "api", "chat", "notify")
    board.complete(a.id, "完成", actor="owner")
    board.complete(b.id, "完成", actor="owner")
    [event] = board.unsubscribed_events(0)
    assert event.kind == "completed" and event.task_id == b.id
    assert board.unsubscribed_events(event.id) == []
    assert board.unsubscribe(a.id, "worker", "api", "chat") is True
    assert board.unsubscribe(a.id, "worker", "api", "chat") is False
    assert [event.task_id for event in board.unsubscribed_events(0)] == [a.id, b.id]


def test_only_notifying_kinds_returned(board):
    task = create(board, assignee="worker")
    sub = board.subscribe(task.id, "default", "api", "chat", "notify")
    board.comment(task.id, "owner", "说明")
    _, run = claim(board)
    board.request_review(task.id, "摘要", run_id=run.id, reviewer=None)
    board.request_changes(task.id, "请修改", actor="owner")
    _, run = claim(board)
    board.fail_run(run.id, "crashed", "原因", failure_limit=1)
    board.complete(task.id, "完成", actor="owner")
    board.archive(task.id, actor="owner")
    assert [e.kind for e in board.claim_events(sub.id)] == [
        "review_requested", "changes_requested", "gave_up", "completed",
    ]


def test_list_filters_and_stats(board):
    task = create(board, assignee="worker", tenant="team")
    other = create(board, tenant="team", triage=True)
    board.archive(create(board, assignee="worker").id, actor="owner")
    assert board.list(status="ready", assignee="worker", tenant="team") == [task]
    assert board.list(tenant="team", limit=1) == [task]
    assert board.list(status="triage") == [other]
    assert board.stats()["archived"] == board.stats()["ready"] == board.stats()["triage"] == 1


def test_block_requires_reason_and_invalid_failure_rolls_back(board):
    create(board, assignee="worker")
    task, run = claim(board)
    before = board.events()
    with pytest.raises(KanbanError):
        board.block(task.id, " ", actor="worker", run_id=run.id)
    with pytest.raises(KanbanError):
        board.fail_run(run.id, "unknown", "原因", failure_limit=2)
    assert board.get(task.id) == task and board.get_run(run.id) == run
    assert board.events() == before


def test_manual_move_to_ready_is_an_explicit_override(board):
    parent = create(board)
    task = create(board, parents=[parent.id], triage=True)
    updated, _ = transition(board, task, "moved", "ready", lambda: board.move(
        task.id, "ready", actor="owner",
    ))
    assert updated.status == "ready" and board.parents(task.id) == [parent]


def test_review_run_cannot_request_review_or_be_released_as_work(board):
    task = review(board)
    [(claimed, run)] = board.claim_reviews(1)
    before = board.events(task_id=task.id)
    with pytest.raises(KanbanError, match="状态 review"):
        board.request_review(task.id, "", run_id=run.id, reviewer="another")
    with pytest.raises(KanbanError, match="状态 review"):
        board.release_run(run.id, "收回")
    assert board.get(task.id) == claimed and board.get_run(run.id) == run
    assert board.events(task_id=task.id) == before


def test_restore_archived_task_with_reused_key(board):
    old = create(board, idempotency_key="same")
    board.archive(old.id, actor="owner")
    new = create(board, idempotency_key="same")
    restored = board.move(old.id, "todo", actor="owner")
    assert restored.id == old.id and restored.idempotency_key is None
    assert board.create_task("重试", created_by="owner", idempotency_key="same") == (new, False)
