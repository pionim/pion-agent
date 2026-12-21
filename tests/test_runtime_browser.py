import os

import pytest
from fakes.web_pages import web_pages
from test_run import configure_model

from pion_agent.browser import BrowserError, BrowserManager
from pion_agent.cli.main import build_runtime
from pion_agent.config import update_config


async def test_runtime_browser_is_lazy(home):
    configure_model(home, "http://127.0.0.1:1/v1")
    runtime = build_runtime(home)
    try:
        manager = runtime._services["browser"]
        assert isinstance(manager, BrowserManager)
        assert manager.status() == {"running": False, "contexts": 0, "pid": None}
        assert runtime.agent._services["browser"] is manager
    finally:
        try:
            await runtime.aclose()
        finally:
            runtime.store.close()


async def test_runtime_without_model_closes_browser_service(home):
    runtime = build_runtime(home, with_model=False)
    try:
        assert runtime.model is None
        assert isinstance(runtime._services["browser"], BrowserManager)
        await runtime.aclose()
        assert runtime._services["browser"].status()["running"] is False
    finally:
        runtime.store.close()


async def test_runtime_close_reaps_chromium(home):
    pytest.importorskip("playwright")
    configure_model(home, "http://127.0.0.1:1/v1")
    update_config(home, "web.allow_private_hosts", True)
    runtime = build_runtime(home)
    try:
        manager = runtime._services["browser"]
        try:
            session = await manager.session("1", persist=False)
        except BrowserError as exc:
            if str(exc) == "无法启动 Chromium，请检查 Playwright 和 Chromium 是否已安装":
                pytest.skip(str(exc))
            raise
        async with web_pages() as pages:
            url = f"{pages.url}/form"
            assert (await session.navigate(url)).title == "form"
            update_config(home, "web.allow_private_hosts", False)
            await runtime.reload()
            fresh = await manager.session("2", persist=False)
            with pytest.raises(BrowserError, match="这个地址不允许访问"):
                await fresh.navigate(url)
            assert (await session.navigate(url)).title == "form"
        pid = manager.status()["pid"]
        assert pid is not None
        os.kill(pid, 0)
    finally:
        try:
            await runtime.aclose()
        finally:
            runtime.store.close()

    assert manager.status() == {"running": False, "contexts": 0, "pid": None}
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
