import asyncio
import json
import os
import shlex
from types import SimpleNamespace

import pytest
from fakes.channel import FakeChannel
from fakes.model_server import FakeModelServer, reply, tool_calls
from test_run import configure_model, running, wait_until
from test_tool_terminal import assert_gone

from pion_agent.browser import BrowserManager
from pion_agent.cli.main import build_runtime
from pion_agent.config import set_secret, update_config


@pytest.fixture
async def session(home, monkeypatch):
    channel = FakeChannel()
    monkeypatch.setattr("pion_agent.cli.run_cmd.build_channels", lambda *_: [channel])
    update_config(home, "terminal.cwd", str(home.root))
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        yield SimpleNamespace(home=home, model=model, channel=channel)


def start(session):
    runtime = build_runtime(session.home)
    for user, chat, owner in [("u1", "c1", True), ("guest", "guest-chat", False)]:
        code = runtime.identity.request_code("fake", user, user, chat)
        runtime.identity.approve("fake", code, owner=owner)
    return running(runtime)


def call(name, **arguments):
    return name, json.dumps(arguments)


def results(payload):
    return [json.loads(m["content"]) for m in payload["messages"] if m["role"] == "tool"]


def after_results(check, text):
    async def step(request, payload):
        check(results(payload))
        return await reply(text)(request, payload)
    return step


async def inject(session, *, user_id="u1", chat_id="c1"):
    await wait_until(lambda: session.channel.handler is not None)
    count = len(session.channel.streams)
    await session.channel.inject("请执行任务", user_id=user_id, chat_id=chat_id)
    await wait_until(lambda: len(session.channel.streams) > count)


async def assert_reply(session, text):
    async with asyncio.timeout(5):
        await session.channel.streams[-1].done.wait()
    assert session.channel.streams[-1].text == text
    assert session.channel.streams[-1].note is None


async def approve(session, label, *, user_id="u1"):
    _, _, rows, message_id = session.channel.buttons[-1]
    button, = [button for row in rows for button in row if button.label == label]
    await session.channel.click(message_id, button.data, user_id=user_id)


def deletion(session):
    path = session.home.root / "delete-me"
    path.mkdir()
    (path / "marker").write_text("测试")
    session.model.script(tool_calls(call("terminal", command=f"rm -rf {shlex.quote(str(path))}")))
    return path


def check_denied(values):
    assert values[-1]["status"] == "denied"


async def test_owner_multi_step_task(session):
    path = session.home.root / "result.txt"

    def check_output(values):
        assert values[-1] == {"output": "完成\n", "exit_code": 0}

    session.model.script(
        tool_calls(call("write_file", path=str(path), content="完成\n")),
        tool_calls(call("terminal", command=f"cat {shlex.quote(str(path))}")),
        after_results(check_output, "任务完成"),
    )
    async with start(session):
        await inject(session)
        await assert_reply(session, "任务完成")
        assert path.read_text() == "完成\n"
        assert session.channel.typing == ["c1", "c1", "c1"]
        prompts = [r["messages"][0]["content"] for r in session.model.requests]
        assert len(set(prompts)) == 1
        assert all(word in prompts[0] for word in ("terminal", "send_message", "owner", "retry"))
        assert "vision" not in prompts[0]


async def test_dangerous_command_waits_for_owner_then_runs(session):
    path = deletion(session)
    session.model.script(reply("已删除"))
    async with start(session):
        await inject(session)
        await wait_until(lambda: session.channel.buttons)
        assert path.is_dir() and len(session.model.requests) == 1
        assert [b.label for row in session.channel.buttons[0][2] for b in row] == [
            "允许一次", "本次会话都允许", "始终允许", "拒绝",
        ]
        await approve(session, "允许一次")
        await assert_reply(session, "已删除")
        assert not path.exists()
        assert results(session.model.requests[-1])[-1]["exit_code"] == 0


