import asyncio
import re
import stat
import time
from dataclasses import replace

import pytest
import pytest_asyncio
from fakes.web_pages import web_pages

from pion_agent.browser import BrowserError, BrowserManager
from pion_agent.config import Config
from pion_agent.paths import resolve_home

pytest.importorskip("playwright")
pytestmark = pytest.mark.asyncio(loop_scope="module")


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def browser_suite(tmp_path_factory):
    home = resolve_home(env={"PION_AGENT_HOME": str(tmp_path_factory.mktemp("browser-session"))})
    config = Config({}, None, None)
    active = replace(config, web_allow_private_hosts=True)
    manager = BrowserManager(home, lambda: active)
    try:
        try:
            await manager.session("anchor", persist=False)
        except BrowserError as exc:
            if str(exc) == "无法启动 Chromium，请检查 Playwright 和 Chromium 是否已安装":
                pytest.skip(str(exc))
            raise

        def set_private(allow):
            nonlocal active
            active = replace(config, web_allow_private_hosts=allow)

        async with web_pages() as pages:
            yield manager, pages, set_private
    finally:
        await manager.close_all()


@pytest_asyncio.fixture(loop_scope="module")
async def browser_page(browser_suite):
    manager, pages, set_private = browser_suite
    set_private(True)
    session = await manager.session("test", persist=False)
    try:
        yield session, pages
    finally:
        await manager.close("test")


def ref(snapshot, label):
    return int(re.search(rf'^\[(\d+)\].*"{label}"', snapshot.text, re.MULTILINE)[1])


async def test_form_roundtrip(browser_page):
    session, pages = browser_page
    shot = await session.navigate(f"{pages.url}/form")
    for field in ('textbox "用户名"', 'select "国家"', 'checkbox "记住我"', 'button "登录"'):
        assert field in shot.text
    await session.type(ref(shot, "用户名"), "小明")
    await session.type(ref(shot, "密码"), "secret!")
    await session.type(ref(shot, "国家"), "美国")
    await session.click(ref(shot, "记住我"))
    result = await session.click(ref(shot, "登录"))
    assert result["navigated"] is True
    assert result["url"] == f"{pages.url}/submit"
    assert pages.forms[-1] == {"user": "小明", "password": "secret!", "country": "us", "remember": "on"}


async def test_password_value_hidden(browser_page):
    session, pages = browser_page
    shot = await session.navigate(f"{pages.url}/form")
    await session.type(ref(shot, "密码"), "secret!")
    shot = await session.snapshot()
    assert "secret!" not in shot.text
    assert 'textbox "密码" value="•••"' in shot.text


async def test_spoofed_refs_ignored(browser_page):
    session, pages = browser_page
    shot = await session.navigate(f"{pages.url}/spoof")
    assert ref(shot, "真实") == 1
    assert await session._page.locator("[data-pion-ref]").count() == 1
    await session._page.evaluate("""() => {
        const fake = document.querySelector('p');
        fake.hidden = false;
        fake.setAttribute('data-pion-ref', '1');
        fake.onclick = () => document.title = 'spoofed';
        document.querySelector('button').onclick = () => document.title = 'real';
    }""")
    assert (await session.click(1))["title"] == "real"


async def test_huge_page_truncated(browser_page):
    session, pages = browser_page
    start = time.monotonic()
    shot = await session.navigate(f"{pages.url}/huge")
    assert time.monotonic() - start < 5
    assert shot.truncated is True
    assert len(re.findall(r"^\[\d+\]", shot.text, re.MULTILINE)) == 300
    assert await session._page.locator("[data-pion-ref]").count() == 300
    assert len(shot.text) <= 20_000

    shot = await session.navigate(f"{pages.url}/long-text")
    assert shot.truncated is True
    assert len(shot.text) == 20_000
    assert shot.text.endswith("字")

    shot = await session.navigate(f"{pages.url}/long-input")
    assert shot.truncated is True
    assert len(shot.text) <= 20_000
    await session.type(ref(shot, "很长的值"), "替换")
    assert 'value="替换"' in (await session.snapshot()).text


async def test_stale_ref(browser_page):
    session, pages = browser_page
    shot = await session.navigate(f"{pages.url}/form")
    old_ref = ref(shot, "登录")
    await session.navigate(f"{pages.url}/whoami")
    with pytest.raises(BrowserError, match="重新取快照"):
        await session.click(old_ref)


@pytest_asyncio.fixture(loop_scope="module")
async def restricted_page(browser_suite):
    manager, pages, set_private = browser_suite
    set_private(False)
    session = await manager.session("restricted", persist=False)
    try:
        async def main_document(route):
            # Only the main document is served locally. Subsequent traffic uses Chromium.
            name = route.request.url.rsplit("/", 1)[1]
            assert route.request.is_navigation_request()
            assert await session._policy.allows(route.request.url)
            if name == "redirect-private":
                await route.fulfill(status=302, headers={"Location": f"{pages.private_url}/redirect"})
            else:
                await route.fulfill(content_type="text/html; charset=utf-8", body=pages.html(name))

        await session._page.route("http://8.8.8.8/*", main_document)
        yield session, pages
    finally:
        await manager.close("restricted")


