import asyncio
import os
import signal
import stat
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fakes.web_pages import web_pages

from pion_agent.browser import BrowserError, BrowserManager
from pion_agent.config import Config
from pion_agent.paths import resolve_home

playwright = pytest.importorskip("playwright.async_api")
pytestmark = pytest.mark.asyncio(loop_scope="module")


async def open_browser(manager, key, *, persist=False):
    try:
        return await manager.session(key, persist=persist)
    except BrowserError as exc:
        if str(exc) == "无法启动 Chromium，请检查 Playwright 和 Chromium 是否已安装":
            pytest.skip(str(exc))
        raise


def configuration(**options):
    return replace(Config({}, None, None), web_allow_private_hosts=True, **options)


@asynccontextmanager
async def running_manager(home, config: Callable, **kwargs):
    manager = BrowserManager(home, config, **kwargs)
    try:
        yield manager
    finally:
        await manager.close_all()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def shared_manager(tmp_path_factory):
    home = resolve_home(env={"PION_AGENT_HOME": str(tmp_path_factory.mktemp("browser-manager"))})
    home.ensure()
    env = {**os.environ, "PION_AGENT_BROWSER_TEST": "allowed"}
    env.pop("PION_AGENT_BROWSER_EXCLUDED", None)
    env["PION_AGENT_BROWSER_DOTENV"] = "secret"
    home.env_file.write_text("PION_AGENT_BROWSER_DOTENV=secret\n")
    calls = []
    launch = playwright.BrowserType.launch

    async def capture_launch(browser_type, **kwargs):
        calls.append(kwargs["env"])
        return await launch(browser_type, **kwargs)

    current = SimpleNamespace(config=configuration())
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PION_AGENT_BROWSER_EXCLUDED", "secret")
        patch.setattr(playwright.BrowserType, "launch", capture_launch)
        async with running_manager(home, lambda: current.config, env=lambda: env) as manager:
            anchor = await open_browser(manager, "anchor")
            async with web_pages() as pages:
                yield manager, anchor, home, pages, current, calls


@pytest_asyncio.fixture(loop_scope="module")
async def shared(shared_manager):
    manager, anchor, home, pages, current, calls = shared_manager
    try:
        yield manager, anchor, home, pages, current, calls
    finally:
        for key in ("one", "two", "three", "idle", "login"):
            await manager.close(key)
        home.browser_state_file.unlink(missing_ok=True)
        current.config = configuration()


@pytest.mark.parametrize("detail, missing", [
    ("error while loading shared libraries: libnss3.so", True),
    ("Host system is missing dependencies to run browsers.", True),
    ("Permission denied", False),
])
async def test_start_error_reports_missing_dependencies(home, monkeypatch, detail, missing):
    async def launch(**kwargs):
        raise playwright.Error(f"{detail}\nAuthorization: Bearer fake-secret")

    async def stop():
        pass

    async def start():
        return SimpleNamespace(chromium=SimpleNamespace(launch=launch), stop=stop)

    monkeypatch.setattr(playwright, "async_playwright", lambda: SimpleNamespace(start=start))
    async with running_manager(home, configuration) as manager:
        with pytest.raises(BrowserError) as error:
            await manager.session("one", persist=False)
        message = str(error.value)
        if missing:
            assert "缺少系统依赖" in message
            assert "playwright install-deps chromium" in message
            assert "管理员权限" in message
        else:
            assert message == "无法启动 Chromium，请检查 Playwright 和 Chromium 是否已安装"
        assert "fake-secret" not in message
        assert not manager.status()["running"]


async def test_lazy_start_and_exit(home):
    async with running_manager(home, configuration) as manager:
        assert manager.status() == {"running": False, "contexts": 0, "pid": None}
        await open_browser(manager, "one")
        pid = manager.status()["pid"]
        assert manager.status() == {"running": True, "contexts": 1, "pid": pid}
        assert isinstance(pid, int) and pid > 0
        os.kill(pid, 0)
        await manager.close_all()
        assert manager.status() == {"running": False, "contexts": 0, "pid": None}
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


async def test_same_key_reuses_context(shared):
    manager, _, _, pages, _, _ = shared
    original = await manager.session("one", persist=False)
    await original.navigate(f"{pages.url}/login")
    assert await manager.session("one", persist=False) is original
    assert (await original.navigate(f"{pages.url}/whoami")).text.endswith("signed-in")


async def test_max_contexts_evicts_idle(shared):
    manager, anchor, _, _, current, _ = shared
    current.config = configuration(browser_max_contexts=3)
    async with anchor._lock:
        one = await manager.session("one", persist=False)
        two = await manager.session("two", persist=False)
        await one.snapshot()
        pid = manager.status()["pid"]
        three = await manager.session("three", persist=False)
        assert two._page.is_closed()
        assert not one._page.is_closed()
        assert not three._page.is_closed()
        assert manager.status() == {"running": True, "contexts": 3, "pid": pid}


