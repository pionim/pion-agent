import asyncio
from datetime import UTC, datetime, timedelta
from io import StringIO

import pytest
from test_console_service import console
from test_tool_cron import create, cron_tool

from pion_agent.cli.main import build_parser, main
from pion_agent.config import update_config
from pion_agent.console.transport import ConsoleServer
from pion_agent.cron.jobs import JobStore

__all__ = ["console", "cron_tool"]


@pytest.fixture
def cli(home, monkeypatch, capsys):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    monkeypatch.delenv("PION_AGENT_PROFILE", raising=False)

    def invoke(*args):
        status = main(["cron", *args])
        output = capsys.readouterr()
        return status, output.out + output.err

    return invoke


def add(cli, *args):
    return cli("add", "--prompt", "检查待办", "--schedule", "every 2h", *args)


def test_add_warns_about_skills_outside_local_grant(cli, home):
    update_config(home, "dms", {"local:local": {"skills": ["a"]}})
    status, output = add(cli, "--skill", "a", "--skill", "b")
    assert status == 0
    assert "本机定时任务未授权这些技能：b" in output
    job, = JobStore(home.cron_dir).list()
    assert job.skills == ("a", "b")


def enable_pion(home):
    update_config(home, "channels.pion.enabled", True)


def test_add_list_show(cli, home, monkeypatch):
    monkeypatch.delenv("TZ", raising=False)
    enable_pion(home)
    update_config(home, "home_chat", {"channel": "pion", "chat_id": "primary"})
    assert add(cli, "--name", "日报", "--skill", "日志", "--skill", "报告")[0] == 0
    store = JobStore(home.cron_dir)
    job, = store.list()
    assert job.origin.role == "owner"
    assert job.deliver == ("pion", "dm", "primary")
    code, output = cli("list")
    assert code == 0
    assert len(output.splitlines()) == 1
    assert all(part in output for part in (job.id, "active", "every 2h", "日报"))
    code, output = cli("show", job.id)
    assert code == 0
    assert all(word in output for word in ("检查待办", "日志", "报告", "pion:dm:primary",
                                           "还没有运行记录"))
    now = datetime(2026, 12, 12, tzinfo=UTC)
    for i in range(11):
        start = now + timedelta(hours=i)
        run = store.start_run(job, scheduled_at=now, started_at=start, catch_up=True)
        store.finish_run(run, finished_at=start + timedelta(minutes=1), status="ok",
                         delivery="sent", detail=f"记录[{i}]", session_id=None)
    code, output = cli("show", job.id)
    assert code == 0
    assert output.index("记录[10]") < output.index("记录[1]")
    assert "记录[0]" not in output
    assert all(f"记录[{i}]" in output for i in range(1, 11))
    assert all(word in output for word in ("计划", "开始", "结束", "补跑", "sent"))
    store.update(job.id, state="completed", next_run_at=None)
    assert job.id not in cli("list")[1]
    assert job.id in cli("list", "--all")[1]
    assert cli("add", "--schedule", "0\n9 * * *", "--prompt", "每天\n汇总")[0] == 0
    code, output = cli("list")
    assert code == 0 and len(output.splitlines()) == 1
    assert "0 9 * * *" in output and "每天 汇总" in output


@pytest.mark.parametrize("explicit", [False, True])
def test_add_without_delivery(cli, home, explicit):
    update_config(home, "channels.api.enabled", True)
    if explicit:
        enable_pion(home)
        update_config(home, "home_chat", {"channel": "pion", "chat_id": "primary"})
    args = ("--deliver", "none") if explicit else ()
    code, output = add(cli, *args)
    assert code == 0, output
    job, = JobStore(home.cron_dir).list()
    assert job.id in output
    assert ("没有主对话" in output) is not explicit
    if not explicit:
        assert f"pion-agent cron show {job.id}" in output
    assert "不投递" in cli("list")[1]
    assert "投递目标：不投递" in cli("show", job.id)[1]


@pytest.mark.parametrize("deliver", ["feishu:dm:room", "local:dm:room", "api:dm:room",
                                     "pion:room", "pion:invalid:room", "pion:dm:"])
def test_add_rejects_bad_deliver(cli, home, deliver):
    enable_pion(home)
    update_config(home, "channels.api.enabled", True)
    code, output = add(cli, "--deliver", deliver)
    assert code == 1 and "--deliver" in output
    if deliver.startswith("local:"):
        assert "--deliver none" in output
    assert JobStore(home.cron_dir).list() == []


def test_pause_resume_remove_unknown_id(cli):
    for action in ("pause", "resume", "remove"):
        code, output = cli(action, "abcdef12")
        assert code == 1 and "没有这个任务" in output


async def test_run_reports_gateway_state(cli, home, console):
    enable_pion(home)
    assert add(cli, "--deliver", "pion:dm:room")[0] == 0
    store = JobStore(home.cron_dir)
    job, = store.list()
    notice = "网关未运行，任务会在网关启动后执行"
    code, output = cli("run", job.id)
    assert code == 0 and notice in output and store.get(job.id).run_now
    store.update(job.id, run_now=False)
    server = ConsoleServer(console[-1], home.console_socket)
    await server.start()
    try:
        from pion_agent.cli import cron_cmd
        from pion_agent.cli.main import _build_identity
        from pion_agent.config import load_config

        config = load_config(home)
        args = build_parser().parse_args(["cron", "run", job.id])
        output = StringIO()
        code = await asyncio.to_thread(
            cron_cmd.run, args, home, config, _build_identity(home, config), output,
        )
        assert code == 0 and notice not in output.getvalue()
        assert "下一个节拍" in output.getvalue() and store.get(job.id).run_now
    finally:
        await server.stop()


async def test_cli_and_tool_share_storage(cli, home, cron_tool):
    enable_pion(home)
    assert add(cli, "--deliver", "pion:group:room")[0] == 0
    job, = cron_tool.store.list()
    listed, = await cron_tool.call("list")
    assert listed["id"] == job.id
    created = await create(cron_tool)
    code, output = cli("list")
    assert code == 0 and job.id in output and created["id"] in output


@pytest.mark.parametrize("in_env", [False, True])
def test_show_redacts_reply_secrets_and_preserves_year(cli, home, monkeypatch, in_env):
    from contextlib import closing

    from test_run import configure_model

    from pion_agent.store import Store

    configure_model(home, "http://127.0.0.1")
    monkeypatch.delenv("TASK12_TEST_API_KEY", raising=False)
    if in_env:
        home.env_file.unlink()
        monkeypatch.setenv("TASK12_TEST_API_KEY", "test-model-secret")
    monkeypatch.setenv("SHLVL", "0")
    assert add(cli, "--deliver", "none")[0] == 0
    store = JobStore(home.cron_dir)
    job, = store.list()
    now = datetime(2026, 12, 16, tzinfo=UTC)
    with closing(Store(home.state_db)) as sessions:
        session = sessions.new_session("cron:test", "")
        sessions.append(session.id, {
            "role": "assistant", "content": "现在是 2026 年 test-model-secret",
        })
    run = store.start_run(job, scheduled_at=now, started_at=now, catch_up=False)
    store.finish_run(run, finished_at=now, status="ok", delivery="none", detail="",
                     session_id=session.id)

    code, output = cli("show", job.id)
    assert code == 0
    assert "最近运行的回复：\n现在是 2026 年 ***" in output
    assert "test-model-secret" not in output