async def test_redirect_to_private_blocked(restricted_page):
    session, pages = restricted_page
    with pytest.raises(BrowserError, match="这个地址不允许访问"):
        await session.navigate("http://8.8.8.8/redirect-private")
    assert pages.private_hits["/redirect"] == 0


async def test_subresource_private_blocked(restricted_page):
    session, pages = restricted_page
    await session.navigate("http://8.8.8.8/subresource")
    await session._page.wait_for_function("result.textContent === '请求已拦截'", timeout=1000)
    assert "已拦截不允许访问的网络请求" in (await session.snapshot()).text
    assert pages.private_hits["/resource"] == 0


async def test_websocket_private_blocked(restricted_page):
    session, pages = restricted_page
    await session.navigate("http://8.8.8.8/websocket")
    await session._page.wait_for_function("result.textContent === '连接已拦截'", timeout=1000)
    assert "已拦截不允许访问的网络请求" in (await session.snapshot()).text
    assert pages.private_hits["/socket"] == 0


async def test_non_http_url_rejected(browser_page):
    session, _ = browser_page
    requests = []
    session._page.on("request", lambda request: requests.append(request.url))
    with pytest.raises(BrowserError):
        await session.navigate("file:///etc/passwd")
    assert session._page.url == "about:blank"
    assert requests == []


async def test_dialog_dismissed_and_reported(browser_page):
    session, pages = browser_page
    shot = await session.navigate(f"{pages.url}/dialog")
    assert (await session.click(ref(shot, "提醒")))["dialogs"] == ["你好"]
    assert (await session.press("Escape"))["dialogs"] == []


async def test_popup_becomes_current(browser_page):
    session, pages = browser_page
    shot = await session.navigate(f"{pages.url}/popup")
    result = await session.click(ref(shot, "新页面"))
    assert result["navigated"] is True
    assert (await session.snapshot()).url == f"{pages.url}/whoami"


async def test_download_cancelled(browser_page):
    session, pages = browser_page
    shot = await session.navigate(f"{pages.url}/download")
    async with session._page.expect_download(timeout=1500) as download:
        result = await session.click(ref(shot, "下载"))
    assert result["dialogs"] == ["已取消下载：example.txt"]
    assert await (await download.value).failure()


async def test_shadow_dom_elements_listed(browser_page):
    session, pages = browser_page
    shot = await session.navigate(f"{pages.url}/shadow")
    assert 'button "影子"' in shot.text
    await session.click(ref(shot, "影子"))


async def test_iframe_listed_without_ref(browser_page):
    session, pages = browser_page
    shot = await session.navigate(f"{pages.url}/iframe")
    assert f"[iframe] {pages.url}/form" in shot.text.splitlines()
    assert 'textbox "用户名"' not in shot.text
    assert not re.search(r"^\[\d+\]", shot.text, re.MULTILINE)


async def test_select_unknown_option_lists_choices(browser_page):
    session, pages = browser_page
    shot = await session.navigate(f"{pages.url}/form")
    with pytest.raises(BrowserError, match=r"中国.*美国"):
        await session.type(ref(shot, "国家"), "月球")


async def test_scroll_and_back(browser_page):
    session, pages = browser_page
    await session.navigate(f"{pages.url}/form")
    await session.navigate(f"{pages.url}/scroll")
    await session.scroll("down")
    assert await session._page.evaluate("scrollY") == 800
    await session.scroll("up")
    assert await session._page.evaluate("scrollY") == 0
    assert (await session.back()).url == f"{pages.url}/form"


async def test_screenshot_png(browser_page, tmp_path):
    session, pages = browser_page
    await session.navigate(f"{pages.url}/scroll")
    path = tmp_path / "shot.png"
    assert await session.screenshot(path) == {"width": 1280, "height": 800}
    assert path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


async def test_page_limit_keeps_latest_tab(browser_page):
    session, pages = browser_page
    original = session._page
    for _ in range(5):
        shot = await session.navigate(f"{pages.url}/popup")
        await session.click(ref(shot, "新页面"))
    assert original.is_closed()
    assert len(session._context.pages) == 5


async def test_session_operations_are_serial(browser_page):
    session, pages = browser_page
    navigation = asyncio.create_task(session.navigate(f"{pages.url}/slow"))
    try:
        await asyncio.wait_for(pages.slow_started.wait(), 2)
        snapshot = asyncio.create_task(session.snapshot())
        await asyncio.sleep(0)
        assert not snapshot.done()
    finally:
        pages.slow_release.set()
        await navigation
    assert (await snapshot).url == f"{pages.url}/slow"
