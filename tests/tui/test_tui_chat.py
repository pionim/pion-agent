import asyncio
from contextlib import asynccontextmanager

import pytest
from textual.events import Paste
from textual.widgets import Markdown, Static, TextArea

from pion_agent.console import BackendError

from .fake_backend import FakeBackend


def make_app(factory):
    from pion_agent.tui import app

    return app.ChatApp(factory)


async def until(pilot, condition):
    async with asyncio.timeout(2):
        while not condition():
            await pilot.pause()


@asynccontextmanager
async def running(backend, *, size=(80, 24)):
    async def factory():
        return backend

    app = make_app(factory)
    async with app.run_test(size=size) as pilot:
        await until(pilot, lambda: not editor(app).disabled)
        yield app, pilot


def editor(app):
    return app.query_one("#input", TextArea)


def visible_text(app, selector):
    return "\n".join(widget.render().plain for widget in app.query(selector).results(Static)
                     if widget.visible and widget.display)


def markdown_text(app):
    return "\n".join(
        block.render().plain
        for markdown in app.query(Markdown)
        for block in markdown.children
    )


async def submit(app, pilot, text):
    editor(app).focus()
    editor(app).load_text(text)
    await pilot.press("enter")


async def test_startup_shows_history_and_status():
    backend = FakeBackend(history={"session_id": 12, "messages": [
        {"role": "user", "text": "历史问题"},
        {"role": "assistant", "text": "**历史回复**"},
        {"role": "tool", "name": "read_file", "text": "", "ok": True,
         "arguments": '{"path":\n    "' + "文件" * 45 + '"}'},
    ]})
    async with running(backend) as (app, pilot):
        await until(pilot, lambda: "历史回复" in markdown_text(app))
        assert "历史问题" in visible_text(app, "#transcript Static")
        label = '▸ read_file {"path": "' + "文件" * 34 + "文…"
        assert visible_text(app, ".tool-summary") == label + "  ✓"
        assert not app.query(".tool-details")
        await tool(backend, "live", '{"path":\n    "' + "文件" * 45 + '"}', "实时结果")
        assert visible_text(app, ".tool-summary").splitlines() == [
            label + "  ✓", label + "  ✓ 0.2s",
        ]
        assert "gpt-x" in visible_text(app, "#title")
        assert "#12" in visible_text(app, "#title")
        assert "主人" in visible_text(app, "#owner")
        footer = visible_text(app, "#status")
        assert all(word in footer for word in ("Pion IM ●", "Telegram ○", "飞书 ✗", "待批准配对 1"))


async def test_send_and_stream():
    backend = FakeBackend()
    async with running(backend) as (app, pilot):
        await submit(app, pilot, "你好")
        assert ("send", {"text": "你好"}) in backend.requests
        assert "回复中" in visible_text(app, "#status")
        for seconds in (0, 10):
            status = f"思考中…（{seconds} 秒）"
            await backend.emit({"event": "reasoning", "text": status})
            await until(pilot, lambda status=status: status in visible_text(app, "#status"))
        for delta in ("第一段", "第二段", "第三段"):
            await backend.emit({"event": "text", "delta": delta})
        await until(pilot, lambda: "思考中" not in visible_text(app, "#status"))
        await backend.emit({"event": "finish", "note": None})
        await until(pilot, lambda: markdown_text(app) == "第一段第二段第三段")
        assert "回复中" not in visible_text(app, "#status")


async def tool(backend, call_id, arguments, output, ok=True):
    await backend.emit({"event": "tool_start", "call_id": call_id,
                        "name": "read_file", "arguments": arguments})
    await backend.emit({"event": "tool_result", "call_id": call_id, "output": output})
    await backend.emit({"event": "tool_end", "call_id": call_id, "ok": ok, "seconds": 0.2})


async def test_tool_line_expand():
    backend = FakeBackend()
    async with running(backend) as (app, pilot):
        arguments = '{"path":"' + "文件" * 45 + '"}'
        await tool(backend, "first", arguments, "完整的输出")
        await tool(backend, "second", "失败参数", "失败输出", False)
        await pilot.pause()
        summaries = visible_text(app, ".tool-summary")
        assert "✓ 0.2s" in summaries and "✗ 0.2s" in summaries
        assert "完整的输出" not in visible_text(app, ".tool-details")
        app.query_one(".tool-summary").focus()
        await pilot.press("enter")
        details = visible_text(app, ".tool-details")
        assert arguments in details and "完整的输出" in details


async def test_markup_and_escapes_shown_literally():
    backend = FakeBackend()
    markers = "[red]x[/red] [link=http://a]b[/link]"
    control = "\x1b[31m\x1b]8;;http://a\x07\x1b[2J\x9b2J"
    unsafe = f"{markers} {control}<b>原始 HTML</b> [外链](https://example.invalid)"
    async with running(backend) as (app, pilot):
        # OSC 和 CSI 跨包时也须按完整序列处理。
        split = unsafe.index("\x1b]") + 3
        await backend.emit({"event": "text", "delta": unsafe[:split]})
        await backend.emit({"event": "text", "delta": unsafe[split:]})
        await backend.emit({"event": "finish", "note": None})
        await tool(backend, "one", unsafe, unsafe)
        await backend.emit({"event": "message", "text": unsafe})
        await until(pilot, lambda: "原始 HTML" in markdown_text(app))
        app.query_one(".tool-summary").focus()
        await pilot.press("enter")
        rendered = [markdown_text(app), visible_text(app, ".tool-details"),
                    visible_text(app, ".notice")]
        assert all(markers in part and "<b>原始 HTML</b>" in part for part in rendered)
        assert rendered[1].count(markers) == 2
        assert all(char not in "".join(rendered) for char in ("\x1b", "\x07", "\x9b", "[2J"))
        for selector in ("Markdown > *", ".tool-details", ".notice"):
            for widget in app.query(selector):
                assert not any(span.style for span in widget.render().spans)