async def test_all_busy_raises(shared):
    manager, anchor, _, pages, current, _ = shared
    current.config = configuration(browser_max_contexts=2)
    async with anchor._lock:
        session = await manager.session("one", persist=False)
        operation = asyncio.create_task(session.navigate(f"{pages.url}/slow"))
        try:
            await asyncio.wait_for(pages.slow_started.wait(), 2)
            with pytest.raises(BrowserError, match="浏览器会话已满，请稍后再试"):
                await manager.session("two", persist=False)
        finally:
            pages.slow_release.set()
            await operation
        assert manager.status()["contexts"] == 2


async def test_idle_timeout_closes(shared):
    manager, anchor, _, _, current, _ = shared
    current.config = configuration(browser_idle_timeout=1)
    session = await manager.session("idle", persist=False)
    async with anchor._lock:
        await session._page.wait_for_event("close", timeout=1800)
        current.config = configuration()
    assert manager.status()["contexts"] == 1
    assert session._page.is_closed()


async def test_persist_login_roundtrip(shared):
    manager, _, home, pages, _, _ = shared
    session = await manager.session("login", persist=True)
    await session.navigate(f"{pages.url}/login")
    assert await manager.close("login") is True
    assert stat.S_IMODE(home.browser_state_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(home.browser_dir.stat().st_mode) == 0o700
    restored = await manager.session("login", persist=True)
    assert restored is not session
    assert (await restored.navigate(f"{pages.url}/whoami")).text.endswith("signed-in")


async def test_non_persist_never_reads_or_writes(shared):
    manager, _, home, pages, _, _ = shared
    persisted = await manager.session("login", persist=True)
    await persisted.navigate(f"{pages.url}/login")
    await manager.close("login")
    original = home.browser_state_file.read_bytes()
    session = await manager.session("one", persist=False)
    assert (await session.navigate(f"{pages.url}/whoami")).text.endswith("anonymous")
    await session.navigate(f"{pages.url}/login")
    await session._context.clear_cookies()
    await manager.close("one")
    assert home.browser_state_file.read_bytes() == original


async def test_corrupt_state_ignored(shared, caplog):
    manager, _, home, pages, _, _ = shared
    home.browser_dir.mkdir(mode=0o700, exist_ok=True)
    home.browser_state_file.write_text("SECRET broken state")
    session = await manager.session("login", persist=True)
    assert (await session.navigate(f"{pages.url}/whoami")).text.endswith("anonymous")
    assert "登录状态" in caplog.text
    assert "SECRET" not in caplog.text


async def test_browser_crash_recovers(home):
    async with running_manager(home, configuration) as manager, web_pages() as pages:
        session = await open_browser(manager, "one")
        pid = manager.status()["pid"]
        operation = asyncio.create_task(session.navigate(f"{pages.url}/slow"))
        try:
            await asyncio.wait_for(pages.slow_started.wait(), 2)
            os.kill(pid, signal.SIGKILL)
            with pytest.raises(BrowserError, match="浏览器已退出，请重新打开网址"):
                await asyncio.wait_for(operation, 2)
            assert manager.status() == {"running": False, "contexts": 0, "pid": None}
            restarted = await manager.session("one", persist=False)
            assert restarted is not session
            assert manager.status()["pid"] != pid
            assert (await restarted.navigate(f"{pages.url}/whoami")).text.endswith("anonymous")
        finally:
            pages.slow_release.set()
            if not operation.done():
                await operation


async def test_env_passed_to_browser(shared):
    manager, _, _, _, _, calls = shared
    pid = manager.status()["pid"]
    proc_environment = Path(f"/proc/{pid}/environ")
    environment = []
    if proc_environment.is_file():
        environment = (await asyncio.to_thread(proc_environment.read_bytes)).split(b"\0")
    # Linux 上 Chromium 改写进程标题时会清掉这块内存，读到全空就改看启动时传入的环境。
    if any(environment):
        assert b"PION_AGENT_BROWSER_TEST=allowed" in environment
        assert not any(item.startswith(b"PION_AGENT_BROWSER_EXCLUDED=") for item in environment)
        assert not any(item.startswith(b"PION_AGENT_BROWSER_DOTENV=") for item in environment)
    else:
        assert calls[0]["PION_AGENT_BROWSER_TEST"] == "allowed"
        assert "PION_AGENT_BROWSER_EXCLUDED" not in calls[0]
        assert "PION_AGENT_BROWSER_DOTENV" not in calls[0]
