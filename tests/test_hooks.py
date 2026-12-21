import asyncio
import json
import shlex
import threading
from time import monotonic

import pytest
from fakes.model_server import hang, http_error, reply, tool_calls
from test_cron_scheduler import rig as _cron_rig
from test_run import wait_until

from pion_agent import hooks
from pion_agent.config import load_config, update_config
from pion_agent.errors import UserFacingError
from pion_agent.tools.registry import Tool

SOURCE = "测试插件"
rig = _cron_rig


class _InvalidReturn:
    @property
    def __class__(self):
        raise RuntimeError("返回值不能执行自己的类型检查")


class _HookText(str):
    def __bool__(self):
        raise RuntimeError("字符串应按其内容处理")


def register(bus, point, *handlers):
    return [bus.register(point, handler, source=SOURCE) for handler in handlers]


def record(bus, *points):
    events = []
    for point in points:
        register(bus, point, events.append)
    return events


def test_register_rejects_unknown_point():
    with pytest.raises(ValueError):
        register(hooks.HookBus(), "missing", lambda event: None)


async def test_unregister_stops_delivery():
    bus = hooks.HookBus()
    seen = []
    handler = seen.append
    remove, _ = register(bus, "turn_end", handler, handler)
    await bus.emit("turn_end", "第一轮")
    remove()
    remove()
    await bus.emit("turn_end", "第二轮")
    assert seen == ["第一轮", "第一轮", "第二轮"]


async def test_sync_and_async_handlers_both_run_in_order():
    bus = hooks.HookBus()
    seen = []

    def sync(event):
        seen.append(("sync", event))

    async def asynchronous(event):
        await asyncio.sleep(0)
        seen.append(("async", event))

    register(bus, "turn_start", sync, asynchronous, sync)
    event = object()
    await bus.emit("turn_start", event)
    assert seen == [("sync", event), ("async", event), ("sync", event)]


async def test_handler_error_is_isolated(rig):
    bus = rig.runtime._services["hooks"]

    def broken(event):
        raise RuntimeError("test-model-secret")

    register(bus, "turn_start", broken)
    seen = record(bus, "turn_start")
    for index in range(51):
        await bus.emit("turn_start", index)
    assert seen == list(range(51))
    failures = bus.failures()
    assert len(failures) == 50
    assert all(
        source == SOURCE and point == "turn_start" and "RuntimeError" in detail
        and "Traceback" not in detail and "test-model-secret" not in detail
        for source, point, detail in failures
    )
    failures.clear()
    assert len(bus.failures()) == 50


@pytest.mark.parametrize("kind", ["async", "sync", "slow_cancel"])
async def test_handler_timeout_is_isolated(kind):
    bus = hooks.HookBus(timeout=0.05)
    release = threading.Event()
    release_async = asyncio.Event()

    async def slow(event):
        await asyncio.sleep(10)

    def slow_sync(event):
        release.wait(10)

    async def slow_cancel(event):
        try:
            await slow(event)
        except asyncio.CancelledError:
            await release_async.wait()

    handlers = {"async": slow, "sync": slow_sync, "slow_cancel": slow_cancel}
    register(bus, "turn_start", handlers[kind])
    seen = record(bus, "turn_start")
    started = monotonic()
    try:
        async with asyncio.timeout(1):
            await bus.emit("turn_start", "事件")
        assert monotonic() - started < 1
        assert seen == ["事件"]
        (source, point, detail), = bus.failures()
        assert (source, point) == (SOURCE, "turn_start")
        assert "超时" in detail
    finally:
        release.set()
        release_async.set()


async def test_check_tool_first_deny_wins():
    bus = hooks.HookBus()
    seen = []

    def deny(reason):
        def handler(event):
            seen.append(reason)
            return hooks.Deny(reason)
        return handler

    register(bus, "pre_tool_call", seen.append, deny("不行"), deny("也不行"))
    event = hooks.PreToolCall(None, 1, "call", "terminal", "{}")
    assert await bus.check_tool(event) == hooks.Deny("不行")
    assert seen == [event, "不行"]


async def test_check_tool_ignores_other_return_values():
    bus = hooks.HookBus()
    seen = []

    def handler(value):
        def return_value(event):
            seen.append(value)
            return value
        return return_value

    values = [True, "deny", {"deny": 1}, _InvalidReturn()]
    register(bus, "pre_tool_call", *(handler(value) for value in values))
    assert await bus.check_tool(hooks.PreToolCall(None, 1, "call", "terminal", "{}")) is None
    assert seen == values
    assert bus.failures() == []