async def test_long_single_line_reply():
    backend = FakeBackend()
    async with asyncio.timeout(5), running(backend) as (app, pilot):
        for _ in range(100):
            await backend.emit({"event": "text", "delta": "字" * 500})
        await backend.emit({"event": "finish", "note": None})
        await until(pilot, lambda: markdown_text(app) == "字" * 50_000)


async def test_multiline_and_paste():
    backend = FakeBackend()
    async with running(backend) as (app, pilot):
        editor(app).load_text("起始")
        await pilot.press("end", "ctrl+j")
        assert editor(app).text == "起始\n"
        assert not any(op == "send" for op, _ in backend.requests)
        editor(app).clear()
        pasted = "\n".join(f"第 {index} 行" for index in range(100)) + "\n"
        editor(app).post_message(Paste(pasted))
        await pilot.pause()
        assert editor(app).text == pasted
        await pilot.press("enter")
        assert [params for op, params in backend.requests if op == "send"] == [{"text": pasted}]


async def test_interrupt_and_quit_keys(monkeypatch):
    backend = FakeBackend()
    async with running(backend) as (app, pilot):
        from pion_agent.tui import app as app_module

        now = 10.0
        monkeypatch.setattr(app_module, "monotonic", lambda: now)
        await submit(app, pilot, "开始")
        await pilot.press("escape", "ctrl+c")
        assert backend.requests.count(("send", {"text": "/stop"})) == 2
        await backend.emit({"event": "finish", "note": "已中断"})
        await pilot.press("ctrl+c")
        assert app.is_running and "再按一次退出" in visible_text(app, "#banner")
        now += 2.01
        await pilot.press("ctrl+c")
        assert app.is_running
        now += 1.99
        await pilot.press("ctrl+c")
    assert app.return_code == 0 and backend.closed.is_set()
    async with running(FakeBackend()) as (app, pilot):
        await submit(app, pilot, "/exit")
    assert app.return_code == 0


async def test_input_history():
    backend = FakeBackend()
    async with running(backend) as (app, pilot):
        await submit(app, pilot, "第一条")
        await submit(app, pilot, "第二条")
        for key, expected in (("up", "第二条"), ("up", "第一条"),
                              ("down", "第二条"), ("down", "")):
            await pilot.press(key)
            assert editor(app).text == expected


async def test_admin_slash_commands():
    backend = FakeBackend(admin={"code": 0, "output": "批准成功"})
    async with running(backend) as (app, pilot):
        await submit(app, pilot, "/pairing   approve pion ABCD --owner")
        assert ("admin", {"argv": ["pairing", "approve", "pion", "ABCD", "--owner"]}) in backend.requests
        assert "批准成功" in visible_text(app, ".notice")
        backend.responses["admin"] = {"code": 1, "output": "批准失败"}
        await submit(app, pilot, "/owner list")
        assert "批准失败" in visible_text(app, ".notice.error")
        await submit(app, pilot, "/reset")
        assert ("send", {"text": "/reset"}) in backend.requests
        await submit(app, pilot, "/new")
        assert ("send", {"text": "/new"}) in backend.requests
        assert "回复中" not in visible_text(app, "#status")
        await submit(app, pilot, "/no-such")
        assert ("send", {"text": "/no-such"}) in backend.requests
        assert "回复中" not in visible_text(app, "#status")
        previous = backend.requests[:]
        await submit(app, pilot, "/help")
        assert backend.requests == previous
        assert all(cmd in visible_text(app, ".notice") for cmd in ("/exit", "/model", "/compress", "/new"))


@pytest.mark.parametrize("exit_key", ["ctrl+d", "/exit"])
async def test_disconnect_and_reconnect(exit_key):
    first, second = FakeBackend(), FakeBackend(history={
        "session_id": 12, "messages": [{"role": "user", "text": "重连后的历史"}],
    })
    release = asyncio.Event()
    calls = 0

    async def factory():
        nonlocal calls
        calls += 1
        if calls == 1:
            return first
        await release.wait()
        return second

    app = make_app(factory)
    async with app.run_test() as pilot:
        await until(pilot, lambda: not editor(app).disabled)
        first.drop()
        await until(pilot, lambda: calls == 2)
        assert "网关已断开，正在重连…" in visible_text(app, "#banner")
        assert editor(app).disabled
        release.set()
        await until(pilot, lambda: not editor(app).disabled)
        assert "正在重连" not in visible_text(app, "#banner")
        assert "重连后的历史" in visible_text(app, "#transcript Static")
        release.clear()
        second.drop()
        await until(pilot, lambda: calls == 3)
        if exit_key == "/exit":
            await pilot.press("slash", "e", "x", "i", "t", "enter")
        else:
            await pilot.press(exit_key)
    assert app.return_code == 0 and second.closed.is_set()


async def test_request_error_is_shown():
    backend = FakeBackend(send=BackendError("请求被拒绝"))
    async with running(backend) as (app, pilot):
        await submit(app, pilot, "测试")
        assert "请求被拒绝" in visible_text(app, ".notice.error")
        assert app.is_running and "回复中" not in visible_text(app, "#status")


async def test_narrow_terminal_and_wide_chars():
    backend = FakeBackend()
    async with running(backend, size=(20, 10)) as (app, pilot):
        await submit(app, pilot, "中文🙂")
        assert ("send", {"text": "中文🙂"}) in backend.requests
        await backend.emit({"event": "text", "delta": "**收到🙂**"})
        await backend.emit({"event": "finish", "note": None})
        await until(pilot, lambda: markdown_text(app) == "收到🙂")
        assert editor(app).region.height > 0
