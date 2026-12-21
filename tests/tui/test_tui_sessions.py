from textual.widgets import Input, OptionList

from pion_agent.console import BackendError

from .fake_backend import FakeBackend
from .test_tui_chat import editor, running, submit, until, visible_text

ROWS = [
    {"id": identifier, "created_at": 1_700_000_000 + identifier, "count": count,
     "preview": preview, "current": identifier == 12}
    for identifier, count, preview in [(13, 2, "近来的话"), (12, 4, "现在的话"), (10, 6, "旧话题")]
]


def options(app):
    return app.screen.query_one(OptionList)


def labels(app):
    widget = options(app)
    return [widget.get_option_at_index(i).prompt.plain for i in range(widget.option_count)]


async def open_sessions(app, pilot):
    await pilot.press("f3")
    assert app.screen.__class__.__name__ == "SessionsScreen"
    await pilot.pause()


async def search(app, pilot, value):
    field = app.screen.query_one(Input)
    field.focus()
    field.value = value
    await pilot.press("enter")


async def test_list_and_switch():
    backend = FakeBackend(sessions={"sessions": ROWS}, switch={}, history={
        "session_id": 12, "messages": [{"role": "user", "text": "原来的记录"}],
    })
    async with running(backend) as (app, pilot):
        await open_sessions(app, pilot)
        rows = labels(app)
        assert len(rows) == 3
        for label, row in zip(rows, ROWS, strict=True):
            assert row["preview"] in label and f"{row['count']} 条消息" in label
            assert "2023-11-" in label
            assert ("当前" in label) == row["current"]
        backend.responses["history"] = {
            "session_id": 10, "messages": [
                {"role": "user", "text": "切换后的记录"},
                {"role": "tool", "name": "terminal", "text": "", "ok": False,
                 "arguments": '{"command":"false"}'},
            ],
        }
        start = len(backend.requests)
        options(app).focus()
        await pilot.press("end", "enter")
        await until(pilot, lambda: "切换后的记录" in visible_text(app, "#transcript Static"))
        assert backend.requests[start:start + 2] == [("switch", {"session_id": 10}), ("history", {})]
        assert "原来的记录" not in visible_text(app, "#transcript Static")
        assert visible_text(app, ".tool-summary") == '▸ terminal {"command":"false"}  ✗'
        assert not app.query(".tool-details")
        assert "#10" in visible_text(app, "#title")
        assert app.focused is editor(app)


async def test_search():
    backend = FakeBackend(sessions={"sessions": ROWS})
    async with running(backend) as (app, pilot):
        await open_sessions(app, pilot)
        backend.responses["sessions"] = {"sessions": [ROWS[2] | {"snippet": "命中片段：日志"}]}
        await search(app, pilot, "日志")
        assert backend.requests[-1] == ("sessions", {"query": "日志"})
        result, = labels(app)
        assert "命中片段：日志" in result
        backend.responses["sessions"] = {"sessions": ROWS}
        await search(app, pilot, "")
        assert backend.requests[-1] == ("sessions", {})
        assert len(labels(app)) == 3
        await pilot.press("escape")
        assert app.focused is editor(app)


async def test_switch_refused_while_busy():
    backend = FakeBackend(sessions={"sessions": ROWS}, switch=BackendError("有轮次正在进行"))
    async with running(backend) as (app, pilot):
        await open_sessions(app, pilot)
        screen = app.screen
        start = len(backend.requests)
        options(app).focus()
        await pilot.press("end", "enter")
        assert backend.requests[start:] == [("switch", {"session_id": 10})]
        assert app.screen is screen
        assert "有轮次正在进行" in visible_text(screen, "#sessions-message.error")
        assert len(labels(app)) == 3


async def test_slash_sessions_with_keyword():
    backend = FakeBackend(sessions={"sessions": [ROWS[0] | {"snippet": "[bold]日志[/bold]"}]})
    async with running(backend) as (app, pilot):
        await submit(app, pilot, "/sessions 日志")
        assert app.screen.__class__.__name__ == "SessionsScreen"
        assert app.screen.query_one(Input).value == "日志"
        assert ("sessions", {"query": "日志"}) in backend.requests
        option = options(app).get_option_at_index(0)
        assert "[bold]日志[/bold]" in option.prompt.plain and not option.prompt.spans
        assert not any(op == "send" for op, _ in backend.requests)


async def test_empty_states():
    backend = FakeBackend(sessions={"sessions": []})
    async with running(backend) as (app, pilot):
        await open_sessions(app, pilot)
        assert "没有历史会话" in visible_text(app.screen, "#sessions-message")
        assert labels(app) == []
        await search(app, pilot, "不存在")
        assert "没有匹配的会话" in visible_text(app.screen, "#sessions-message")
        assert labels(app) == []
