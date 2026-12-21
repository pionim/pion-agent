from .fake_backend import FakeBackend
from .test_tui_chat import editor, running, submit, until, visible_text


async def test_board_navigation_detail_switch_and_refresh(monkeypatch):
    from pion_agent.tui import kanban

    monkeypatch.setattr(kanban.KanbanScreen, "REFRESH_INTERVAL", 0.2)
    task = {"id": 7, "title": "[发布]", "assignee": "east", "priority": 5, "failures": 1}

    def response(params):
        if params["view"] == "task":
            assert params == {"view": "task", "board": "default", "task_id": 7}
            return {
                "task": task | {"body": "任务正文", "status": "ready"},
                "comments": [{"author": "主人", "body": "测试评论"}],
                "runs": [{"id": 8, "kind": "work", "profile": "east", "status": "crashed",
                          "summary": "异常结束"}],
                "events": [],
            }
        board = params.get("board", "default")
        return {
            "board": board, "boards": ["default", "release"],
            "columns": {"triage": [], "todo": [], "ready": [
                            task | {"id": 6, "title": "另一项"}, task,
                        ] if board == "default" else [],
                        "running": [], "blocked": [], "review": [], "done": []},
        }

    backend = FakeBackend(kanban=response)
    async with running(backend, size=(120, 28)) as (app, pilot):
        await pilot.press("ctrl+k")
        await until(pilot, lambda: "ready (2)" in visible_text(app.screen, "Static"))
        assert "archived" not in visible_text(app.screen, "Static")
        await pilot.press("right", "right", "down", "enter")
        await until(pilot, lambda: "任务正文" in visible_text(app.screen, "Static"))
        detail = visible_text(app.screen, "Static")
        assert all(value in detail for value in ("测试评论", "crashed", "异常结束", "[发布]"))
        await pilot.press("escape")
        await until(pilot, lambda: "ready (2)" in visible_text(app.screen, "Static"))
        await pilot.press("b")
        await until(pilot, lambda: "ready (0)" in visible_text(app.screen, "Static"))
        timer = app.screen._refresh_timer
        timer.pause()
        before = backend.requests.count(("kanban", {"view": "board", "board": "release"}))
        await pilot.press("r")
        assert backend.requests.count(("kanban", {"view": "board", "board": "release"})) == before + 1
        timer.resume()
        before = backend.requests.count(("kanban", {"view": "board", "board": "release"}))
        await until(pilot, lambda: backend.requests.count(
            ("kanban", {"view": "board", "board": "release"})) > before)
        await pilot.press("escape")
        await until(pilot, lambda: app.focused is editor(app))
        before = sum(op == "kanban" for op, _ in backend.requests)
        await pilot.pause(0.3)
        assert sum(op == "kanban" for op, _ in backend.requests) == before


async def test_slash_kanban_opens_board_and_displays_command_output():
    backend = FakeBackend(kanban={"board": "default", "boards": ["default"], "columns": {}})
    async with running(backend) as (app, pilot):
        await submit(app, pilot, "/kanban")
        await until(pilot, lambda: ("kanban", {"view": "board"}) in backend.requests)
        await pilot.press("escape")
        backend.responses["kanban"] = {"code": 1, "output": "看板命令失败"}
        await submit(app, pilot, '/kanban create "a b"')
        await until(pilot, lambda: "看板命令失败" in visible_text(app, "#transcript .notice.error"))
        assert ("kanban", {"view": "command", "line": 'create "a b"'}) in backend.requests
        assert all(op != "send" for op, _ in backend.requests)