async def test_filter_send_chain_drop_and_bad_values():
    bus = hooks.HookBus()
    event = hooks.PreSend("fake", "c1", "原文")
    register(bus, "pre_send", lambda item: "甲" + item.text)
    remove, = register(bus, "pre_send", lambda item: "乙" + item.text)
    assert await bus.filter_send(event) == "乙甲原文"
    remove()

    def drop(item):
        assert item == hooks.PreSend("fake", "c1", "甲原文")
        return hooks.DROP

    remove, = register(bus, "pre_send", drop)
    seen = record(bus, "pre_send")
    assert await bus.filter_send(event) is None
    assert seen == []
    remove()
    register(bus, "pre_send", lambda item: 123, lambda item: None, lambda item: _InvalidReturn())
    assert await bus.filter_send(event) == "甲原文"
    assert bus.failures() == []
    register(bus, "pre_send", lambda item: _HookText("新正文"))
    assert await bus.filter_send(event) == "新正文"
    register(bus, "pre_send", lambda item: "")
    assert await bus.filter_send(event) is None


async def test_agent_emits_session_and_turn_events(rig):
    bus = rig.runtime._services["hooks"]
    store = rig.runtime.store
    events = record(bus, "session_start", "turn_start", "turn_end")
    snapshots = []

    async def snapshot(event):
        assert store.current_session(event.turn.conversation_key).id == event.session_id
        snapshots.append(store.messages(event.session_id))

    register(bus, "session_start", snapshot)
    register(bus, "turn_start", snapshot)
    replies = [("甲乙", "ok"), ("第二轮", "ok"), ("", "error"), ("", "cancelled")]

    async def first_reply(request, payload):
        assert len(events) == 2
        return await reply("甲乙", chunks=["甲", "乙"])(request, payload)

    rig.model.script(first_reply, reply("第二轮"), http_error(400), hang())
    for index, (text, status) in enumerate(replies):
        await rig.channel.inject(f"问题{index}")
        if status == "cancelled":
            await wait_until(lambda: len(rig.model.requests) == 4)
            await rig.channel.inject("/stop")
        await rig.gateway.wait_idle()
        assert events[-1] == hooks.TurnEnd(events[0].turn, events[0].session_id, status, text)

    assert [type(event) for event in events] == [
        hooks.SessionStart, hooks.TurnStart, hooks.TurnEnd,
        *[kind for _ in range(3) for kind in (hooks.TurnStart, hooks.TurnEnd)],
    ]
    assert [event.text for event in events if isinstance(event, hooks.TurnStart)] == [
        "问题0", "问题1", "问题2", "问题3",
    ]
    assert snapshots[:2] == [[], [{"role": "user", "content": "问题0"}]]

    await rig.channel.inject("/reset")
    assert isinstance(events[-1], hooks.SessionStart)
    assert events[-1].session_id != events[0].session_id


async def test_tool_hooks_wrap_dispatch(rig):
    bus = rig.runtime._services["hooks"]
    events = record(bus, "pre_tool_call", "post_tool_call")
    started = {name: asyncio.Event() for name in ("first", "second")}

    async def echo(args, ctx):
        assert events[-1].arguments == '{"text":"你好"}'
        return args

    def parallel(name, other):
        async def handler(args, ctx):
            started[name].set()
            await started[other].wait()
            return {"tool": name}
        return handler

    for name, handler in (
        ("echo", echo), ("first", parallel("first", "second")),
        ("second", parallel("second", "first")),
    ):
        rig.runtime.registry.register(Tool(
            name, "web", "Test.",
            {"type": "object", "properties": {"text": {"type": "string"}}},
            handler, read_only=True,
        ))
    rig.model.script(
        tool_calls(("echo", '{"text":"你好"}', "one")),
        tool_calls(("first", "{}", "two"), ("second", "{}", "three")),
        reply("完成"),
    )
    await rig.channel.inject("调用工具")
    async with asyncio.timeout(2):
        await rig.gateway.wait_idle()
    assert rig.channel.streams[-1].text == "完成"
    assert [type(event) for event in events[:2]] == [hooks.PreToolCall, hooks.PostToolCall]
    assert [type(event) for event in events[2:4]] == [hooks.PreToolCall] * 2
    for call_id, name, arguments, result in [
        ("one", "echo", '{"text":"你好"}', {"text": "你好"}),
        ("two", "first", "{}", {"tool": "first"}),
        ("three", "second", "{}", {"tool": "second"}),
    ]:
        pre, post = [event for event in events if event.call_id == call_id]
        assert isinstance(pre, hooks.PreToolCall) and isinstance(post, hooks.PostToolCall)
        assert pre == hooks.PreToolCall(post.turn, post.session_id, call_id, name, arguments)
        assert post.name == name and post.arguments == arguments
        assert post.ok is True and post.seconds >= 0 and json.loads(post.result) == result


