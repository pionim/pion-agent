import asyncio

import pytest
from textual.widgets import Button, TabbedContent

from .fake_backend import FakeBackend, status
from .test_tui_chat import editor, markdown_text, running, submit, until, visible_text

USER = {"kind": "user", "channel": "telegram", "id": "u1", "name": "访客"}
GROUP = {"kind": "group", "channel": "telegram", "id": "-123", "name": "项目群"}
OWNER = {"kind": "user", "channel": "feishu", "id": "u2", "name": "管理员", "owner": True}
PENDING = USER | {"code": "ABCD"}


def make_backend(**overrides):
    return FakeBackend(status=status(**({
        "pending": [PENDING], "approved": [USER | {"owner": False}, GROUP | {"owner": False}],
    } | overrides)))


async def open_panel(app, pilot, *, slash=False):
    if slash:
        await submit(app, pilot, "/manage")
    else:
        await pilot.press("f2")
    assert app.screen.__class__.__name__ == "ManageScreen"
    await until(pilot, lambda: bool(app.screen.query("#manage-tabs TabPane Static")))


async def tab(app, pilot, name):
    await pilot.click(f"#--content-tab-{name}")
    assert app.screen.query_one(TabbedContent).active == name


async def choose(app, pilot, label, *, row=None):
    def candidates():
        screen = app.screen
        scopes = [screen] if row is None else [
            element for element in screen.query(".manage-row")
            if row in visible_text(element, "Static")
        ]
        return [button for scope in scopes for button in scope.query(Button)
                if button.label.plain == label and button.region.width
                and not button.has_class("-active")]

    await until(pilot, lambda: bool(candidates()))
    button, = candidates()
    button.focus()
    await pilot.press("enter")


def operations(backend):
    return [params["argv"] for op, params in backend.requests if op == "admin"]


async def test_panel_lists_from_status():
    backend = make_backend(
        pending=[PENDING, GROUP | {"code": "WXYZ"}],
        approved=[OWNER, GROUP | {"name": "已批准的群", "owner": False}],
        fallback="测试/候补", providers=[{"name": "测试", "models": ["gpt-x", "候补"]}],
    )
    async with running(backend) as (app, pilot):
        await open_panel(app, pilot, slash=True)
        for word in ("telegram", "访客", "ABCD", "项目群", "WXYZ", "管理员", "已批准的群"):
            assert word in visible_text(app.screen, "#pairing Static")
        await tab(app, pilot, "owners")
        assert "管理员" in visible_text(app.screen, "#owners Static")
        assert "已批准的群" not in visible_text(app.screen, "#owners Static")
        await tab(app, pilot, "models")
        models = visible_text(app.screen, "#models Static")
        assert all(word in models for word in ("对话模型：测试/gpt-x", "候补模型：测试/候补"))
        assert models.count("测试/候补") == 2
        await tab(app, pilot, "toolsets")
        assert "web · 主人：启用 · 受限用户：启用" in visible_text(app.screen, "#toolsets Static")
        await tab(app, pilot, "channels")
        channels = visible_text(app.screen, "#channels Static")
        assert all(word in channels for word in ("Pion IM", "Telegram", "飞书", "连接失败", "停用"))
        backend.responses["status"] = status(pending=[])
        await pilot.press("escape")
        await pilot.press("f2")
        await until(pilot, lambda: "没有待批准的配对" in visible_text(app.screen, "#pairing Static"))


async def test_approve_pending_user():
    backend = make_backend(approved=[])
    async with running(backend) as (app, pilot):
        await open_panel(app, pilot)
        backend.responses["status"] = status(pending=[], approved=[USER | {"owner": False}])
        start = len(backend.requests)
        await choose(app, pilot, "批准", row="ABCD")
        assert backend.requests[start:] == [
            ("admin", {"argv": ["pairing", "approve", "telegram", "ABCD"]}), ("status", {}),
        ]
        rows = visible_text(app.screen, "#pairing Static")
        assert "没有待批准的配对" in rows and "访客" in rows and "ABCD" not in rows


async def test_approve_as_owner_needs_confirmation():
    backend = make_backend()
    async with running(backend) as (app, pilot):
        await open_panel(app, pilot)
        await choose(app, pilot, "批准为主人")
        assert "访客" in visible_text(app.screen, "#confirmation")
        assert operations(backend) == []
        await choose(app, pilot, "取消")
        assert operations(backend) == []
        await choose(app, pilot, "批准为主人")
        await choose(app, pilot, "确认")
        assert operations(backend) == [["pairing", "approve", "telegram", "ABCD", "--owner"]]


async def test_revoke_user_and_group():
    backend = make_backend()
    async with running(backend) as (app, pilot):
        await open_panel(app, pilot)
        for index, (name, argv) in enumerate([
            ("访客", ["pairing", "revoke", "telegram", "u1"]),
            ("项目群", ["pairing", "revoke", "telegram", "-123", "--group"]),
        ]):
            await choose(app, pilot, "撤销", row=name)
            assert name in visible_text(app.screen, "#confirmation")
            assert len(operations(backend)) == index
            await choose(app, pilot, "确认")
            assert operations(backend)[-1] == argv


