import asyncio
import json

import pytest
from fakes.model_server import reply, tool_calls
from test_console_service import ESCAPED_SECRET, Events, client, console, send

from pion_agent.channels.base import Button
from pion_agent.config import update_config
from pion_agent.console import BackendError
from pion_agent.skillhub import Checkout, Records, manage

__all__ = ["client", "console"]


async def test_stream_events_in_order(console, client):
    _, model, gateway, _, _ = console
    backend, events = client
    model.script(tool_calls(("todo_list", '{"action":"list"}')), reply("做好", chunks=["做", "好"]))
    await send(backend, gateway, "列出")
    start, result, end, first, second, finish = events
    assert [event["event"] for event in events] == [
        "tool_start", "tool_result", "tool_end", "text", "text", "finish",
    ]
    assert start["name"] == "todo_list"
    assert start["call_id"] == result["call_id"] == end["call_id"] == "call_0"
    assert "error" not in json.loads(result["output"])
    assert end["ok"] and end["seconds"] >= 0
    assert first["delta"] + second["delta"] == "做好"
    assert finish["note"] is None


async def test_secrets_redacted_in_arguments_and_results(console):
    _, _, _, channel, service = console
    events = Events()
    service.subscribe(events.append_event)
    stream = await channel.start_stream("local")
    for ascii_only in (False, True):
        encoded = json.dumps({"value": ESCAPED_SECRET}, ensure_ascii=ascii_only)
        await stream.on_tool_start("id", "测试", encoded)
        await stream.on_tool_result("id", encoded)
    await stream.on_tool_result("id", ESCAPED_SECRET)
    assert [item.get("arguments", item.get("output")) for item in events] == [
        '{"value": "***"}', '{"value": "***"}', '{"value": "***"}', '{"value": "***"}', "***",
    ]


async def test_tool_result_truncated(console):
    _, _, _, channel, service = console
    events = Events()
    service.subscribe(events.append_event)
    stream = await channel.start_stream("local")
    await stream.on_tool_result("id", "长" * 10000)
    event, = events
    assert event["output"][:4000] == "长" * 4000
    assert event["output"][4000:].startswith("\n")
    assert "10000" in event["output"][4000:]


async def test_prompt_roundtrip(console, client):
    runtime, _, _, _, _ = console
    backend, events = client
    prompt = asyncio.create_task(runtime._services["prompter"].ask(
        ("local", "local"), "继续吗？", [[Button("允许", "yes")]], timeout=3,
    ))
    try:
        async with asyncio.timeout(3):
            while not events:
                await asyncio.sleep(0)
            card, = events
            assert card["event"] == "prompt" and card["text"] == "继续吗？"
            option, = card["options"]
            assert option["label"] == "允许"
            with pytest.raises(BackendError, match="失效"):
                await backend.request("answer", message_id="错误", value=option["value"])
            assert not prompt.done() and events == [card]
            assert await backend.request(
                "answer", message_id=card["message_id"], value=option["value"],
            ) == {}
            assert (await prompt).value == "yes"
            assert len(events) == 2 and events[-1]["event"] == "prompt_closed"
            assert events[-1]["message_id"] == card["message_id"]
            with pytest.raises(BackendError, match="失效"):
                await backend.request(
                    "answer", message_id=card["message_id"], value=option["value"],
                )
    finally:
        prompt.cancel()
        await asyncio.gather(prompt, return_exceptions=True)


async def test_cannot_prompt_without_subscribers(console):
    _, _, _, channel, service = console
    assert not channel.can_prompt
    await channel.send_text("local", "丢弃")
    events = Events()
    unsubscribe = service.subscribe(events.append_event)
    assert channel.can_prompt
    assert events == []
    unsubscribe()
    assert not channel.can_prompt


async def test_two_subscribers_both_receive(console):
    _, _, _, channel, service = console
    first, second = Events(), Events()
    entered, release = asyncio.Event(), asyncio.Event()

    async def slower(event):
        await first.append_event(event)
        if event["text"] == "甲":
            entered.set()
            await release.wait()

    service.subscribe(slower)
    service.subscribe(second.append_event)
    attempts = []

    async def broken(event):
        attempts.append(event)
        raise RuntimeError("测试回调出错")

    service.subscribe(broken)
    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        group.create_task(channel.send_text("local", "甲"))
        await entered.wait()
        group.create_task(channel.send_text("local", "乙"))
        await asyncio.sleep(0)
        release.set()
    assert first == second == [
        {"event": "message", "text": "甲"}, {"event": "message", "text": "乙"},
    ]
    assert attempts == first[:1]


async def test_console_reviews_skill_install_and_upgrade(console, client, monkeypatch, tmp_path):
    runtime, model, gateway, _, _ = console
    backend, events = client
    update_config(runtime.home, "language", "en")
    await runtime.reload()
    skill = tmp_path / "demo"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: Example\n---\n")
    (skill / "guide.md").write_text("Original")
    source = "https://example.invalid/demo.git"

    def fetch(home, requested, *, refresh=False):
        return Checkout(requested, tmp_path / requested.path, ("b" if refresh else "a") * 40)

    monkeypatch.setattr(manage, "fetch_source", fetch)
    for operation, commit, answer, result in (
        ({"action": "install", "source": source}, "a" * 40, "once", "Approved"),
        ({"action": "update", "name": "demo"}, "b" * 40, "deny", "Denied"),
    ):
        events.clear()
        model.script(tool_calls(("skill_manage", json.dumps(operation))), reply("Done"))
        await backend.request("send", text="Review this skill")
        async with asyncio.timeout(3):
            while not (cards := [event for event in events if event["event"] == "prompt"]):
                assert not any(event["event"] == "finish" for event in events), events
                await asyncio.sleep(0)
        [card] = cards
        for expected in (source, commit, "Changed files:", "guide.md", "Repository path: demo"):
            assert expected in card["text"]
        option = next(option for option in card["options"] if option["value"].endswith(":" + answer))
        await backend.request("answer", message_id=card["message_id"], value=option["value"])
        await asyncio.wait_for(gateway.wait_idle(), 3)
        [closed] = [event for event in events if event["event"] == "prompt_closed"]
        assert closed["message_id"] == card["message_id"]
        [tool] = [event for event in events if event["event"] == "tool_result"]
        approval = json.loads(tool["output"])["approval"]
        assert approval["outcome"] == answer
        assert result in approval["result"]
        entry = json.loads((runtime.home.root / "approvals.log").read_text().splitlines()[-1])
        assert (entry["id"], entry["outcome"]) == (approval["id"], answer)
        assert approval["id"] in card["text"]
        assert entry["skill"]["commit"] == commit
        assert entry["skill"]["source"]["url"] == source
        if answer == "once":
            assert Records(runtime.home.skills_dir).get("demo").approval_id == approval["id"]
            (skill / "guide.md").write_text("Changed")
    assert Records(runtime.home.skills_dir).get("demo").commit == "a" * 40