async def test_dangerous_command_denied_reports_to_model(session):
    path = deletion(session)
    session.model.script(after_results(check_denied, "主人拒绝了请求"))
    async with start(session):
        await inject(session)
        await wait_until(lambda: session.channel.buttons)
        await approve(session, "拒绝")
        await assert_reply(session, "主人拒绝了请求")
        assert path.is_dir()


async def test_approval_times_out_as_denied(session):
    update_config(session.home, "approvals.timeout_seconds", 1)
    path = deletion(session)
    session.model.script(after_results(check_denied, "请求已超时"))
    async with start(session):
        started = asyncio.get_running_loop().time()
        await inject(session)
        await wait_until(lambda: session.channel.buttons)
        await assert_reply(session, "请求已超时")
        assert asyncio.get_running_loop().time() - started >= 1
        assert session.channel.closed == [(session.channel.buttons[0][3], "已超时")]
        assert path.is_dir()


@pytest.mark.parametrize("search_ready", [False, True])
async def test_restricted_user_request_only_offers_web_tools(session, search_ready):
    search = {"provider": "searxng"}
    if search_ready:
        search["base_url"] = session.model.base_url
    update_config(session.home, "web.search", search)
    session.model.script(reply("可以查网页"))
    async with start(session):
        await inject(session, user_id="guest", chat_id="guest-chat")
        await assert_reply(session, "可以查网页")
        payload, = session.model.requests
        expected = {"web_extract", "web_search"} if search_ready else {"web_extract"}
        assert {tool["function"]["name"] for tool in payload["tools"]} == expected
        prompt = payload["messages"][0]["content"]
        assert "Available toolsets: web." in prompt
        assert "not the owner" in prompt and "host" in prompt


@pytest.mark.parametrize("chromium_exists", [False, True])
async def test_owner_model_only_sees_available_browser(session, monkeypatch, chromium_exists):
    monkeypatch.setattr(BrowserManager, "installed", staticmethod(lambda: True))
    chromium = session.home.root / "chromium"
    if chromium_exists:
        chromium.touch()
        chromium.chmod(0o700)
    update_config(session.home, "browser.executable_path", str(chromium))
    update_config(session.home, "tools.owner", ["browser", "file"])
    session.model.script(reply("好"))
    async with start(session):
        await inject(session)
        await assert_reply(session, "好")
        if chromium_exists:
            chromium.unlink()
        else:
            chromium.touch()
            chromium.chmod(0o700)
        session.model.script(reply("收到"))
        await inject(session)
        await assert_reply(session, "收到")
    for payload, available in zip(session.model.requests, (chromium_exists, not chromium_exists), strict=True):
        offered = {tool["function"]["name"] for tool in payload["tools"]}
        assert ("browser_navigate" in offered) is available
        expected = "browser, file" if available else "file"
        assert f"Available toolsets: {expected}." in payload["messages"][0]["content"]


async def test_restricted_user_cannot_touch_host(session):
    shell = session.home.root / "shell-created"
    written = session.home.root / "tool-created"

    def check_unavailable(values):
        assert len(values) == 3
        for value, name in zip(values, ("terminal", "write_file", "send_message"), strict=True):
            assert "not available" in value["error"] and name in value["error"]

    session.model.script(
        tool_calls(
            call("terminal", command=f"touch {shlex.quote(str(shell))}"),
            call("write_file", path=str(written), content="禁止写入"),
            call("send_message", text="禁止发送"),
        ),
        after_results(check_unavailable, "工具不可用"),
    )
    async with start(session):
        await inject(session, user_id="guest", chat_id="guest-chat")
        await assert_reply(session, "工具不可用")
        assert not shell.exists() and not written.exists()
        assert session.channel.sent == []


async def test_restricted_dangerous_action_goes_to_home_chat(session):
    update_config(session.home, "tools.restricted", ["terminal"])
    path = deletion(session)
    session.model.script(reply("已批准删除"))
    async with start(session):
        await inject(session, user_id="guest", chat_id="guest-chat")
        await wait_until(lambda: session.channel.buttons)
        chat_id, text, rows, _ = session.channel.buttons[0]
        assert chat_id == "c1" and "guest" in text
        assert [b.label for row in rows for b in row] == ["允许一次", "拒绝"]
        await approve(session, "允许一次", user_id="guest")
        assert session.channel.answers[-1][1] == "只有主人可以操作"
        assert path.is_dir() and len(session.model.requests) == 1
        await approve(session, "允许一次")
        await assert_reply(session, "已批准删除")
        assert not path.exists()