async def test_owner_add_remove():
    backend = make_backend(approved=[USER | {"owner": False}, OWNER])
    async with running(backend) as (app, pilot):
        await open_panel(app, pilot)
        await tab(app, pilot, "owners")
        await choose(app, pilot, "指定为主人", row="访客")
        await choose(app, pilot, "移除主人", row="管理员")
        assert "管理员" in visible_text(app.screen, "#confirmation")
        assert operations(backend) == [["owner", "add", "telegram", "u1"]]
        await choose(app, pilot, "确认")
        assert operations(backend)[-1] == ["owner", "remove", "feishu", "u2"]


async def test_model_set_and_fallback():
    backend = make_backend(providers=[{"name": "测试", "models": ["gpt-x", "gpt-y"]}])
    async with running(backend) as (app, pilot):
        await open_panel(app, pilot)
        await tab(app, pilot, "models")
        await choose(app, pilot, "设为对话模型", row="测试/gpt-x")
        await choose(app, pilot, "设为候补", row="测试/gpt-y")
        assert operations(backend) == [
            ["model", "set", "测试", "gpt-x"], ["model", "fallback", "测试", "gpt-y"],
        ]


async def test_toolset_toggle():
    backend = make_backend(toolsets=[{"name": "terminal", "owner": True, "restricted": False}])
    async with running(backend) as (app, pilot):
        await open_panel(app, pilot)
        await tab(app, pilot, "toolsets")
        backend.responses["status"] = status(toolsets=[
            {"name": "terminal", "owner": False, "restricted": False},
        ])
        await choose(app, pilot, "停用（主人）", row="terminal")
        assert "主人：停用" in visible_text(app.screen, "#toolsets Static")
        await choose(app, pilot, "启用（受限用户）", row="terminal")
        assert operations(backend) == [
            ["toolsets", "disable", "terminal"],
            ["toolsets", "enable", "terminal", "--restricted"],
        ]


async def test_admin_failure_shown():
    backend = make_backend()
    backend.responses["admin"] = {"code": 1, "output": "配对已过期"}
    async with running(backend) as (app, pilot):
        await open_panel(app, pilot)
        before = visible_text(app.screen, "#pairing Static")
        await choose(app, pilot, "批准", row="ABCD")
        assert backend.requests[-2:] == [
            ("admin", {"argv": ["pairing", "approve", "telegram", "ABCD"]}), ("status", {}),
        ]
        assert "配对已过期" in visible_text(app.screen, "#manage-output.error")
        assert visible_text(app.screen, "#pairing Static") == before


async def test_values_with_markup_are_literal():
    backend = make_backend(
        pending=[PENDING | {"name": "[bold]x[/bold]"}, GROUP | {"name": "项目\x1b[2J群", "code": "WXYZ"}],
    )
    async with running(backend) as (app, pilot):
        await open_panel(app, pilot)
        rows = visible_text(app.screen, "#pairing Static")
        assert "[bold]x[/bold]" in rows and "项目群" in rows and "\x1b" not in rows
        for widget in app.screen.query("#pairing Static"):
            assert not widget.render().spans


async def test_escape_returns_to_chat():
    backend = make_backend()
    async with running(backend) as (app, pilot):
        await open_panel(app, pilot)
        await backend.emit({"event": "message", "text": "面板打开期间收到"})
        await backend.emit({"event": "text", "delta": "流式回复仍在进行"})
        await pilot.press("escape")
        assert app.focused is editor(app)
        assert "面板打开期间收到" in visible_text(app, ".notice")
        await until(pilot, lambda: markdown_text(app) == "流式回复仍在进行")
        assert operations(backend) == []
        assert not any(op == "send" for op, _ in backend.requests)


async def test_cron_tab_lists_and_acts():
    job = {
        "id": "abcdef12", "name": "日报", "schedule": "every 2h", "state": "active",
        "next_run_at": "2026-12-13T09:00:00+07:00", "last_status": "ok",
        "deliver": "pion:dm:room",
    }
    backend = make_backend(cron=[job])
    async with running(backend) as (app, pilot):
        await open_panel(app, pilot)
        await tab(app, pilot, "cron")
        rows = visible_text(app.screen, "#cron Static")
        assert all(word in rows for word in ("abcdef12", "日报", "every 2h", "09:00:00",
                                             "pion:dm:room"))
        backend.responses["status"] = status(cron=[job | {"state": "paused"}])
        await choose(app, pilot, "暂停", row="日报")
        backend.responses["status"] = status(cron=[job])
        await choose(app, pilot, "恢复", row="日报")
        await choose(app, pilot, "立即运行", row="日报")
        await choose(app, pilot, "删除", row="日报")
        assert "日报" in visible_text(app.screen, "#confirmation")
        assert operations(backend) == [
            ["cron", action, job["id"]] for action in ("pause", "resume", "run")
        ]
        backend.responses["status"] = status(cron=[])
        await choose(app, pilot, "确认")
        assert operations(backend)[-1] == ["cron", "remove", job["id"]]
        assert "还没有定时任务" in visible_text(app.screen, "#cron Static")


