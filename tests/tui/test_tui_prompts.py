import pytest

from pion_agent.console import BackendError

from .fake_backend import FakeBackend
from .test_tui_chat import editor, running, submit, visible_text


async def prompt(backend, message_id="p1", text="请选择"):
    await backend.emit({
        "event": "prompt", "message_id": message_id, "text": text,
        "options": [{"label": f"选项 {i}", "value": f"value-{i}"} for i in range(1, 5)],
    })


async def close(backend, message_id="p1", text="已完成"):
    await backend.emit({"event": "prompt_closed", "message_id": message_id, "text": text})


def answers(backend):
    return [params for op, params in backend.requests if op == "answer"]


async def test_prompt_card_answer():
    backend = FakeBackend()
    async with running(backend) as (app, pilot):
        await prompt(backend)
        await pilot.pause()
        assert app.focused.has_class("prompt-card")
        assert "请选择" in visible_text(app, ".prompt-card Static")
        await pilot.press("down", "enter")
        assert answers(backend) == [{"message_id": "p1", "value": "value-2"}]
        await close(backend)
        await pilot.pause()
        assert not app.query(".prompt-card")
        assert "已完成" in visible_text(app, ".notice")
        assert app.focused is editor(app)


@pytest.mark.parametrize("number", ["1", "2", "3", "4"])
async def test_prompt_number_keys(number):
    backend = FakeBackend()
    async with running(backend) as (_app, pilot):
        await prompt(backend)
        await pilot.pause()
        await pilot.press(number)
        assert answers(backend) == [{"message_id": "p1", "value": f"value-{number}"}]


@pytest.mark.parametrize("reason", ["已在别处处理", "已超时"])
async def test_prompt_closed_elsewhere(reason):
    backend = FakeBackend()
    async with running(backend) as (app, pilot):
        await prompt(backend)
        await close(backend, text=reason)
        await pilot.pause()
        assert not app.query(".prompt-card")
        assert reason in visible_text(app, ".notice")
        await pilot.press("1", "enter")
        assert answers(backend) == []


async def test_answer_failure_keeps_card_consistent():
    backend = FakeBackend(answer=BackendError("这条请求已失效"))
    async with running(backend) as (app, pilot):
        await prompt(backend)
        await pilot.pause()
        await pilot.press("enter")
        assert answers(backend) == [{"message_id": "p1", "value": "value-1"}]
        assert "这条请求已失效" in visible_text(app, ".notice.error")
        assert not app.query(".prompt-card") and app.focused is editor(app)


async def test_two_prompts_queue():
    backend = FakeBackend()
    async with running(backend) as (app, pilot):
        await prompt(backend, text="第一个问题")
        await prompt(backend, "p2", "第二个问题")
        await pilot.pause()
        assert "第一个问题" in visible_text(app, ".prompt-card Static")
        assert "第二个问题" not in visible_text(app, ".prompt-card Static")
        await pilot.press("1", "2")
        assert answers(backend) == [{"message_id": "p1", "value": "value-1"}]
        await close(backend)
        await pilot.pause()
        assert "第二个问题" in visible_text(app, ".prompt-card Static")
        await pilot.press("3")
        assert answers(backend) == [
            {"message_id": "p1", "value": "value-1"},
            {"message_id": "p2", "value": "value-3"},
        ]


async def test_text_reply_to_clarify():
    backend = FakeBackend()
    async with running(backend) as (app, pilot):
        await prompt(backend)
        await pilot.press("tab")
        assert app.focused is editor(app)
        await submit(app, pilot, "我有别的想法")
        assert ("send", {"text": "我有别的想法"}) in backend.requests
        assert answers(backend) == []
        assert app.query(".prompt-card")
