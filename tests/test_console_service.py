import asyncio

import pytest
from fakes.model_server import FakeModelServer, reply, tool_calls

from pion_agent.browser import BrowserManager
from pion_agent.cli.main import build_runtime
from pion_agent.config import set_secret, update_config
from pion_agent.console import BackendError
from pion_agent.console.channel import ConsoleChannel
from pion_agent.console.service import ConsoleService
from pion_agent.console.transport import InProcessBackend

KEY = "local:dm:local"
ESCAPED_SECRET = '密钥"\\测试'


@pytest.fixture
async def console(home):
    async with FakeModelServer() as model:
        update_config(home, "providers.test", {
            "base_url": model.base_url, "api_key_env": "CONSOLE_TEST_KEY",
            "models": {"old": None, "new": None},
        })
        set_secret(home, "CONSOLE_TEST_KEY", "test-console-key")
        update_config(home, "models.chat", {"provider": "test", "model": "old"})
        runtime = build_runtime(home)
        channel = ConsoleChannel((*runtime.console_secrets, ESCAPED_SECRET))
        gateway = runtime.build_gateway([channel])
        service = ConsoleService(runtime, gateway, channel, mode="standalone")
        await gateway.start()
        try:
            yield runtime, model, gateway, channel, service
        finally:
            await gateway.stop()
            await runtime.aclose()
            runtime.store.close()


class Events(list):
    async def append_event(self, event):
        self.append(event)


@pytest.fixture
async def client(console):
    backend = InProcessBackend(console[-1])
    events = Events()
    await backend.connect(events.append_event)
    try:
        yield backend, events
    finally:
        await backend.close()


async def send(backend, gateway, text):
    assert await backend.request("send", text=text) == {}
    await asyncio.wait_for(gateway.wait_idle(), 3)


async def test_send_runs_turn_as_owner(console, client):
    runtime, model, gateway, _, _ = console
    backend, events = client
    model.script(reply("你好", chunks=["你", "好"]))
    await send(backend, gateway, "问题")
    assert [item["delta"] for item in events if item["event"] == "text"] == ["你", "好"]
    assert runtime.store.current_session(KEY).role == "owner"
    assert "terminal" in {tool["function"]["name"] for tool in model.requests[0]["tools"]}


async def test_status_snapshot(console, client, monkeypatch):
    monkeypatch.setattr(BrowserManager, "installed", staticmethod(lambda: False))
    runtime, model, gateway, _, _ = console
    backend, _ = client
    code = runtime.identity.request_code("pion", "陌生人", "访客", "chat")
    update_config(runtime.home, "channels.pion.enabled", True)
    await runtime.reload()
    initial = await backend.request("status")
    assert initial == {
        "mode": "standalone", "profile": runtime.home.profile, "busy": False,
        "session_id": None, "model": "test/old", "fallback": None,
        "media": {"image": None, "transcription": None, "speech": None, "auto_reply": "off"},
        "browser": {"installed": False, "running": False, "contexts": 0, "persist_login": False},
        "providers": [{"name": "test", "models": ["old", "new"]}],
        "toolsets": [
            {"name": name, "owner": True, "restricted": name == "web"}
            for name in sorted(runtime.registry.toolsets())
        ],
        "channels": [{"name": "pion", "label": "Pion IM", "state": "off",
                      "detail": "网关未运行"},
                     {"name": "api", "label": "OpenAI 兼容入口", "state": "off",
                      "detail": "网关未运行"}],
        "pending": [{"kind": "user", "channel": "pion", "code": code,
                     "id": "陌生人", "name": "访客"}],
        "approved": [],
        "cron": [],
        "plugins": [], "mcp": [], "hook_failures": [],
    }
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked(request, payload):
        entered.set()
        await release.wait()
        return await reply("完成")(request, payload)

    model.script(blocked)
    await backend.request("send", text="问题")
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert (await backend.request("status"))["busy"] is True
    finally:
        release.set()
    await asyncio.wait_for(gateway.wait_idle(), 3)
    final = await backend.request("status")
    assert final["busy"] is False
    assert final["session_id"] == runtime.store.current_session(KEY).id