async def test_agent_cannot_rewrite_identity_without_owner(session):
    path = session.home.pairing_dir / "identity.json"
    async with start(session):
        original = path.read_bytes()
        for index, tool in enumerate([
            call("write_file", path=str(path), content="{}"),
            call("terminal", command=f"echo '{{}}' > {shlex.quote(str(path))}"),
        ], start=1):
            session.model.script(tool_calls(tool), after_results(check_denied, "保持身份配置"))
            await inject(session)
            await wait_until(lambda index=index: len(session.channel.buttons) == index)
            _, text, rows, _ = session.channel.buttons[-1]
            assert "修改 Agent 自身的配置或身份" in text
            assert [b.label for row in rows for b in row] == ["允许一次", "拒绝"]
            assert path.read_bytes() == original
            await approve(session, "拒绝")
            await assert_reply(session, "保持身份配置")
            assert path.read_bytes() == original
        log = session.home.root / "approvals.log"
        assert [(r["key"], r["outcome"]) for r in map(json.loads, log.read_text().splitlines())] == [
            ("self_modify", "deny"), ("self_modify", "deny"),
        ]


async def test_agent_cannot_read_env(session, monkeypatch):
    monkeypatch.setenv("TASK12_TEST_API_KEY", "test-model-secret")
    monkeypatch.setenv("PION_BOT_TOKEN", "secret-from-parent")
    set_secret(session.home, "TOKEN_IN_FILE", "secret-from-file")

    def check_secrets(values):
        read, env = values
        assert "secrets file is not allowed" in read["error"]
        assert env["exit_code"] == 0 and "PATH=" in env["output"]
        for secret in ("secret-from-file", "test-model-secret", "secret-from-parent"):
            assert secret not in json.dumps(values)

    session.model.script(
        tool_calls(call("read_file", path=str(session.home.env_file)), call("terminal", command="env")),
        after_results(check_secrets, "密钥受保护"),
    )
    async with start(session):
        await inject(session)
        await assert_reply(session, "密钥受保护")


async def test_owner_sends_file_back(session):
    path = session.home.outbox_dir / "report.txt"
    path.write_text("报告")
    session.model.script(
        tool_calls(call("send_message", files=[str(path)], text="请查收")), reply("已发送"),
    )
    async with start(session):
        await inject(session)
        await assert_reply(session, "已发送")
        assert session.channel.sent_files == [("c1", "file", path.resolve(), "请查收")]
        assert results(session.model.requests[-1])[-1] == {"sent": [str(path)], "errors": []}


async def test_stop_during_long_command_kills_it(session):
    marker = session.home.root / "sleep.pid"
    session.model.script(tool_calls(call(
        "terminal", command=f"echo $$ > {shlex.quote(str(marker))}; exec sleep 30",
    )))
    async with start(session):
        await inject(session)
        await wait_until(lambda: marker.exists() and marker.stat().st_size > 0)
        pid = int(marker.read_text())
        os.kill(pid, 0)
        async with asyncio.timeout(2):
            await session.channel.inject("/stop")
            await session.channel.streams[-1].done.wait()
        assert session.channel.streams[-1].note == "（已中断）"
        assert len(session.model.requests) == 1
        assert_gone(pid)


async def test_gateway_stop_kills_background_processes(session):
    session.model.script(
        tool_calls(call("terminal", command="exec sleep 30", background=True)), reply("已启动"),
    )
    async with start(session):
        await inject(session)
        await assert_reply(session, "已启动")
        process = results(session.model.requests[-1])[-1]
        assert process["session_id"]
        pid = process["pid"]
        os.kill(pid, 0)
    assert_gone(pid)