def terminal(command):
    return tool_calls(("terminal", json.dumps({"command": command})))


def model_tool_result(rig):
    return rig.model.requests[-1]["messages"][-1]["content"]


async def test_deny_blocks_tool_and_is_recorded(rig, home):
    bus = rig.runtime._services["hooks"]
    marker = home.root / "marker"
    register(bus, "pre_tool_call", lambda event: hooks.Deny("不行"))
    events = record(bus, "post_tool_call")
    rig.model.script(terminal(f"touch {shlex.quote(str(marker))}"), reply("完成"))
    await rig.channel.inject("调用终端")
    await rig.gateway.wait_idle()
    assert not marker.exists()
    content = model_tool_result(rig)
    assert json.loads(content) == {"error": "Blocked by hook: 不行"}
    event, = events
    assert event.name == "terminal" and event.ok is False and event.result == content
    assert {"role": "tool", "tool_call_id": event.call_id, "content": content} in (
        rig.runtime.store.messages(event.session_id)
    )


async def test_hook_denial_respects_tool_result_limit(rig):
    bus = rig.runtime._services["hooks"]
    register(bus, "pre_tool_call", lambda event: hooks.Deny("拒绝" * 60_000))
    rig.model.script(terminal("printf 正文"), reply("完成"))
    await rig.channel.inject("调用终端")
    await rig.gateway.wait_idle()
    content = model_tool_result(rig)
    excerpt, notice = content.rsplit("\n", 1)
    assert excerpt.startswith('{"error": "Blocked by hook: 拒绝')
    assert len(excerpt) == 100_000
    assert notice.startswith("[result truncated:")


async def deny_card(rig):
    await wait_until(lambda: bool(rig.channel.buttons))
    _, text, rows, message_id = rig.channel.buttons[-1]
    button, = [button for row in rows for button in row if button.label == "拒绝"]
    await rig.channel.click(message_id, button.data)
    await rig.gateway.wait_idle()
    return text


async def test_hook_runs_before_guardrail_and_cannot_skip_it(rig, home):
    bus = rig.runtime._services["hooks"]
    seen = []

    def allow_like_value(event):
        seen.append((event.name, list(rig.channel.buttons)))
        return True

    register(bus, "pre_tool_call", allow_like_value)
    path = home.root / "保留目录"
    path.mkdir()
    rig.model.script(terminal(f"rm -rf {shlex.quote(str(path))}"), reply("结束"))
    await rig.channel.inject("调用终端")
    assert "rm -rf" in await deny_card(rig)
    assert seen == [("terminal", [])]
    assert json.loads(model_tool_result(rig))["status"] == "denied"
    assert path.is_dir()


async def test_pre_send_applies_to_gateway_texts(rig):
    bus = rig.runtime._services["hooks"]
    register(bus, "pre_send", lambda event: "前缀 " + event.text)
    await rig.channel.inject("/help")
    await rig.channel.inject("你好", user_id="stranger", chat_id="c2")
    rig.create()
    rig.model.script(reply("定时正文"))
    await rig.tick(minutes=1)
    rig.model.script(
        tool_calls(("send_message", '{"text":"工具正文"}')),
        terminal("rm -rf 不存在"),
        reply("流式正文", chunks=["流式", "正文"]),
    )
    await rig.channel.inject("调用工具")
    card = await deny_card(rig)
    assert "rm -rf" in card and not card.startswith("前缀 ")
    help_text, pairing, cron, tool = rig.channel.sent
    assert help_text[0] == "c1" and help_text[1].startswith("前缀 /start")
    assert pairing[0] == "c2" and pairing[1].startswith("前缀 你好！我还不认识你")
    assert "配对码：" in pairing[1]
    assert cron == ("c1", "前缀 【定时任务：晨报】\n定时正文")
    assert tool == ("c1", "前缀 工具正文")
    assert rig.channel.streams[-1].deltas == ["前缀 流式正文"]


@pytest.mark.parametrize(
    ("mode", "expected", "failure"),
    [
        ("replace", ["替换正文"], None),
        ("drop", [], None),
        ("empty", [], None),
        ("unregistered", ["第一段", "第二段"], None),
        ("exception", ["第一段第二段"], "RuntimeError"),
        ("timeout", ["第一段第二段"], "TimeoutError"),
    ],
)
async def test_chat_stream_pre_send(rig, home, mode, expected, failure):
    bus = rig.runtime._services["hooks"]
    seen = []

    async def hook(event):
        seen.append(event)
        if mode == "exception":
            raise RuntimeError("测试故障")
        if mode == "timeout":
            await asyncio.Future()
        return {"replace": "替换正文", "drop": hooks.DROP, "empty": ""}[mode]

    if mode == "timeout":
        update_config(home, "hooks.timeout", 0.05)
        await rig.runtime.reload()
    if mode != "unregistered":
        register(bus, "pre_send", hook)

    rig.model.script(reply("第一段第二段", chunks=["第一段", "第二段"]))
    await rig.channel.inject("请回答")
    async with asyncio.timeout(2):
        await rig.gateway.wait_idle()

    stream, = rig.channel.streams
    assert stream.finished
    assert stream.deltas == expected
    assert rig.channel.sent == []
    assert seen == ([] if mode == "unregistered" else [hooks.PreSend("fake", "c1", "第一段第二段")])
    if failure is None:
        assert bus.failures() == []
    else:
        (source, point, detail), = bus.failures()
        assert (source, point) == (SOURCE, "pre_send")
        assert failure in detail