async def test_history_returns_current_session(console, client):
    runtime, model, gateway, _, _ = console
    backend, events = client
    model.script(reply("答一"), reply("答二"))
    await send(backend, gateway, "问一")
    await send(backend, gateway, "问二")
    expected = [
        {"role": role, "text": text}
        for role, text in [("user", "问一"), ("assistant", "答一"),
                           ("user", "问二"), ("assistant", "答二")]
    ]
    assert await backend.request("history") == {
        "session_id": runtime.store.current_session(KEY).id, "messages": expected,
    }
    model.script(tool_calls(
        ("todo_list", '{"action":"list"}'),
        ("unknown_tool", r'{"value":"密钥\"\\测试"}'),
    ), reply("完成"))
    await send(backend, gateway, "列出")
    messages = (await backend.request("history"))["messages"]
    assert messages[:4] == expected
    assert [item for item in messages if item["role"] == "tool"] == [
        {"role": "tool", "name": "todo_list", "text": "", "arguments": '{"action":"list"}', "ok": True},
        {"role": "tool", "name": "unknown_tool", "text": "", "arguments": '{"value":"***"}', "ok": False},
    ]
    assert [item["ok"] for item in events if item["event"] == "tool_end"] == [True, False]
    assert messages[-1] == {"role": "assistant", "text": "完成"}
    assert (await backend.request("history", limit=1))["messages"] == messages[-1:]
    assert (await backend.request("history", limit=3))["messages"] == messages[-3:]


async def test_sessions_list_search_switch(console, client):
    runtime, model, gateway, _, _ = console
    backend, _ = client
    model.script(reply("最初回答"))
    await send(backend, gateway, "独特的关键词")
    oldest = runtime.store.current_session(KEY).id
    await send(backend, gateway, "/reset")
    await send(backend, gateway, "/reset")
    newest = runtime.store.current_session(KEY).id
    rows = (await backend.request("sessions"))["sessions"]
    assert len(rows) == 3
    assert [row["id"] for row in rows if row["current"]] == [newest]
    foreign = runtime.store.new_session("pion:dm:other", "其他")
    runtime.store.append(foreign.id, {"role": "user", "content": "另一会话的关键词"})
    found, = (await backend.request("sessions", query="关键词"))["sessions"]
    assert found["id"] == oldest and "关键词" in found["snippet"]
    with pytest.raises(BackendError, match="本机"):
        await backend.request("switch", session_id=foreign.id)
    assert await backend.request("switch", session_id=oldest) == {}
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked(request, payload):
        entered.set()
        await release.wait()
        return await reply("继续")(request, payload)

    model.script(blocked)
    await backend.request("send", text="继续问")
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert [item["content"] for item in model.requests[-1]["messages"][-3:]] == [
            "独特的关键词", "最初回答", "继续问",
        ]
        with pytest.raises(BackendError, match="正在进行"):
            await backend.request("switch", session_id=newest)
        assert runtime.store.current_session(KEY).id == oldest
    finally:
        release.set()
    await asyncio.wait_for(gateway.wait_idle(), 3)


async def test_admin_runs_and_reloads(console, client):
    _, model, gateway, _, _ = console
    backend, _ = client
    assert (await backend.request("admin", argv=["model", "set", "test", "new"]))["code"] == 0
    model.script(reply("新模型"))
    await send(backend, gateway, "问题")
    assert model.requests[-1]["model"] == "new"
    assert (await backend.request("admin", argv=["run"]))["code"] == 2


async def test_unknown_op_and_bad_params(console, client):
    backend, _ = client
    for op, params in [
        ("未知", {}), ("send", {}), ("send", {"text": 42}), ("history", {"limit": True}),
        ("answer", {"message_id": "x"}), ("admin", {"argv": "run"}),
    ]:
        with pytest.raises(BackendError, match="[\u4e00-\u9fff]"):
            await backend.request(op, **params)
    assert (await backend.request("status"))["mode"] == "standalone"


