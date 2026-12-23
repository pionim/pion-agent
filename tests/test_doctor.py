import asyncio
import socket
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from unittest.mock import patch

import pytest
from fakes.channel import FakeChannel
from fakes.feishu_server import FakeFeishu
from fakes.model_server import FakeModelServer, reply
from fakes.pion_server import FakePionServer
from fakes.telegram_server import FakeTelegram
from test_e2e_telegram_feishu import configure_feishu, configure_telegram
from test_run import configure_model, configure_pion, running, wait_until

from pion_agent import store as store_module
from pion_agent.cli.doctor_cmd import run_doctor
from pion_agent.cli.main import build_runtime, main
from pion_agent.config import update_config
from pion_agent.identity import Identity
from pion_agent.paths import resolve_home
from pion_agent.store import SearchScope, Store


async def diagnose(home, *, owner=False):
    runtime = build_runtime(home)
    try:
        if owner:
            code = runtime.identity.request_code("pion", "user", "小明", "chat")
            runtime.identity.approve("pion", code, owner=True)
        return await run_doctor(runtime)
    finally:
        await runtime.model.aclose()
        runtime.store.close()


async def test_doctor_all_good_returns_0(home):
    async with FakeModelServer() as model, FakePionServer() as pion:
        model.script(reply("好"))
        configure_model(home, model.base_url)
        configure_pion(home, pion)
        status, lines = await diagnose(home, owner=True)
    assert status == 0
    checks = lines[:lines.index("工具")]
    assert len(checks) == 6 and all(line.startswith("✓") for line in checks)
    assert "测试机器人" in "\n".join(lines)
    assert len(model.requests) == len(pion.calls["me.get"]) == 1


def test_doctor_reports_bad_config(home, capsys, monkeypatch):
    home.config_file.write_text("providers: [\n")
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    assert main(["--profile", "default", "doctor"]) == 1
    captured = capsys.readouterr()
    assert any(line.startswith("✗") and "config.yaml" in line for line in captured.out.splitlines())
    assert "Traceback" not in captured.out + captured.err


def test_doctor_reports_blocked_model_check_without_config(home, capsys, monkeypatch):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    assert main(["--profile", "default", "doctor"]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert any(line.startswith("✗ 对话模型配置") and "setup" in line for line in lines)
    assert any(line.startswith("✗ 模型连通检查") for line in lines)


async def test_doctor_reports_unreachable_model(home):
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        configure_model(home, f"http://127.0.0.1:{unused.getsockname()[1]}/v1")
        status, lines = await diagnose(home)
    assert status == 1
    assert any(line.startswith("✗") and "模型连通" in line for line in lines)


async def test_doctor_reports_missing_owner_as_reminder_not_failure(home):
    async with FakeModelServer() as model:
        model.script(reply("好"))
        configure_model(home, model.base_url)
        status, lines = await diagnose(home)
    assert status == 0
    checks = lines[:lines.index("工具")]
    assert [line[0] for line in checks] == ["✓", "✓", "✓", "✓", "!"]
    assert "主人" in checks[-1]

async def test_doctor_lists_toolsets_and_missing_pieces(home):
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        model.script(reply("好"))
        status, lines = await diagnose(home)
    assert status == 0
    tool_lines = lines[lines.index("工具") + 1:lines.index("记忆与技能")]
    assert {line.split()[1].partition("：")[0] for line in tool_lines[:-1]} == {
        "terminal", "file", "web", "todo", "clarify", "vision", "messaging",
        "memory", "skills", "session_search", "cron", "delegation", "code_execution", "browser", "image", "tts", "kanban",
    }
    assert any(line.startswith("✓ web") and "web_search：未配置搜索服务" in line
               for line in tool_lines)
    assert "✗ vision：对话模型与辅助模型都未声明支持视觉" in tool_lines
    assert "✓ 护栏模式：on" in tool_lines


async def test_doctor_warns_when_approvals_off(home):
    update_config(home, "approvals.mode", "off")
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        model.script(reply("好"))
        status, lines = await diagnose(home)
    assert status == 0
    assert "! 护栏模式：off" in lines


async def test_doctor_reports_memory_skills_search_compression(home, monkeypatch):
    home.memories_dir.mkdir(exist_ok=True)
    home.memory_file.write_text("年糕")
    home.user_file.write_text("主人喜欢茶")
    for name, requirement in (
        ("weekly-report", "requires_toolsets: [memory]\n"),
        ("missing", "required_environment_variables: [PION_TEST_DOCTOR_MISSING]\n"),
    ):
        directory = home.skills_dir / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: 测试技能\n{requirement}---\n"
        )
    monkeypatch.delenv("PION_TEST_DOCTOR_MISSING", raising=False)
    update_config(home, "memory.memory_char_limit", 123)
    update_config(home, "compression.threshold", 0.6)
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        update_config(home, "providers.local.models.test.context_window", 2000)
        model.script(reply("好"))
        status, lines = await diagnose(home)

    assert status == 0
    diagnostics = lines[lines.index("记忆与技能") + 1:]
    assert "✓ MEMORY.md：2/123 字符" in diagnostics
    assert "✓ USER.md：5/1375 字符" in diagnostics
    assert "✓ 技能：2 个，1 个缺少条件" in diagnostics
    assert any(line.startswith("✓ 会话搜索") for line in diagnostics)
    assert "✓ 上下文压缩：开，窗口 2000 token，阈值 1200 token" in diagnostics


