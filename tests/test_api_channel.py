import asyncio
import json
import logging
import shlex
from dataclasses import replace

import httpx
import pytest
from fakes.channel import FakeChannel
from fakes.model_server import FakeModelServer, http_error, reply, tool_calls
from test_api_server import Handler, bearer, messages
from test_approval import click
from test_gateway import approve
from test_run import configure_model, wait_until

from pion_agent.apikeys import ApiKeyStore
from pion_agent.channels.api import factory
from pion_agent.channels.registry import build_channels
from pion_agent.cli.main import build_runtime
from pion_agent.config import ApiChannelConfig, Config, update_config


@pytest.fixture
async def running_api(home, request):
    tool_progress = getattr(request, "param", True)
    keys = ApiKeyStore(home.api_keys_file)
    owner, secret = keys.create("接口主人", owner=True)
    _, restricted = keys.create("接口访客")
    remote = FakeChannel()
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        update_config(home, "channels.api", {"enabled": True, "port": 0, "tool_progress": tool_progress})
        runtime = build_runtime(home)
        api, = build_channels(home, runtime.config, runtime.secrets)
        gateway = runtime.build_gateway([api, remote])
        try:
            await gateway.start()
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{api.port}/v1", trust_env=False,
                headers={**bearer(secret), "X-Pion-Session": "thread"}, timeout=3,
            ) as client:
                yield client, model, gateway, runtime, remote, owner, restricted
        finally:
            await gateway.stop()
            await runtime.aclose()
            runtime.store.close()


def completion_text(response):
    assert response.status_code == 200
    return response.json()["choices"][0]["message"]["content"]


def sse_events(response):
    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("text/event-stream")
    return [json.loads(line[6:]) if line[6:] != "[DONE]" else "[DONE]"
            for line in response.text.splitlines() if line.startswith("data: ")]


def stream_text(events):
    return "".join(event["choices"][0]["delta"].get("content", "") for event in events[:-1])


