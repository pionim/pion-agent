import pytest

from pion_agent.cli import kanban_cmd
from pion_agent.cli.main import build_parser
from pion_agent.kanban import boards


@pytest.fixture
def command(home):
    def invoke(line, *, code=0, origin=None):
        actual, output = kanban_cmd.run_line(home, line, actor="测试", origin=origin)
        assert actual == code, output
        assert output.strip()
        if code:
            assert len(output.splitlines()) == 1
        return output

    return invoke


@pytest.fixture
def board(home):
    value = boards.open_board(home)
    yield value
    value.close()


def test_create_and_list(command, board):
    assert "#1" in command(
        'create "两个 字" --body "正文 内容" --assignee default --priority 3 '
        '--workspace scratch --idempotency-key unique --tenant demo'
    )
    task = board.get(1)
    assert (task.title, task.body, task.assignee, task.priority, task.workspace,
            task.tenant, task.created_by) == ("两个 字", "正文 内容", "default", 3,
                                            "scratch", "demo", "测试")
    command("create duplicate --idempotency-key unique")
    assert len(board.list()) == 1
    assert "#1 ready default 两个 字" in command("list --status ready --assignee default")
    board.complete(1, "完成", actor="测试")
    assert "#1" not in command("")
    assert "#1 done" in command("list --all")
    board.archive(1, actor="测试")
    assert "#1 archived" in command("list --all")


def test_default_list_reports_hidden_tasks(command, board):
    empty = "没有符合条件的任务。"
    assert command("list").strip() == empty
    command("create 已完成的任务")
    command("create 已归档的任务")
    for task_id in (1, 2):
        board.complete(task_id, "完成", actor="测试")
    board.archive(2, actor="测试")

    output = command("list")
    assert "2 个已完成或已归档的任务" in output
    assert "--all" in output
    assert "#1" not in output and "#2" not in output
    assert command("") == output
    assert command("list --status ready").strip() == empty
    assert command("list --assignee default").strip() == empty
    assert "#1 done" in command("list --status done")
    all_tasks = command("list --all")
    assert "#1 done" in all_tasks and "#2 archived" in all_tasks
    command("boards create other")
    assert command("--board other list").strip() == empty


@pytest.mark.parametrize(("value", "seconds"), [("30m", 1800), ("2h", 7200), ("42", 42)])
def test_max_runtime(command, board, value, seconds):
    assert "#1" in command(f"create 标题 --max-runtime {value}")
    assert board.get(1).max_runtime == seconds


@pytest.mark.parametrize("line", [
    "show 99", "list --status bad", "move 1 bad", "move 1 running",
    "create 标题 --assignee missing", "assign 1 missing",
    "create 标题 --max-runtime bad", "create 标题 --max-runtime 0",
    '--board missing list', 'create "未闭合', "subscribe 1", "unsubscribe 1",
])
def test_errors(command, board, line):
    board.create_task("原任务", created_by="测试")
    command(line, code=1)
    assert [(t.title, t.status, t.assignee) for t in board.list()] == [
        ("原任务", "ready", None),
    ]


def test_dependencies_comments_and_show(command, board):
    command("create 父任务")
    command("create 子任务 --parent 1")
    assert board.get(2).status == "todo"
    assert "#2" in command("unlink 1 2")
    assert board.parents(2) == []
    assert "#2" in command("link 1 2")
    assert [task.id for task in board.parents(2)] == [1]
    assert "#2" in command('comment 2 "评论 内容"')
    assert board.comments(2)[0].body == "评论 内容"
    assert "父任务" in command("show 2")
    assert "评论 内容" in command("show 2")
    assert "子任务" in command("show 1")


def test_task_transitions(command, board):
    command("create 甲 --triage")
    command("create 乙")
    assert "#1" in command("assign 1 default")
    assert board.get(1).assignee == "default"
    assert "#1" in command("assign 1 none")
    assert board.get(1).assignee is None
    assert "#1" in command("move 1 ready")
    assert board.get(1).status == "ready"
    assert "#1" in command("block 1 --reason 等待")
    command("block 2 --reason 等待")
    assert board.get(1).block_reason == "等待"
    output = command("unblock 1 2")
    assert "#1" in output and "#2" in output
    assert [board.get(i).status for i in (1, 2)] == ["ready", "ready"]
    assert "#1" in command("complete 1 --summary 结果")
    assert (board.get(1).status, board.get(1).result) == ("done", "结果")
    output = command("archive 1 2")
    assert "#1" in output and "#2" in output
    assert [board.get(i).status for i in (1, 2)] == ["archived", "archived"]


def test_review_runs_and_events(command, board):
    for title in ("甲", "乙"):
        command(f"create {title} --assignee default")
    for task, run in board.claim_ready(2):
        board.request_review(task.id, "待审结果", run_id=run.id, reviewer=None)
    assert "#1" in command("approve 1")
    assert board.get(1).status == "done"
    assert "#2" in command("request-changes 2 --reason 重做")
    assert (board.get(2).status, board.get(2).assignee) == ("ready", "default")
    assert board.comments(2)[0].body == "重做"
    run, = board.runs(1)
    assert f"#{run.id} work" in command("runs 1")
    assert "待审结果" in command("show 1")
    output = command("events 1 --limit 2")
    assert len(output.splitlines()) == 2
    assert all("任务 #1" in row for row in output.splitlines())


def test_boards(command, home):
    assert "default" in command("boards list")
    assert "other" in command("boards create other")
    assert "other" in boards.list_boards(home)
    command("--board other create 专属")
    assert "专属" not in command("list")
    assert "other" in command("boards use other")
    assert boards.current_board(home) == "other"
    assert "专属" in command("list")
    assert "确认" in command("boards remove other", code=1)
    assert "other" in boards.list_boards(home)
    assert "other" in command("boards remove other --yes")
    assert "other" not in boards.list_boards(home)


def test_log_masks_secrets_and_tails(command, board, home):
    command("create 甲")
    (home.root / ".env").write_text("MODEL_KEY=super-secret-value\n")
    logs = boards.board_dir(home, board.slug) / "logs"
    logs.mkdir()
    (logs / "1.log").write_text("忽略\n保留 super-secret-value\n")
    assert command("log 1 --tail 1").strip() == "保留 ***"


def test_registered_parser_and_run(home, capsys):
    from pion_agent.cli.main import _run

    args = build_parser().parse_args(["kanban", "create", "命令行"])
    assert _run(args, home) == 0
    assert "#1" in capsys.readouterr().out
    board = boards.open_board(home)
    try:
        assert board.get(1).title == "命令行"
    finally:
        board.close()


@pytest.mark.parametrize(("arguments", "message"), [
    (["dispatch"], "调度完成：就绪 0，启动 0，回收 0，阻塞 0。"),
    (["dispatch", "--dry-run"], "调度预演"),
])
def test_dispatch_registered_cli(home, monkeypatch, capsys, arguments, message):
    from pion_agent.cli.main import main

    monkeypatch.setenv("PION_AGENT_HOME", str(home.base_root))
    assert main(["kanban", *arguments]) == 0
    assert message in capsys.readouterr().out


@pytest.mark.parametrize("args", [["list", "--wrong"], ["show"], ["list", "--status", "bad"]])
def test_cli_syntax_error_is_one_line(capsys, args):
    from pion_agent.cli.main import main

    assert main(["kanban", *args]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines() == ["看板命令或参数有误，请用 --help 查看用法。"]