async def test_doctor_flags_broken_skill(home):
    directory = home.skills_dir / "broken"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text("没有 YAML 头")
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        model.script(reply("好"))
        _, lines = await diagnose(home)
    diagnostics = lines[lines.index("记忆与技能") + 1:]
    assert any(line.startswith("✗") and "broken" in line and "frontmatter" in line
               for line in diagnostics)


async def test_doctor_reports_grant_problems(home):
    from test_skills import make_skill

    make_skill(home.skills_dir, "script", "name: script\ndescription: test\nrequires_toolsets: [terminal]")
    update_config(home, "group_defaults", {"toolsets": ["skills"]})
    update_config(home, "groups", {
        "fake:no-tools": {"toolsets": ["web"], "skills": ["ghost"]},
        "fake:needs-terminal": {"skills": ["script"]},
        "fake:unsafe": {"toolsets": ["skills", "terminal"], "skills": ["script"]},
        "fake:empty": {"toolsets": ["skills"]},
        "fake:unlimited": {"toolsets": ["terminal"], "skills": ["*"]},
    })
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        model.script(reply("好"))
        status, lines = await diagnose(home)
    assert status == 0
    warnings = [line for line in lines if line.startswith("!")]
    assert any("fake:no-tools" in line and "没有安装：ghost" in line for line in warnings)
    assert any("fake:no-tools" in line and "不会生效" in line for line in warnings)
    assert any(
        "fake:needs-terminal" in line and "toolset: terminal" in line
        and "groups.fake:needs-terminal.toolsets: [skills, terminal]" in line
        and "--group-default" not in line
        for line in warnings
    )
    assert any("fake:unsafe" in line and "无法强制" in line and "terminal" in line for line in warnings)
    assert any("fake:empty" in line and "group_defaults" in line and "看不到技能" in line for line in warnings)
    assert all("fake:unlimited" not in line for line in warnings)


@pytest.mark.parametrize(("defaults", "global_grant", "scope"), [
    (None, ["a"], "skills.allow"),
    ({"skills": ["a"], "toolsets": ["skills", "terminal"]}, ["a"], "group_defaults.skills"),
    ({"skills": ["a"]}, None, "group_defaults.skills"),
])
async def test_doctor_does_not_apply_generic_toolsets_to_group_grants(home, defaults, global_grant, scope):
    from test_skills import make_skill

    make_skill(home.skills_dir, "a")
    if defaults is not None:
        update_config(home, "group_defaults", defaults)
    if global_grant is not None:
        update_config(home, "skills.allow", global_grant)
    update_config(home, "groups", {"fake:g1": {"toolsets": ["skills"]}})
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        model.script(reply("好"))
        status, lines = await diagnose(home)
    assert status == 0
    assert not any(line.startswith(f"! {scope}：") for line in lines)
    assert not any("fake:g1" in line and "不会生效" in line for line in lines)
    if global_grant is not None:
        assert any("受限私聊" in line and "不会生效" in line for line in lines)


async def test_doctor_combines_group_defaults_warnings(home):
    from test_skills import make_skill

    make_skill(home.skills_dir, "a")
    update_config(home, "group_defaults", {"skills": ["a"], "toolsets": ["terminal"]})
    update_config(home, "groups", {"fake:g1": {"toolsets": ["terminal"]}})
    identity = Identity(home.pairing_dir)
    for key in ("g2", "g3"):
        code = identity.request_group_code("fake", key, key)
        identity.approve("fake", code)
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        model.script(reply("好"))
        _, lines = await diagnose(home)
    for message in ("不会生效", "无法强制"):
        inherited = [line for line in lines if message in line and "群 fake:g2" in line]
        assert len(inherited) == 1 and "群 fake:g3" in inherited[0]
        assert any("groups.fake:g1" in line and message in line for line in lines)
    assert not any("groups.fake:g2" in line or "groups.fake:g3" in line for line in lines)


async def test_doctor_combines_global_grant_groups(home):
    update_config(home, "skills.allow", ["ghost"])
    update_config(home, "channels.pion.allow_groups", ["g1", "g2"])
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        model.script(reply("好"))
        _, lines = await diagnose(home)
    warnings = [line for line in lines if "群 pion:" in line and "不会生效" in line]
    assert len(warnings) == 1
    assert "群 pion:g1" in warnings[0] and "群 pion:g2" in warnings[0]


async def test_doctor_checks_group_defaults_without_inheriting_groups(home):
    from test_skills import make_skill

    work = resolve_home("work", {"PION_AGENT_HOME": str(home.root)})
    make_skill(work.skills_dir, "a", "name: a\ndescription: test\nrequires_toolsets: [file]")
    update_config(work, "group_defaults", {"skills": ["a"], "toolsets": ["terminal"]})
    async with FakeModelServer() as model:
        configure_model(work, model.base_url)
        model.script(reply("好"))
        _, lines = await diagnose(work)
    assert any(line.startswith("! group_defaults：") and "无法强制" in line for line in lines)
    assert any(line.startswith("! group_defaults：") and "清单不会生效" in line for line in lines)
    assert any(
        line.startswith("! group_defaults：") and "toolset: file" in line
        and "pion-agent --profile work toolsets enable file --group-default" in line
        for line in lines
    )