async def test_non_stream_completion(running_api):
    client, model, *_ = running_api
    model.script(reply("模型回复", chunks=["模型", "回复"]))
    response = await client.post("chat/completions", json=messages("问题"))
    assert completion_text(response) == "模型回复"
    body = response.json()
    assert body["object"] == "chat.completion"
    assert body["model"] == "pion-agent"
    assert body["id"].startswith("chatcmpl-") and isinstance(body["created"], int)
    choice, = body["choices"]
    assert choice == {"index": 0, "message": {"role": "assistant", "content": "模型回复"},
                      "finish_reason": "stop"}
    assert body["usage"] == {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
    assert "Access-Control-Allow-Origin" not in response.headers


async def test_stream_completion_chunks(running_api):
    client, model, *_ = running_api
    model.script(reply("模型回复", chunks=["模型", "回复"]))
    response = await client.post("chat/completions", json=dict(messages("问题"), stream=True))
    events = sse_events(response)
    assert events[0]["choices"][0]["delta"] == {"role": "assistant"}
    assert [event["choices"][0]["delta"]["content"] for event in events[1:-2]] == ["模型", "回复"]
    assert stream_text(events) == "模型回复"
    assert events[-2]["choices"][0]["finish_reason"] == "stop"
    assert events[-1] == "[DONE]"
    assert all("usage" not in event for event in events[:-1])
    assert all(event["object"] == "chat.completion.chunk" and event["id"] == events[0]["id"]
               for event in events[:-1])


async def test_coding_client_multi_turn_stream_keeps_client_tools_out(running_api):
    client, model, *_ = running_api
    model.script(reply("第一答"), reply("第二答"))
    declared = [{"type": "function", "function": {
        "name": name, "description": "客户端本地工具", "parameters": {"type": "object"}, "strict": False,
    }} for name in ("read", "bash", "edit", "write")]
    history = [{"role": "system", "content": "客户端系统提示"}]
    for question, answer in (("第一问", "第一答"), ("第二问", "第二答")):
        history.append({"role": "user", "content": [{"type": "text", "text": question}]})
        response = await client.post("chat/completions", json={
            "model": "pion-agent", "messages": history, "tools": declared, "stream": True,
            "stream_options": {"include_usage": True}, "store": False,
            "max_completion_tokens": 16384,
        })
        events = sse_events(response)
        assert stream_text(events[:-2] + events[-1:]) == answer
        assert events[-3]["choices"][0]["finish_reason"] == "stop"
        assert all("tool_calls" not in choice["delta"]
                   for event in events[:-1] for choice in event["choices"])
        history.append({"role": "assistant", "content": answer})
    sent = model.requests[-1]
    assert "客户端本地工具" not in json.dumps(sent, ensure_ascii=False)
    assert [m["content"] for m in sent["messages"] if m["role"] == "assistant"] == ["第一答"]


@pytest.mark.parametrize("stream", [False, True])
async def test_usage_sums_tool_loop_calls(running_api, stream):
    client, model, *_ = running_api
    model.script(
        tool_calls(
            ("todo_list", '{"action":"list"}'),
            usage={"prompt_tokens": 7, "completion_tokens": 4, "total_tokens": 11},
        ),
        reply("工具完成"),
    )
    body = messages("用工具")
    if stream:
        body.update(stream=True, stream_options={"include_usage": True})
    response = await client.post("chat/completions", json=body)
    expected = {"prompt_tokens": 10, "completion_tokens": 6, "total_tokens": 16}
    if stream:
        *chunks, usage_chunk, done = sse_events(response)
        assert done == "[DONE]"
        assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
        assert all(chunk["usage"] is None for chunk in chunks)
        assert usage_chunk == {
            **{key: chunks[0][key] for key in ("id", "object", "created", "model")},
            "choices": [],
            "usage": expected,
        }
    else:
        assert completion_text(response) == "工具完成"
        assert response.json()["usage"] == expected

    # 同一会话的下一次请求没有调用模型。
    reset = await client.post("chat/completions", json=messages("/reset"))
    assert completion_text(reset) == "已开始新会话。"
    assert reset.json()["usage"] == {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


async def test_usage_includes_context_compaction(running_api):
    client, model, *_ = running_api
    model.script(
        reply("第一轮"),
        http_error(400, {"error": {"code": "context_length_exceeded"}}),
        reply("上下文摘要"),
        reply("第二轮"),
    )
    assert completion_text(await client.post("chat/completions", json=messages("前情"))) == "第一轮"
    response = await client.post("chat/completions", json=messages("继续"))
    assert completion_text(response) == "第二轮"
    assert response.json()["usage"] == {"prompt_tokens": 6, "completion_tokens": 4, "total_tokens": 10}


@pytest.mark.parametrize("running_api", [True, False], indirect=True)
async def test_tool_progress_in_stream(running_api):
    client, model, _, runtime, *_ = running_api
    call = ("todo_list", '{"action":"list"}')
    model.script(tool_calls(call), reply("工具完成"), tool_calls(call), reply("工具完成"))
    response = await client.post("chat/completions", json=dict(messages("用工具"), stream=True))
    progress = "`▸ todo_list`\n" if runtime.config.api.tool_progress else ""
    assert stream_text(sse_events(response)) == progress + "工具完成"
    assert any(entry["role"] == "tool" for entry in model.requests[1]["messages"])
    response = await client.post("chat/completions", json=messages("再用一次"))
    assert completion_text(response) == "工具完成"


async def test_history_not_duplicated(running_api):
    client, model, _, runtime, _, owner, _ = running_api
    history = [{"role": "system", "content": "调用方人设不可进入模型"}]
    inputs = ["第一个问题", "第二个问题", "第三个问题"]
    for index, question in enumerate(inputs):
        answer = f"回答 {index}"
        model.script(reply(answer))
        history.append({"role": "user", "content": question})
        response = await client.post("chat/completions", json={"messages": history})
        assert completion_text(response) == answer
        history.append({"role": "assistant", "content": answer})
    session = runtime.store.current_session(f"api:dm:{owner.id}:thread")
    assert [msg["content"] for msg in runtime.store.messages(session.id) if msg["role"] == "user"] == inputs
    assert [msg["content"] for msg in model.requests[2]["messages"] if msg["role"] == "user"] == inputs
    assert "调用方人设不可进入模型" not in str(model.requests[2]["messages"])


async def test_concurrent_requests_same_session_keep_order(running_api):
    client, model, *_ = running_api
    release = asyncio.Event()

    async def first(request, payload):
        await release.wait()
        return await reply("甲的回答")(request, payload)

    model.script(first, reply("乙的回答"))
    async with asyncio.TaskGroup() as tasks:
        first_request = tasks.create_task(client.post("chat/completions", json=messages("甲的问题")))
        await wait_until(lambda: len(model.requests) == 1)
        async with client.stream("POST", "chat/completions",
                                 json=dict(messages("乙的问题"), stream=True)) as response:
            lines = response.aiter_lines()
            initial = await anext(lines)
            assert "role" in initial
            assert len(model.requests) == 1
            release.set()
            chunks = [initial, *[line async for line in lines]]
    assert completion_text(first_request.result()) == "甲的回答"
    assert stream_text(sse_events(httpx.Response(200, headers=response.headers,
                                                  text="\n".join(chunks)))) == "乙的回答"
    assert [req["messages"][-1]["content"] for req in model.requests] == ["甲的问题", "乙的问题"]


async def test_restricted_key_has_no_host_tools(running_api):
    client, model, *_, restricted = running_api
    model.script(reply("访客"), reply("主人"))
    assert completion_text(await client.post("chat/completions", json=messages("访客提问"),
                                             headers=bearer(restricted))) == "访客"
    assert completion_text(await client.post("chat/completions", json=messages("主人提问"))) == "主人"
    guest, owner = [{tool["function"]["name"] for tool in req.get("tools", [])} for req in model.requests]
    assert not guest & {"terminal", "process_manage", "read_file", "write_file", "patch",
                        "search_files", "memory", "clarify"}
    assert {"terminal", "read_file", "memory"} <= owner and "clarify" not in owner


async def test_slash_command_reply(running_api):
    client, model, *_ = running_api
    assert completion_text(await client.post("chat/completions", json=messages("/reset"))) == "已开始新会话。"
    response = await client.post("chat/completions", json=dict(messages("/reset"), stream=True))
    assert stream_text(sse_events(response)) == "已开始新会话。"
    assert not model.requests


async def test_new_and_unknown_slash_commands_reply_without_model(running_api):
    client, model, *_ = running_api
    model.script(reply("不应发给模型"), reply("不应发给模型"))
    response = await client.post("chat/completions", json=messages("/new"))
    assert completion_text(response) == "已开始新会话。"
    response = await client.post("chat/completions", json=dict(messages("/no-such"), stream=True))
    assert stream_text(sse_events(response)) == "未知命令：/no-such。输入 /help 查看可用命令。"
    assert model.requests == []


@pytest.mark.parametrize("stream", [True, False])
async def test_client_disconnect_interrupts_turn(running_api, stream):
    client, model, gateway, *_ = running_api
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def hang(request, payload):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    model.script(hang, reply("下一轮完成"))
    async with asyncio.timeout(2):
        if stream:
            async with client.stream("POST", "chat/completions",
                                     json=dict(messages("等待"), stream=True)) as response:
                # 留住生成器：临时生成器读完一行即被回收并关闭连接，
                # 服务端会在模型被调用之前就当作客户端断开。
                lines = response.aiter_lines()
                assert "role" in await anext(lines)
                await entered.wait()
        else:
            request = asyncio.create_task(client.post("chat/completions", json=messages("等待")))
            await entered.wait()
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        await cancelled.wait()
        await gateway.wait_idle()
    assert completion_text(await client.post("chat/completions", json=messages("下一轮"))) == "下一轮完成"


async def test_turn_failure_maps_to_502(running_api):
    client, model, *_ = running_api
    model.script(http_error(400), http_error(400))
    response = await client.post("chat/completions", json=messages("失败"))
    assert response.status_code == 502
    assert "模型请求失败" in response.json()["error"]["message"]
    response = await client.post("chat/completions", json=dict(messages("再次失败"), stream=True))
    events = sse_events(response)
    assert "模型请求失败" in stream_text(events)
    assert events[-2]["choices"][0]["finish_reason"] == "stop" and events[-1] == "[DONE]"


async def test_disconnect_while_queued_preserves_the_active_turn(running_api, monkeypatch):
    from pion_agent.channels.api import server

    client, model, _, runtime, _, owner, _ = running_api
    release = asyncio.Event()
    monkeypatch.setattr(server, "_KEEPALIVE_SECONDS", 0.02)

    async def first(request, payload):
        await release.wait()
        return await reply("第一轮回答")(request, payload)

    model.script(first, reply("保留的回答"))
    async with asyncio.timeout(2), client.stream(
        "POST", "chat/completions", json=dict(messages("第一轮"), stream=True),
    ) as active:
        lines = active.aiter_lines()
        assert "role" in await anext(lines)
        await wait_until(lambda: len(model.requests) == 1)
        async with client.stream(
            "POST", "chat/completions", json=dict(messages("断线请求"), stream=True),
        ) as dropped:
            assert dropped.status_code == 200
        async with client.stream(
            "POST", "chat/completions", json=dict(messages("保留请求"), stream=True),
        ) as queued:
            # 收到保活时，第一轮仍被假模型阻塞。
            async for line in lines:
                if line.startswith(":"):
                    break
            assert len(model.requests) == 1
            release.set()
            active_lines = [line async for line in lines]
            assert any("第一轮回答" in line for line in active_lines)
            await queued.aread()
            assert stream_text(sse_events(queued)) == "保留的回答"
    assert [req["messages"][-1]["content"] for req in model.requests] == ["第一轮", "保留请求"]
    session = runtime.store.current_session(f"api:dm:{owner.id}:thread")
    assert [msg["content"] for msg in runtime.store.messages(session.id) if msg["role"] == "user"] == [
        "第一轮", "保留请求",
    ]


async def test_approval_goes_to_home_chat(running_api, home):
    client, model, _, runtime, remote, *_ = running_api
    approve(runtime.identity, owner=True)
    target = home.root / "test-delete"
    target.mkdir()
    action = ("terminal", json.dumps({"command": f"rm -rf {shlex.quote(str(target))}"}))

    model.script(tool_calls(action), reply("命令未执行"), tool_calls(action), reply("命令未执行"))
    async with asyncio.TaskGroup() as tasks:
        pending = tasks.create_task(client.post("chat/completions", json=messages("删除目录")))
        await wait_until(lambda: bool(remote.buttons))
        chat_id, prompt, _, _ = remote.buttons[0]
        assert chat_id == "c1" and target.name in prompt and "递归删除" in prompt
        assert target.is_dir() and not pending.done()
        await click(remote, "拒绝")
    assert completion_text(pending.result()) == "命令未执行" and target.is_dir()
    runtime.identity.owner_remove("fake", "u1")
    response = await client.post("chat/completions", json=messages("再次删除"))
    assert completion_text(response) == "命令未执行"
    assert len(remote.buttons) == 1 and target.is_dir()
    for index in (1, 3):
        result = model.requests[index]["messages"][-1]
        assert result["role"] == "tool"
        assert json.loads(result["content"])["error"] == "Denied by owner: 递归删除"
    audit = (home.root / "approvals.log").read_text().splitlines()
    assert [json.loads(line)["outcome"] for line in audit] == ["deny", "undeliverable"]


async def test_disabled_by_default_and_loopback(home, caplog):
    default = Config({}, None, None)
    assert factory(home, default, {}) is None
    assert not any(channel.name == "api" for channel in build_channels(home, default, {}))
    enabled = replace(default, api=ApiChannelConfig(enabled=True, port=0))
    api, = build_channels(home, enabled, {})
    await api.start(Handler(api))
    try:
        assert api._runner.addresses == [("127.0.0.1", api.port)]
        async with httpx.AsyncClient(trust_env=False) as client:
            _, secret = ApiKeyStore(home.api_keys_file).create("自检密钥")
            result = await client.get(f"http://127.0.0.1:{api.port}/v1/models", headers=bearer(secret))
            assert result.status_code == 200
        assert "127.0.0.1" in await api.check()
    finally:
        await api.stop()
    external = factory(home, replace(enabled, api=replace(enabled.api, host="0.0.0.0")), {})
    with caplog.at_level(logging.WARNING):
        await external.start(Handler(external))
        await external.stop()
    assert any(record.levelno == logging.WARNING and "0.0.0.0" in record.getMessage()
               for record in caplog.records)