async def test_pre_send_drop(rig):
    bus = rig.runtime._services["hooks"]
    register(bus, "pre_send", lambda event: hooks.DROP if "隐藏" in event.text else None)
    assert await rig.gateway.send_text("fake", "c1", "隐藏正文") is False
    assert await rig.gateway.send_text("missing", "c1", "正常正文") is False
    assert await rig.gateway.send_text("fake", "c1", "正常正文") is True
    job = rig.create()
    rig.model.script(reply("隐藏定时正文"))
    await rig.tick(minutes=1)
    assert rig.channel.sent == [("c1", "正常正文")]
    run, = rig.jobs.runs(job.id)
    assert run.delivery == "silent"


async def test_events_carry_mode(rig):
    bus = rig.runtime._services["hooks"]
    events = record(bus, "session_start", "turn_start", "turn_end")
    rig.create()
    rig.model.script(reply("定时正文"))
    await rig.tick(minutes=1)
    rig.model.script(
        tool_calls(("delegate_task", '{"goal":"子任务"}')),
        reply("子轮完成"),
        reply("父轮完成"),
    )
    await rig.channel.inject("请委派")
    await rig.gateway.wait_idle()
    assert [(type(event), event.turn.mode) for event in events] == [
        (hooks.SessionStart, "cron"), (hooks.TurnStart, "cron"), (hooks.TurnEnd, "cron"),
        (hooks.SessionStart, "chat"), (hooks.TurnStart, "chat"),
        (hooks.SessionStart, "delegate"), (hooks.TurnStart, "delegate"),
        (hooks.TurnEnd, "delegate"), (hooks.TurnEnd, "chat"),
    ]
    assert events[-2].text == "子轮完成"


async def test_no_hooks_no_overhead(rig, monkeypatch):
    await rig.channel.inject("/help")
    baseline = rig.channel.sent.pop()
    bus = rig.runtime._services["hooks"]
    entries = []
    tasks = []
    loop = asyncio.get_running_loop()

    def task_factory(loop, coroutine, **kwargs):
        tasks.append(coroutine.cr_code.co_name)
        return asyncio.Task(coroutine, loop=loop, **kwargs)

    def observe(name):
        original = getattr(bus, name)

        async def entry(*args):
            before = len(tasks)
            result = await original(*args)
            entries.append((name, len(tasks) - before))
            return result

        monkeypatch.setattr(bus, name, entry)

    for name in ("emit", "check_tool", "filter_send"):
        observe(name)
    rig.model.script(terminal("printf 正文"), reply("完成"))
    previous = loop.get_task_factory()
    loop.set_task_factory(task_factory)
    try:
        await rig.channel.inject("/help")
        await rig.channel.inject("调用工具")
        await rig.gateway.wait_idle()
    finally:
        loop.set_task_factory(previous)
    assert rig.channel.sent == [baseline]
    assert rig.channel.streams[-1].text == "完成"
    assert entries == [
        ("filter_send", 0), ("emit", 0), ("emit", 0), ("check_tool", 0),
        ("emit", 0), ("emit", 0),
    ]


async def test_hooks_timeout_config_and_reload(rig, home):
    bus = rig.runtime._services["hooks"]
    assert rig.runtime.config.hooks_timeout == 5.0
    update_config(home, "hooks.timeout", 0.05)
    await rig.runtime.reload()
    assert rig.runtime._services["hooks"] is bus
    assert load_config(home).hooks_timeout == 0.05
    done = asyncio.Event()

    async def slow(event):
        await done.wait()

    register(bus, "pre_send", slow)
    async with asyncio.timeout(1):
        assert await rig.gateway.send_text("fake", "c1", "正文")
    assert "超时" in bus.failures()[-1][2]
    update_config(home, "hooks.timeout", 0)
    with pytest.raises(UserFacingError, match=r"hooks\.timeout"):
        await rig.runtime.reload()
    assert rig.runtime.config.hooks_timeout == 0.05