async def test_doctor_reports_each_enabled_channel(home):
    async with (
        FakeModelServer() as model, FakePionServer() as pion,
        FakeTelegram() as telegram, FakeFeishu() as feishu,
    ):
        model.script(reply("好"))
        configure_model(home, model.base_url)
        configure_pion(home, pion)
        configure_telegram(home, telegram)
        configure_feishu(home, feishu)
        status, lines = await diagnose(home)
        assert len(pion.calls["me.get"]) == len(telegram.calls["getMe"]) == 1
        assert feishu.calls["bot_info"] == [None]
    assert status == 0
    for name in ("Pion IM", "telegram", "feishu"):
        assert len([line for line in lines if line.startswith(f"✓ {name}：")]) == 1
    assert any(line.startswith("!") and "主人" in line for line in lines)


async def test_doctor_feishu_ws_without_sdk(home, monkeypatch):
    monkeypatch.setitem(sys.modules, "lark_oapi", None)
    async with FakeModelServer() as model, FakeFeishu() as feishu, FakeTelegram() as telegram:
        model.script(reply("好"))
        configure_model(home, model.base_url)
        configure_feishu(home, feishu, mode="ws")
        configure_telegram(home, telegram)
        status, lines = await diagnose(home)
        assert telegram.calls["getMe"] == [{}]
        assert feishu.calls["bot_info"] == [None]
    assert status == 1
    assert any(line.startswith("✗ feishu：") and "pip install 'pion-agent[feishu]'" in line
               for line in lines)
    assert any(line.startswith("✓ telegram：") for line in lines)