async def test_slash_cron():
    backend = make_backend()
    async with running(backend) as (app, pilot):
        await submit(app, pilot, "/cron list")
        await until(pilot, lambda: bool(operations(backend)))
        assert operations(backend) == [["cron", "list"]]
        assert not any(op == "send" for op, _ in backend.requests)
        await submit(app, pilot, '/cron add --schedule "every 2h" --prompt "写日报"')
        await until(pilot, lambda: len(operations(backend)) == 2)
        assert operations(backend)[1] == ["cron", "add", "--schedule", "every 2h",
                                         "--prompt", "写日报"]


async def test_extensions_tab():
    backend = make_backend(
        plugins=[
            {"name": "[bold]hello[/bold]", "version": "1.0", "source": "directory",
             "state": "loaded", "detail": ""},
            {"name": "broken", "version": "2.0", "source": "package",
             "state": "failed", "detail": "登记失败"},
        ],
        mcp=[
            {"name": "local", "state": "connected", "tools": 2, "detail": "已连接"},
            {"name": "[red]remote[/red]", "state": "failed", "tools": 0, "detail": "握手超时"},
        ],
    )
    async with running(backend) as (app, pilot):
        await open_panel(app, pilot)
        await tab(app, pilot, "extensions")
        rows = list(app.screen.query("#extensions Static"))
        labels = [widget.render().plain for widget in rows]
        assert len(labels) == 7
        for label, words in zip(labels, [
            ("插件",), ("[bold]hello[/bold]", "1.0", "已加载"), ("broken", "登记失败"),
            ("MCP",), ("local", "已连接", "2"), ("[red]remote[/red]", "握手超时"),
            ("浏览器", "未安装", "0 个上下文", "不保存登录状态"),
        ], strict=True):
            assert all(word in label for word in words)
        assert all(not widget.render().spans for widget in rows)
        assert not app.screen.query("#extensions Button")


async def test_slash_plugins_and_mcp():
    backend = make_backend()
    async with running(backend) as (app, pilot):
        for index, words in enumerate((
            ["plugins", "list"], ["mcp", "list"],
            ["mcp", "add", "demo", "--header", "Authorization=Bearer ${TOKEN}"],
        ), 1):
            command = "/" + " ".join(f'"{word}"' if " " in word else word for word in words)
            await submit(app, pilot, command)
            await until(pilot, lambda index=index: len(operations(backend)) == index)
            assert operations(backend)[-1] == words
        assert not any(op == "send" for op, _ in backend.requests)


@pytest.mark.parametrize("removed", ["#manage-output", "#extensions-rows"])
async def test_admin_refresh_survives_panel_teardown(removed):
    entered, resume = asyncio.Event(), asyncio.Event()

    class SlowStatusBackend(FakeBackend):
        async def request(self, op, **params):
            if op == "status" and operations(self):
                entered.set()
                await resume.wait()
            return await super().request(op, **params)

    backend = SlowStatusBackend(status=make_backend().responses["status"])
    async with running(backend) as (app, pilot):
        await open_panel(app, pilot)
        panel = app.screen
        backend.responses["status"] = status(pending=[])
        await choose(app, pilot, "批准", row="ABCD")
        async with asyncio.timeout(2):
            await entered.wait()
        # 模拟关闭界面时，面板的子控件先于尚在等待的管理任务被卸载。
        await panel.query_one(removed).remove()
        resume.set()
        await until(pilot, lambda: not panel._working)
        assert operations(backend) == [["pairing", "approve", "telegram", "ABCD"]]
        assert "没有待批准的配对" in visible_text(panel, "#pairing Static")


async def test_panel_renders_media_and_browser_status():
    backend = make_backend(
        media={"image": "服务商/画图", "transcription": None,
               "speech": "服务商/说话", "auto_reply": "voice"},
        browser={"installed": True, "running": True, "contexts": 2, "persist_login": True},
    )
    async with running(backend) as (app, pilot):
        await open_panel(app, pilot)
        await tab(app, pilot, "models")
        models = visible_text(app.screen, "#models Static")
        for row in ("图像生成：服务商/画图", "语音转文字：未配置", "文字转语音：服务商/说话",
                    "自动语音回复：仅回复语音消息"):
            assert row in models
        assert len(app.screen.query("#models Button")) == 2
        await tab(app, pilot, "extensions")
        extensions = visible_text(app.screen, "#extensions Static")
        assert "浏览器：运行中 · 2 个上下文 · 保存登录状态" in extensions
        assert not app.screen.query("#extensions Button")