async def test_manage_flow_against_real_service(console, client):
    runtime, model, gateway, _, _ = console
    backend, _ = client
    code = runtime.identity.request_code("telegram", "u123", "访客", "chat")
    before = await backend.request("status")
    pending, = before["pending"]
    assert pending["id"] == "u123" and pending["code"] == code
    assert before["approved"] == []
    assert next(row for row in before["toolsets"] if row["name"] == "terminal")["owner"]

    result = await backend.request("admin", argv=["pairing", "approve", "telegram", code, "--owner"])
    assert result["code"] == 0, result["output"]
    after = await backend.request("status")
    assert after["pending"] == []
    assert after["approved"] == [
        {"kind": "user", "channel": "telegram", "id": "u123", "name": "访客", "owner": True},
    ]

    result = await backend.request("admin", argv=["toolsets", "disable", "terminal"])
    assert result["code"] == 0, result["output"]
    current = await backend.request("status")
    terminal = next(row for row in current["toolsets"] if row["name"] == "terminal")
    assert terminal["owner"] is False
    model.script(reply("完成"))
    await send(backend, gateway, "下一轮")
    tools = {tool["function"]["name"] for tool in model.requests[-1]["tools"]}
    assert "terminal" not in tools and "process_manage" not in tools
    assert "todo_list" in tools


async def test_status_lists_owner_approved_via_config(console, client):
    runtime, _, _, _, _ = console
    backend, _ = client
    update_config(runtime.home, "channels.telegram.allow_users", ["configured"])
    await runtime.reload()
    result = await backend.request("admin", argv=["owner", "add", "telegram", "configured"])
    assert result["code"] == 0, result["output"]
    assert (await backend.request("status"))["approved"] == [
        {"kind": "user", "channel": "telegram", "id": "configured", "name": "", "owner": True},
    ]


async def test_status_includes_cron(console, client):
    runtime, *_ = console
    backend, _ = client
    update_config(runtime.home, "channels.pion.enabled", True)
    assert (await backend.request("admin", argv=[
        "cron", "add", "--name", "日报", "--schedule", "every 2h", "--prompt", "汇总",
        "--deliver", "pion:dm:room",
    ]))["code"] == 0
    task, = (await backend.request("status"))["cron"]
    job, = runtime._services["cron_jobs"].list()
    assert task == {
        "id": job.id, "name": "日报", "schedule": "every 2h", "state": "active",
        "next_run_at": job.next_run_at.isoformat(), "last_status": None,
        "deliver": "pion:dm:room",
    }
    runtime._services["cron_jobs"].update(
        job.id, state="completed", next_run_at=None, last_status="ok",
    )
    finished, = (await backend.request("status"))["cron"]
    assert finished["next_run_at"] is None and finished["last_status"] == "ok"


async def test_status_includes_plugins_and_mcp(home, tmp_path, monkeypatch):
    from test_e2e_plugins_mcp import write_plugin
    from test_mcp_cmd import stdio
    from test_plugin_discovery import package_plugin
    from test_run import configure_model

    configure_model(home, "http://127.0.0.1:1/v1")
    monkeypatch.syspath_prepend(str(tmp_path))
    _, shadow_marker = package_plugin(tmp_path, "working")
    for name, source in (
        ("working", "def register(ctx): pass\n"),
        ("broken", "raise RuntimeError('broken')\n"),
        ("unused", "raise AssertionError('不得导入')\n"),
    ):
        write_plugin(home, name, source)
    update_config(home, "plugins.enabled", ["working", "broken", "missing"])
    update_config(home, "mcp_servers", {"fake": stdio(), "off": stdio() | {"enabled": False}})
    runtime = build_runtime(home)
    channel = ConsoleChannel(runtime.console_secrets)
    service = ConsoleService(runtime, runtime.build_gateway([channel]), channel, mode="standalone")
    try:
        await runtime.start_services()
        await runtime.mcp.wait_ready(4)
        status = await service.handle("status", {})
        rows = {item["name"]: item for item in status["plugins"]}
        assert set(rows) == {"working", "broken", "unused", "missing"}
        assert rows["working"] == {"name": "working", "version": "1.0", "source": "directory",
                                   "state": "loaded", "detail": ""}
        assert not shadow_marker.exists()
        assert rows["broken"]["state"] == "failed" and "RuntimeError" in rows["broken"]["detail"]
        assert rows["unused"]["state"] == "disabled"
        assert rows["missing"]["state"] == "missing" and rows["missing"]["detail"]
        assert status["mcp"] == [
            {"name": "fake", "state": "connected", "detail": "已连接", "tools": 10},
            {"name": "off", "state": "disabled", "detail": "已停用", "tools": 0},
        ]
    finally:
        await runtime.aclose()
        runtime.store.close()