async def test_doctor_checks_other_channels_when_credentials_are_missing(home, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    async with FakeModelServer() as model, FakeFeishu() as feishu:
        model.script(reply("好"))
        configure_model(home, model.base_url)
        configure_feishu(home, feishu)
        update_config(home, "channels.telegram.enabled", True)
        status, lines = await diagnose(home)
        assert feishu.calls["bot_info"] == [None]
    assert status == 1
    assert any(line.startswith("✗ telegram：") and "TELEGRAM_BOT_TOKEN" in line for line in lines)
    assert any(line.startswith("✓ feishu：") for line in lines)


async def test_doctor_reports_api_entry_and_console(home, monkeypatch):
    from hashlib import sha256
    from pathlib import Path

    from test_run import running, wait_until

    from pion_agent.apikeys import ApiKeyStore
    from pion_agent.paths import Home

    monkeypatch.chdir(home.root.parent)
    home = Home(Path(home.root.name), home.profile)
    async with FakeModelServer() as model:
        model.script(*(reply("好") for _ in range(4)))
        configure_model(home, model.base_url)
        _, lines = await diagnose(home)
        assert "OpenAI 兼容入口：未启用" in lines
        assert "网关：未运行" in lines

        update_config(home, "channels.api", {"enabled": True, "port": 0})
        _, lines = await diagnose(home)
        assert any("127.0.0.1:0" in line and "密钥数量：0" in line for line in lines)
        assert any("api-keys create" in line for line in lines)
        _, secret = ApiKeyStore(home.api_keys_file).create("诊断测试")
        async with running(build_runtime(home)):
            await wait_until(home.console_socket.is_socket)
            _, lines = await diagnose(home)
            section = lines[lines.index("定时任务") + 1:]
            assert "网关：运行中" in section
            assert "定时任务只在网关运行时执行" not in section
        assert any("密钥数量：1" in line for line in lines)
        assert secret not in "\n".join(lines)
        assert sha256(secret.encode()).hexdigest() not in "\n".join(lines)
        update_config(home, "channels.api.host", "0.0.0.0")
        _, lines = await diagnose(home)
        assert any(line.startswith("!") and "回环" in line for line in lines)


async def test_doctor_reports_cron_jobs(home):
    from datetime import UTC, datetime

    from pion_agent.cron.jobs import JobStore, Origin
    from pion_agent.cron.schedule import parse_schedule

    update_config(home, "timezone", "Asia/Shanghai")
    jobs = JobStore(home.cron_dir)
    now = datetime(2030, 1, 1, tzinfo=UTC)
    schedule = parse_schedule("every 1h", now=now, tz=UTC)
    for name in ("进行中任务", "失效甲", "失效乙", "手动暂停", "已完成"):
        job = jobs.create(
            name=name, prompt=name, schedule=schedule, skills=(),
            origin=Origin("pion", "dm", name, name, name, "owner"),
            deliver=("pion", "dm", name), now=now,
        )
        if name.startswith("失效"):
            jobs.update(job.id, state="paused", paused_reason="创建者已失去访问资格")
        elif name == "手动暂停":
            jobs.update(job.id, state="paused")
        elif name == "已完成":
            jobs.update(job.id, state="completed")

    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        model.script(reply("好"), reply("好"))
        status, lines = await diagnose(home)
        assert status == 0
        tools = lines[lines.index("工具") + 1:lines.index("记忆与技能")]
        assert {"✓ cron", "✓ delegation", "✓ code_execution"} <= set(tools)
        section = lines[lines.index("定时任务") + 1:]
        assert "时区：Asia/Shanghai" in section
        assert "任务数：进行中 1，暂停 3" in section
        assert "调度：已启用" in section
        assert "网关：未运行" in section
        assert "定时任务只在网关运行时执行" in section
        for name in ("失效甲", "失效乙"):
            assert any(name in line and "创建者已失去访问资格" in line for line in section)
        assert not any("手动暂停" in line or "已完成" in line for line in section)

        update_config(home, "cron.enabled", False)
        (home.cron_dir / "jobs.json").write_text("{")
        status, lines = await diagnose(home)
        assert status == 1
        section = lines[lines.index("定时任务") + 1:]
        assert "调度：未启用" in section
        assert any(line.startswith("✗") and "jobs.json" in line for line in section)


async def test_doctor_reports_plugins(home, tmp_path, monkeypatch, capsys):
    from test_e2e_plugins_mcp import write_plugin
    from test_plugin_discovery import package_plugin

    from pion_agent.config import set_secret

    monkeypatch.syspath_prepend(str(tmp_path))
    _, shadow_marker = package_plugin(tmp_path, "working", requires={"env": ["SHADOW_KEY"]})
    marker = home.root / "imports"
    write_plugin(home, "working", f"""
from pathlib import Path

with Path({str(marker)!r}).open("a") as file:
    file.write("working\\n")

def register(ctx):
    ctx.register_hook("turn_end", fail)

def fail(event):
    raise ValueError("private plugin exception")
""", "provides: {hooks: [turn_end]}\nrequires: {env: [ABSENT_KEY, PRESENT_KEY]}\n")
    write_plugin(home, "broken", "raise RuntimeError('private plugin exception')\n")
    unused_marker = home.root / "unused-import"
    write_plugin(home, "unused", f"from pathlib import Path\nPath({str(unused_marker)!r}).touch()\n")
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    set_secret(home, "PRESENT_KEY", "private-secret-value")

    async def cli_doctor():
        import asyncio

        assert await asyncio.to_thread(main, ["--profile", "default", "doctor"]) == 1
        return capsys.readouterr().out.splitlines()

    lines = await cli_doctor()
    assert "没有启用插件" in lines
    assert not marker.exists()
    update_config(home, "plugins.enabled", ["working", "broken", "missing"])
    lines = await cli_doctor()
    assert marker.read_text().splitlines() == ["working"]
    assert any("插件" in line and "加载已启用" in line for line in lines)
    assert any("working" in line and "已加载" in line for line in lines)
    assert any("broken" in line and "加载失败" in line and "RuntimeError" in line for line in lines)
    assert any("missing" in line and "未找到" in line for line in lines)
    assert any("working" in line and "ABSENT_KEY" in line for line in lines)
    assert all(not any(word in line for word in ("PRESENT_KEY", "SHADOW_KEY", "private"))
               for line in lines)
    assert not shadow_marker.exists() and not unused_marker.exists()
    assert "MCP" in lines and "工具" in lines

    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        model.script(reply("好"), reply("好"))
        monkeypatch.setattr("pion_agent.cli.run_cmd.build_channels", lambda *_: [FakeChannel("pion")])
        runtime = build_runtime(home)
        async with running(runtime):
            await wait_until(home.console_socket.is_socket)
            await runtime._services["hooks"].emit("turn_end", None)
            _, direct_lines = await run_doctor(runtime)
            assert marker.read_text().splitlines() == ["working", "working"]
            cli_lines = await cli_doctor()
            for report in (direct_lines, cli_lines):
                assert any("working" in line and "turn_end" in line and "ValueError" in line
                           for line in report)
                assert all("private plugin exception" not in line for line in report)
            assert marker.read_text().splitlines() == ["working", "working", "working"]


async def test_doctor_reports_mcp(home, monkeypatch):
    from fakes.mcp_server import http_server
    from test_mcp_cmd import assert_gone, stdio

    from pion_agent.cli import doctor_cmd
    from pion_agent.cli.doctor_cmd import _diagnose
    from pion_agent.config import set_secret

    _, lines = await _diagnose(home)
    assert "没有配置 MCP 服务器" in lines
    good, dead = home.root / "good.pid", home.root / "dead.pid"
    set_secret(home, "MCP_ENV", "only-for-stdio-process")
    set_secret(home, "MCP_HEADER", "only-for-http-request")
    called = []
    real_probe = doctor_cmd.probe

    async def count_probe(server, **kwargs):
        called.append(server.name)
        return await real_probe(server, **kwargs)

    monkeypatch.setattr(doctor_cmd, "probe", count_probe)
    async with http_server(b"Bearer only-for-http-request") as (url, received):
        update_config(home, "mcp_servers", {
            "good": stdio("--pid-file", str(good), "--stderr", "only-for-stdio-process")
            | {"env": {"KEY": "${MCP_ENV}"}},
            "dead": stdio("--exit", "--pid-file", str(dead)),
            "remote": {"url": url, "headers": {"Authorization": "Bearer ${MCP_HEADER}"}},
            "off": stdio() | {"enabled": False},
        })
        status, lines = await _diagnose(home)
    assert status == 1 and "MCP" in lines
    assert sorted(called) == ["dead", "good", "remote"]
    assert received and all(header == b"Bearer only-for-http-request" for _, header in received)
    assert len([line for line in lines if "good" in line and "已连接" in line and "10 个工具" in line]) == 1
    assert len([line for line in lines if "remote" in line and "已连接" in line and "10 个工具" in line]) == 1
    assert len([line for line in lines if "dead" in line and "失败" in line and "无法连接" in line]) == 1
    assert all("only-for-" not in line for line in lines)
    assert "only-for-stdio-process" not in (home.logs_dir / "mcp-good.log").read_text()
    assert_gone(good)
    assert_gone(dead)
    monkeypatch.setitem(sys.modules, "mcp", None)
    _, lines = await _diagnose(home)
    assert any("good" in line and "pip install 'pion-agent[mcp]'" in line for line in lines)


async def test_doctor_browser_not_installed(home, monkeypatch):
    from pion_agent.browser import BrowserManager
    from pion_agent.cli.doctor_cmd import _diagnose

    monkeypatch.setattr(BrowserManager, "installed", staticmethod(lambda: False))
    status, lines = await _diagnose(home)
    assert status == 1  # 空主目录缺少对话模型。
    browser = "\n".join(lines[lines.index("浏览器"):lines.index("图像与语音")])
    assert "Playwright 未安装" in browser
    assert "pip install 'pion-agent[browser]'" in browser
    assert "playwright install chromium" in browser
    for purpose in ("image", "transcription", "speech"):
        assert f"{purpose}：未配置" in lines


async def test_doctor_browser_checks_path_without_launch(home, monkeypatch):
    from pion_agent.browser import BrowserManager
    from pion_agent.cli.doctor_cmd import _diagnose

    monkeypatch.setattr(BrowserManager, "installed", staticmethod(lambda: True))
    executable = home.root / "chromium"
    executable.write_text(f'#!/bin/sh\ntouch "{home.root / "launched"}"\n')
    executable.chmod(0o700)
    update_config(home, "browser.executable_path", str(executable))
    update_config(home, "browser.persist_login", True)
    _, lines = await _diagnose(home)
    assert "✓ Playwright 已安装" in lines
    assert "✓ Chromium 可执行文件存在" in lines
    assert "✓ browser" in lines
    assert any(str(home.browser_state_file) in line for line in lines)
    assert not (home.root / "launched").exists()

    executable.unlink()
    _, lines = await _diagnose(home)
    reason = "Chromium 可执行文件不存在，请检查 browser.executable_path"
    assert f"✗ browser：{reason}" in lines
    assert f"! {reason}" in lines


async def test_doctor_reports_missing_chromium_libraries(home, monkeypatch):
    from pion_agent.browser import BrowserManager
    from pion_agent.cli.doctor_cmd import _diagnose

    monkeypatch.setattr(BrowserManager, "installed", staticmethod(lambda: True))
    monkeypatch.setenv("TEST_CHROMIUM_SECRET", "fake-secret")
    executable = home.root / "chromium"
    executable.touch()
    update_config(home, "browser.executable_path", str(executable))
    output = (
        "\tlibatk-1.0.so.0 => not found\n"
        "\tlibnss3.so => not found\n"
        "\tlibfound.so => /usr/lib/libfound.so (0x1234)\n"
        "\t/unsafe/fake-secret.so => not found\n"
    )
    with patch.object(sys, "platform", "linux"), patch.object(
        subprocess, "run", return_value=subprocess.CompletedProcess([], 0, output)
    ) as run:
        _, lines = await _diagnose(home)

    browser = "\n".join(lines[lines.index("浏览器"):lines.index("图像与语音")])
    assert "! Chromium 缺少系统依赖" in browser
    assert "libatk-1.0.so.0" in browser
    assert "libnss3.so" in browser
    assert "playwright install-deps chromium" in browser
    assert "管理员权限" in browser
    assert "fake-secret" not in browser
    assert "libfound.so" not in browser
    # 在真实的 Linux 主机上 doctor 还会查询后台服务状态，这里只看 ldd 那一次。
    ldd, = [call for call in run.call_args_list if call.args[0][0] == "ldd"]
    assert ldd.args[0] == ["ldd", str(executable)]
    assert 0 < ldd.kwargs["timeout"] <= 5
    assert "TEST_CHROMIUM_SECRET" not in ldd.kwargs["env"]


async def test_doctor_media_status_without_probes(home, monkeypatch):
    from pion_agent.config import set_secret

    monkeypatch.delenv("MEDIA_MISSING_KEY", raising=False)
    async with FakeModelServer() as model:
        model.script(reply("好"), reply("好"))
        configure_model(home, model.base_url)
        update_config(home, "providers.other", {
            "base_url": model.base_url, "api_key_env": "MEDIA_MISSING_KEY",
            "models": {"listen": {}},
        })
        update_config(home, "models.image", {"provider": "local", "model": "test"})
        update_config(home, "models.transcription", {"provider": "other", "model": "listen"})
        update_config(home, "voice.auto_reply", "voice")
        status, lines = await diagnose(home)
        assert status == 0
        assert "✓ image：已配置（local/test）" in lines
        assert "! transcription：已配置但服务商密钥缺失（other/listen）" in lines
        assert "speech：未配置" in lines
        assert "! 自动语音回复已开启，但未配置 speech" in lines

        set_secret(home, "MEDIA_MISSING_KEY", "test-media-secret")
        update_config(home, "models.speech", {"provider": "local", "model": "test"})
        status, lines = await diagnose(home)
        assert status == 0
        assert "✓ transcription：已配置（other/listen）" in lines
        assert "✓ speech：已配置（local/test）" in lines
        assert not any(line.startswith("! 自动语音回复") for line in lines)
        assert "test-media-secret" not in "\n".join(lines)
        assert len(model.requests) == 2
        assert all(not requests for requests in model.media_requests.values())


async def test_doctor_reports_update_and_service(home, tmp_path, monkeypatch):
    import json
    import os
    import subprocess
    from dataclasses import asdict

    from pion_agent import __version__, gitio, selfupdate
    from pion_agent.cli import doctor_cmd, service_cmd
    from pion_agent.lock import GatewayLock
    from pion_agent.profiles import create_profile
    from pion_agent.service import service_spec
    from pion_agent.skillhub.records import Record
    from tests.fakes.git_repos import git, make_repo

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setattr(service_cmd, "platform", "linux")
    calls = []

    def runner(args):
        calls.append(tuple(args))
        return subprocess.CompletedProcess(args, 0, "MainPID=42\n", "")

    monkeypatch.setattr(service_cmd, "_run_command", runner)
    source = make_repo(tmp_path, {"tracked": "version"})
    commit = git(source, "rev-parse", "HEAD")
    monkeypatch.setattr(selfupdate, "install_root", lambda: source)
    real_git = gitio.run_git

    def local_git_only(args, **kwargs):
        assert args[-3:] == ["rev-parse", "--verify", "HEAD"]
        return real_git(args, **kwargs)

    monkeypatch.setattr(gitio, "run_git", local_git_only)
    profile_env = {"PION_AGENT_HOME": str(home.root)}
    worker = create_profile("worker", env=profile_env)
    inactive = create_profile("inactive", env=profile_env)
    update_config(home, "channels.api", {"enabled": True, "port": 9021})
    update_config(worker, "channels.telegram", {
        "enabled": True, "mode": "webhook",
        "webhook": {"port": 9021, "public_url": "https://127.0.0.1/telegram/webhook"},
    })
    update_config(inactive, "channels.pion", {
        "enabled": True, "mode": "poll", "webhook": {"port": 9021},
    })
    update_config(inactive, "channels.api", {"enabled": False, "port": 9021})
    update_config(home, "browser.executable_path", "/missing/chromium")
    record = Record("market", "https://user:private@example.invalid/repo", ".", None,
                    commit, "2026-12-14", {})
    (home.skills_dir / ".installed.json").write_text(
        json.dumps({record.name: asdict(record)})
    )
    unit = service_spec(home, platform="linux").unit_path
    unit.parent.mkdir(parents=True)
    unit.write_text("[Service]\nExecStart=/missing/python -m pion_agent run\n")

    lock = GatewayLock(worker.lock_file)
    lock.acquire()
    try:
        _, lines = await doctor_cmd._diagnose(home)
    finally:
        lock.release()

    assert "已从市场安装 1 个" in lines
    assert not (home.skills_dir / ".installed.lock").exists()
    assert "private" not in "\n".join(lines)
    assert f"版本：{__version__}（{commit[:7]}）" in lines
    assert "profile" in lines and "后台服务" in lines
    assert "default：未运行" in lines and "worker：运行中" in lines and "inactive：未运行" in lines
    conflict, = [line for line in lines if line.startswith("!") and "9021" in line]
    assert all(word in conflict for word in ("default", "worker", "api", "telegram"))
    assert "inactive" not in conflict
    assert any("后台服务" in line and "运行中" in line and "42" in line for line in lines)
    assert any("pion-agent --profile default service install" in line for line in lines)
    assert calls == [("systemctl", "--user", "show", "--property=MainPID", unit.name)]

    monkeypatch.setattr(selfupdate, "install_root", lambda: None)
    (home.skills_dir / ".installed.json").write_text("{")
    unit.unlink()
    _, lines = await doctor_cmd._diagnose(home)
    assert f"版本：{__version__}" in lines
    assert any(line.startswith("✗") and ".installed.json" in line for line in lines)
    assert "尚未安装后台服务。" in lines
    assert len(calls) == 1


async def test_doctor_reports_kanban_counts_lock_and_unknown_assignees(home):
    from contextlib import closing

    from pion_agent.config import load_config
    from pion_agent.kanban.boards import create_board, open_board
    from pion_agent.kanban.dispatcher import Dispatcher

    create_board(home, "ops")
    with closing(open_board(home, "ops")) as board:
        missing, _ = board.create_task("无效受让人", created_by="主人", assignee="missing")
        blocked, _ = board.create_task("阻塞", created_by="主人")
        board.block(blocked.id, "等待主人", actor="主人")
    update_config(home, "kanban.dispatch_in_gateway", False)
    async with FakeModelServer() as model:
        configure_model(home, model.base_url)
        model.script(reply("好"), reply("好"))
        status, lines = await diagnose(home)
        assert status == 0
        section = "\n".join(lines[lines.index("看板"):])
        assert "default" in section and "ops" in section
        assert "ready=1" in section and "blocked=1" in section and "archived=0" in section
        assert "kanban_dispatch=false" in section and "没有网关在调度" in section
        assert f"ops #{missing.id}" in section and "missing" in section

        dispatcher = Dispatcher(home, lambda: load_config(home))
        assert await dispatcher.start()
        try:
            _, lines = await diagnose(home)
            assert "调度锁：已持有" in "\n".join(lines)
            assert all("没有网关在调度" not in line for line in lines)
        finally:
            await dispatcher.stop()


def test_kanban_paths_guarded_except_workspaces(home):
    from pion_agent.tools.files import _ProtectedPaths

    directory = home.kanban_dir / "boards" / "default"
    assert _ProtectedPaths(home).classify(directory / "board.db") == "guarded"
    assert _ProtectedPaths(home).classify(home.kanban_dir / ".dispatcher.lock") == "guarded"
    assert _ProtectedPaths(home).classify(directory / "workspaces" / "1" / "output") is None

    workspace = directory / "workspaces"
    workspace.mkdir(parents=True)
    alias = workspace / "alias"
    alias.symlink_to(directory / "board.db")
    assert _ProtectedPaths(home).classify(alias) == "guarded"
    escaped = home.kanban_dir / "alias"
    escaped.symlink_to(workspace, target_is_directory=True)
    assert _ProtectedPaths(home).classify(escaped / "output") == "guarded"


async def test_manual_dispatch_dry_run_tick_and_lock(home):
    import asyncio
    from contextlib import closing

    from pion_agent.cli.kanban_cmd import run_line
    from pion_agent.config import load_config
    from pion_agent.kanban.boards import open_board
    from pion_agent.kanban.dispatcher import Dispatcher

    async def run(line):
        return await asyncio.to_thread(run_line, home, line, actor="cli", origin=None)

    with closing(open_board(home)) as board:
        parent, _ = board.create_task("父任务", created_by="主人")
        child, _ = board.create_task("子任务", created_by="主人", parents=[parent.id])
        board.complete(parent.id, "", actor="主人")
        code, output = await run("dispatch --dry-run")
        assert code == 0 and "预演" in output and f"#{child.id}" in output
        assert board.get(child.id).status == "todo" and board.runs(child.id) == []
        code, output = await run("dispatch")
        assert code == 0 and "就绪 1" in output
        assert board.get(child.id).status == "ready"
        dispatcher = Dispatcher(home, lambda: load_config(home))
        assert await dispatcher.start()
        try:
            code, output = await run("dispatch")
            assert code == 1 and "正在调度" in output
        finally:
            await dispatcher.stop()


async def test_doctor_reports_unknown_config_as_warning(home, monkeypatch, capsys):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    async with FakeModelServer() as model:
        model.script(reply("好"))
        configure_model(home, model.base_url)
        update_config(home, "channels.pion.webhook_port", 9000)
        update_config(home, "agent.max_iteration", 12)
        status = await asyncio.to_thread(main, ["doctor"])
    assert status == 0
    lines = capsys.readouterr().out.splitlines()
    start = lines.index("✓ config.yaml 可解析") + 1
    assert lines[start:start + 2] == [
        "! 未识别的配置键 agent.max_iteration，将被忽略，是否想写 agent.max_iterations？",
        "! 未识别的配置键 channels.pion.webhook_port，将被忽略，是否想写 channels.pion.webhook.port？",
    ]


@pytest.mark.parametrize("installed", [True, False])
async def test_doctor_reports_local_transcription(home, monkeypatch, installed):
    """本地转写检查 faster-whisper 是否装好。"""
    import types

    from pion_agent.cli.doctor_cmd import _diagnose
    from pion_agent.config import update_config
    from pion_agent.media_models import LOCAL_TRANSCRIPTION_PROVIDER

    module = types.ModuleType("faster_whisper") if installed else None
    monkeypatch.setitem(sys.modules, "faster_whisper", module)
    update_config(home, "models.transcription", {
        "provider": LOCAL_TRANSCRIPTION_PROVIDER, "model": "small",
    })
    _, lines = await _diagnose(home)
    if installed:
        assert "✓ transcription：本地 faster-whisper（small）" in lines
    else:
        assert any(line.startswith("! transcription：本地转写需要 faster-whisper")
                   and "pion-agent[voice]" in line for line in lines)


@pytest.mark.parametrize("can_read", [False, True])
async def test_doctor_warns_telegram_privacy_mode(home, can_read):
    """隐私模式开着时，群里普通 @ 收不到，doctor 要提示。"""
    from test_e2e_telegram_feishu import configure_telegram

    async with FakeModelServer() as model, FakeTelegram() as telegram:
        model.script(reply("好"))
        telegram.bot["can_read_all_group_messages"] = can_read
        configure_model(home, model.base_url)
        configure_telegram(home, telegram)
        _, lines = await diagnose(home)
    assert any(line.startswith("✓ telegram：") for line in lines)
    warnings = [line for line in lines if line.startswith("! telegram：") and "隐私模式" in line]
    if can_read:
        assert warnings == []
    else:
        warning, = warnings
        assert "/help@pion_test_bot" in warning and "/setprivacy" in warning


def test_pip_diagnostics_warns_when_checkout_lacks_pip(tmp_path):
    from pion_agent.cli import doctor_cmd

    lines = doctor_cmd._pip_diagnostics(root=tmp_path, has_pip=False)
    assert any(line.startswith("! ") and "pip" in line and "update" in line for line in lines)
    assert any("-m ensurepip" in line for line in lines)


def test_pip_diagnostics_silent_when_fine_or_not_checkout(tmp_path):
    from pion_agent.cli import doctor_cmd

    assert doctor_cmd._pip_diagnostics(root=tmp_path, has_pip=True) == []
    assert doctor_cmd._pip_diagnostics(root=None, has_pip=False) == []


@pytest.mark.parametrize("damage", [
    "DELETE FROM messages_fts",
    "UPDATE messages_fts SET text = 'different'",
    "INSERT INTO messages_fts(rowid, text) VALUES (99, 'orphan')",
    "DELETE FROM messages_fts_data WHERE id > 10",
    "DROP TABLE messages_fts",
    "DELETE FROM messages_fts_config",
    "DROP TABLE messages_fts_config",
    "DROP TABLE messages_fts_content",
])
def test_doctor_checks_and_rebuilds_search_index(home, capsys, monkeypatch, damage):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    update_config(home, "language", "en")
    with closing(Store(home.state_db)) as store:
        session = store.new_session("local:owner", "")
        message = {"role": "user", "content": [{"type": "text", "text": "searchable message"}]}
        store.append(session.id, message)
        store.append(session.id, {"role": "tool", "content": "hidden result"})
    with closing(sqlite3.connect(home.state_db)) as db, db:
        original = db.execute("SELECT * FROM messages ORDER BY id").fetchall()
        db.execute(damage)

    args = ["--profile", "default", "doctor"]
    main(args)
    assert "Search index is inconsistent or damaged" in capsys.readouterr().out
    for _ in range(2):
        main([*args, "--rebuild-search-index"])
        assert "Search index rebuilt" in capsys.readouterr().out
    main(args)
    assert "Search index is healthy" in capsys.readouterr().out

    with closing(sqlite3.connect(home.state_db)) as db:
        assert db.execute("SELECT * FROM messages ORDER BY id").fetchall() == original
    with closing(Store(home.state_db)) as store:
        assert len(store.search_messages("searchable", SearchScope(role="owner"))) == 1
        assert not store.search_messages("searchable", SearchScope(role="restricted"))
        assert not store.search_messages("searchable", SearchScope(conversation_key="other"))
        assert not store.search_messages("hidden", SearchScope())


def test_search_index_rebuild_rolls_back_on_failure(home, monkeypatch):
    with closing(Store(home.state_db)) as store:
        session = store.new_session("local:owner", "")
        store.append(session.id, {"role": "user", "content": "searchable message"})

    def fail_extraction(message):
        raise RuntimeError("injected rebuild failure")

    with monkeypatch.context() as patcher:
        patcher.setattr(store_module, "_indexed_text", fail_extraction)
        with pytest.raises(sqlite3.OperationalError, match="user-defined function"):
            store_module.maintain_search_index(home.state_db, rebuild=True)

    assert store_module.maintain_search_index(home.state_db)
    assert store_module.maintain_search_index(home.state_db, rebuild=True)

def test_search_index_check_allows_concurrent_append(home, monkeypatch):
    with closing(Store(home.state_db)) as writer:
        session = writer.new_session("local:owner", "")
        message = {"role": "user", "content": "first searchable message"}
        writer.append(session.id, message)
        checking = Event()
        resume = Event()
        indexed_text = store_module._indexed_text

        def pause_extraction(message):
            checking.set()
            if not resume.wait(timeout=10):
                raise TimeoutError("index check did not resume")
            return indexed_text(message)

        with monkeypatch.context() as patcher, ThreadPoolExecutor() as executor:
            patcher.setattr(store_module, "_indexed_text", pause_extraction)
            future = executor.submit(store_module.maintain_search_index, home.state_db)
            try:
                assert checking.wait(timeout=5)
                # Only pause extraction in the checker.
                patcher.setattr(store_module, "_indexed_text", indexed_text)
                writer._db.execute("PRAGMA busy_timeout = 50")
                writer.append(session.id, {"role": "user", "content": "second searchable message"})
            finally:
                resume.set()
            assert future.result()
        assert store_module.maintain_search_index(home.state_db)

def test_search_index_checks_corrupt_pages_with_older_sqlite(home, monkeypatch):
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 43, 0))
    with closing(Store(home.state_db)) as store:
        session = store.new_session("local:owner", "")
        store.append(session.id, {"role": "user", "content": "searchable message"})
    assert store_module.maintain_search_index(home.state_db)

    with closing(sqlite3.connect(home.state_db)) as db, db:
        db.execute("DELETE FROM messages_fts_data WHERE id > 10")
    assert store_module.maintain_search_index(home.state_db) is False