async def test_kanban_views_and_command(console, client):
    from contextlib import closing

    from pion_agent.kanban.boards import create_board, current_board, open_board

    runtime, *_ = console
    backend, _ = client
    create_board(runtime.home, "release")
    result = await backend.request(
        "kanban", view="command", line="--board release create '发布说明' --body 正文 --priority 9",
    )
    assert result["code"] == 0 and "已创建 #1" in result["output"]
    with closing(open_board(runtime.home, "release")) as board:
        for i in range(22):
            board.comment(1, "作者", f"评语 {i}")
        hidden, _ = board.create_task("旧任务", created_by="local")
        board.archive(hidden.id, actor="local")
        task, _ = board.create_task("执行", created_by="local", assignee="default")
        board.claim_ready(1)
        assert board.subscriptions(task_id=1)[0].chat_id == "local"

    snapshot = await backend.request("kanban", view="board", board="release")
    assert snapshot["boards"] == ["default", "release"]
    assert snapshot["board"] == "release" and current_board(runtime.home) == "default"
    assert list(snapshot["columns"]) == ["triage", "todo", "ready", "running", "blocked", "review", "done"]
    assert snapshot["columns"]["ready"] == [
        {"id": 1, "title": "发布说明", "assignee": None, "priority": 9, "failures": 0},
    ]
    assert snapshot["columns"]["running"][0]["id"] == task.id
    detail = await backend.request("kanban", view="task", board="release", task_id=1)
    assert detail["task"]["body"] == "正文"
    assert [row["body"] for row in detail["comments"]] == [f"评语 {i}" for i in range(22)]
    assert [row["detail"] for row in detail["events"]] == [f"评语 {i}" for i in range(2, 22)]
    running = await backend.request("kanban", view="task", board="release", task_id=task.id)
    assert [(row["kind"], row["profile"], row["status"]) for row in running["runs"]] == [
        ("work", "default", "running"),
    ]
    assert (await backend.request("kanban", view="command", line="不存在"))["code"] == 1


@pytest.mark.parametrize("params", [
    {"view": "unknown"}, {"view": "task"}, {"view": "task", "task_id": True},
    {"view": "board", "line": "list"}, {"view": "command", "board": "default", "line": "list"},
])
async def test_kanban_rejects_invalid_view_parameters(console, params):
    with pytest.raises(BackendError, match="参数|视图"):
        await console[-1].handle("kanban", params)


@pytest.mark.parametrize("source", ["command", "tool"])
async def test_kanban_auto_subscription_replays_fast_completion(console, client, monkeypatch, source):
    from contextlib import closing

    from pion_agent.kanban.boards import open_board
    from pion_agent.kanban.db import Board

    runtime, model, gateway, *_ = console
    backend, _ = client
    create_task = Board.create_task
    observed_without_subscription = []

    def finish_as_soon_as_visible(board, *args, **kwargs):
        task, created = create_task(board, *args, **kwargs)
        with closing(open_board(runtime.home, board.slug)) as worker_board:
            worker_board.complete(task.id, "快速完成", actor="worker")
            observed_without_subscription.extend(worker_board.unsubscribed_events(0))
        return task, created

    monkeypatch.setattr(Board, "create_task", finish_as_soon_as_visible)
    if source == "command":
        await send(backend, gateway, "/kanban create 新任务")
    else:
        model.script(tool_calls(("kanban_create", '{"title":"新任务"}')), reply("已创建"))
        await send(backend, gateway, "创建任务")
    with closing(open_board(runtime.home)) as board:
        task, = board.list()
        subscription, = board.subscriptions(task_id=task.id)
        created, completed = board.events(task_id=task.id)
        assert subscription.last_event_id == created.id
        assert board.claim_events(subscription.id) == [completed]
        profile = runtime.home.profile
        manual = board.subscribe(task.id, profile, "local", "other", "notify")
        assert board.claim_events(manual.id) == []
        renewed = board.subscribe(task.id, profile, "local", "local", "both")
        assert renewed.last_event_id == completed.id
    assert observed_without_subscription == []
