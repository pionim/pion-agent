"""单个 Chromium 上下文中的页面操作。"""

import asyncio
import os
import re
import struct
import tempfile
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from .policy import RequestPolicy, RestrictedProxy

if TYPE_CHECKING:
    from playwright.async_api import (
        BrowserContext,
        Page,
        Request,
        Route,
        WebSocketRoute,
    )

_ACTION_TIMEOUT = 10_000
_MAX_SCREENSHOT = 10 * 1024 * 1024
_BLOCKED_ADDRESS = "这个地址不允许访问"
_EXITED = "浏览器已退出，请重新打开网址"
_STALE_REF = "引用已失效，请重新取快照"
_SNAPSHOT = Path(__file__).with_name("snapshot.js").read_text(encoding="utf-8")


class BrowserError(Exception):
    pass


@dataclass(frozen=True)
class Snapshot:
    url: str
    title: str
    text: str
    truncated: bool


def _write_private(path: Path, data: bytes) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class BrowserSession:
    def __init__(
        self, context: "BrowserContext", policy: RequestPolicy,
        proxy: RestrictedProxy | None, navigation_timeout: int, *, persist: bool,
    ):
        self._context = context
        self._policy = policy
        self._proxy = proxy
        self._persist = persist
        self._lock = asyncio.Lock()
        self._last_used = time.monotonic()
        self._closing = False
        self._dialogs: list[str] = []
        self._page: Page
        self._pages: list[Page] = []
        self._refs = None
        self._refs_page: Page | None = None
        self._navigation_failures: dict[Page, str] = {}
        self._navigation_requests: dict[Page, Request] = {}
        self._navigation_versions: dict[Page, int] = {}
        self._blocked = False
        self._context.set_default_timeout(_ACTION_TIMEOUT)
        self._context.set_default_navigation_timeout(navigation_timeout * 1000)

    async def _open(self) -> None:
        await self._context.route("**/*", self._route)
        await self._context.route_web_socket("**", self._route_websocket)
        self._context.on("page", self._opened)
        self._context.on("request", self._request_started)
        self._context.on("requestfailed", self._request_failed)
        self._page = await self._context.new_page()

    async def _route(self, route: "Route") -> None:
        from playwright.async_api import Error

        allowed = await self._policy.allows(route.request.url)
        try:
            if allowed:
                await route.continue_()
            else:
                self._blocked = True
                await route.abort("blockedbyclient")
        except Error:
            if not self._closing and self._context.browser.is_connected():
                raise

    async def _route_websocket(self, route: "WebSocketRoute") -> None:
        if await self._policy.allows(route.url):
            route.connect_to_server()
        else:
            self._blocked = True
            await route.close(code=1008, reason=_BLOCKED_ADDRESS)

    @staticmethod
    def _main_page(request: "Request"):
        from playwright.async_api import Error

        if request.is_navigation_request():
            with suppress(Error):
                frame = request.frame
                if frame == frame.page.main_frame:
                    return frame.page
        return None

    def _request_started(self, request: "Request") -> None:
        if (page := self._main_page(request)) is not None:
            self._navigation_requests[page] = request

    def _request_failed(self, request: "Request") -> None:
        if (page := self._main_page(request)) is not None:
            self._navigation_failures[page] = request.url
        # Chromium follows HTTP redirects without calling a Playwright route again.
        if request.redirected_from is not None and not self._policy.allow_private:
            self._blocked |= request.failure in {"net::ERR_SOCKS_CONNECTION_FAILED", "net::ERR_SOCKS_CONNECTION_HOST_UNREACHABLE"}

    async def _opened(self, page: "Page") -> None:
        from playwright.async_api import Error

        self._pages.append(page)
        self._page = page
        self._navigation_versions[page] = 0
        page.on("close", self._page_closed)
        page.on("framenavigated", self._frame_navigated)
        page.on("dialog", self._dismiss)
        page.on("download", self._cancel_download)
        if len(self._pages) > 5:
            oldest = self._pages.pop(0)
            with suppress(Error):
                await oldest.close()

    def _frame_navigated(self, frame) -> None:
        page = frame.page
        if frame == page.main_frame and page in self._navigation_versions:
            self._navigation_versions[page] += 1

    def _page_closed(self, page: "Page") -> None:
        self._navigation_requests.pop(page, None)
        self._navigation_failures.pop(page, None)
        self._navigation_versions.pop(page, None)
        if page in self._pages:
            self._pages.remove(page)
        if self._page is page and self._pages:
            self._page = self._pages[-1]

    async def _dismiss(self, dialog) -> None:
        from playwright.async_api import Error

        self._dialogs.append(dialog.message)
        with suppress(Error):
            await dialog.dismiss()

    async def _cancel_download(self, download) -> None:
        from playwright.async_api import Error

        self._dialogs.append(f"已取消下载：{download.suggested_filename}")
        with suppress(Error):
            await download.cancel()

    @asynccontextmanager
    async def _operation(self):
        from playwright.async_api import Error
        from playwright.async_api import TimeoutError as PlaywrightTimeout

        async with self._lock:
            try:
                if not self._context.browser.is_connected():
                    raise BrowserError(_EXITED)
                if self._closing:
                    raise BrowserError("浏览器会话已关闭，请重新打开网址")
                if self._page.is_closed():
                    self._page = await self._context.new_page()
                yield
            except (PlaywrightTimeout, TimeoutError):
                raise BrowserError("浏览器操作超时，请稍后再试") from None
            except Error:
                if not self._context.browser.is_connected() or (
                    not self._closing and not self._context.pages
                ):
                    raise BrowserError(_EXITED) from None
                failed = self._navigation_failures.get(self._page)
                request = self._navigation_requests.get(self._page)
                target = failed or (request.url if request is not None else None)
                if target and not await self._policy.allows(target):
                    raise BrowserError(_BLOCKED_ADDRESS) from None
                raise BrowserError("浏览器操作失败，请检查页面或重新取快照") from None
            finally:
                self._last_used = time.monotonic()

    async def navigate(self, url: str) -> Snapshot:
        if not re.match(r"^https?://", url, re.IGNORECASE):
            raise BrowserError("只允许打开 HTTP 或 HTTPS 网址")
        async with self._operation():
            if not await self._policy.allows(url):
                raise BrowserError(_BLOCKED_ADDRESS)
            self._blocked = False
            self._navigation_failures.pop(self._page, None)
            await self._page.goto(url, wait_until="domcontentloaded")
            return await self._snapshot()

    async def snapshot(self) -> Snapshot:
        async with self._operation():
            return await self._snapshot()

    async def _snapshot(self) -> Snapshot:
        await self._clear_refs()
        page = self._page
        async with asyncio.timeout(_ACTION_TIMEOUT / 1000):
            data = await page.evaluate_handle(_SNAPSHOT)
            try:
                result = await data.evaluate("""({url, title, text, truncated}) =>
                    ({url, title, text, truncated})""")
                self._refs = await data.get_property("nodes")
                self._refs_page = page
            finally:
                await data.dispose()
        snapshot = Snapshot(**result)
        if self._blocked:
            warning = "\n已拦截不允许访问的网络请求"
            return replace(
                snapshot,
                text=snapshot.text[:20_000 - len(warning)] + warning,
                truncated=snapshot.truncated or len(snapshot.text) + len(warning) > 20_000,
            )
        return snapshot

    async def _clear_refs(self) -> None:
        from playwright.async_api import Error

        if self._refs is not None:
            with suppress(Error):
                await self._refs.dispose()
        self._refs = self._refs_page = None

    @asynccontextmanager
    async def _element(self, ref: int):
        from playwright.async_api import Error

        if self._refs is None or self._refs_page is not self._page or type(ref) is not int or not 1 <= ref <= 300:
            raise BrowserError(_STALE_REF)
        try:
            handle = await self._refs.get_property(str(ref - 1))
        except Error:
            if not self._context.browser.is_connected():
                raise BrowserError(_EXITED) from None
            raise BrowserError(_STALE_REF) from None
        try:
            element = handle.as_element()
            if element is None or not await element.evaluate(
                """(element, ref) => element.isConnected &&
                    element.matches(`[data-pion-ref="${ref}"]`)""", ref,
            ):
                raise BrowserError(_STALE_REF)
            yield element
        finally:
            with suppress(Error):
                await handle.dispose()

    def _navigation_marker(self):
        page = self._page
        return page, self._navigation_versions.get(page, 0)

    @asynccontextmanager
    async def _action(self, before):
        page = self._page
        request = self._navigation_requests.get(page)
        self._navigation_failures.pop(page, None)
        async with asyncio.timeout(_ACTION_TIMEOUT / 1000):
            yield
        if self._navigation_marker() == before and self._navigation_requests.get(page) is request:
            await asyncio.sleep(0.1)
        current = self._page
        navigated = self._navigation_marker() != before
        if navigated or self._navigation_requests.get(current) is not request:
            failed = self._navigation_failures.get(current)
            if failed and not await self._policy.allows(failed):
                raise BrowserError(_BLOCKED_ADDRESS)
            await current.wait_for_load_state("domcontentloaded")
        if self._navigation_marker() != before:
            await self._clear_refs()

    async def _action_result(self, before) -> dict:
        result = {
            "url": self._page.url,
            "title": await self._page.title(),
            "navigated": self._navigation_marker() != before,
            "dialogs": self._dialogs.copy(),
        }
        if self._blocked:
            result["dialogs"].append("已拦截不允许访问的网络请求")
            self._blocked = False
        self._dialogs.clear()
        return result

    async def click(self, ref: int) -> dict:
        async with self._operation():
            before = self._navigation_marker()
            async with self._action(before), self._element(ref) as element:
                await element.click()
            return await self._action_result(before)

    async def type(self, ref: int, text: str, *, submit: bool = False) -> dict:
        async with self._operation():
            before = self._navigation_marker()
            async with self._action(before), self._element(ref) as element:
                options = await element.evaluate("""element => element.localName === "select"
                    ? Array.from(element.options, option => [option.label, option.value]) : null""")
                if options is None:
                    await element.fill(text)
                else:
                    index = next((i for i, option in enumerate(options) if text in option), None)
                    if index is None:
                        choices = " | ".join(f"{label} ({value})" for label, value in options)
                        raise BrowserError(f"找不到这个选项，可选项：{choices[:1000]}")
                    await element.select_option(index=index)
                if submit:
                    await element.press("Enter")
            return await self._action_result(before)

    async def scroll(self, direction: Literal["up", "down"]) -> dict:
        if direction not in {"up", "down"}:
            raise BrowserError("滚动方向必须是 up 或 down")
        async with self._operation():
            before = self._navigation_marker()
            await self._page.evaluate(
                """sign => scrollBy({top: sign * innerHeight, behavior: "instant"})""",
                -1 if direction == "up" else 1,
            )
            return await self._action_result(before)

    async def press(self, key: str) -> dict:
        async with self._operation():
            before = self._navigation_marker()
            async with self._action(before):
                await self._page.keyboard.press(key)
            return await self._action_result(before)

    async def back(self) -> Snapshot:
        async with self._operation():
            self._blocked = False
            self._navigation_failures.pop(self._page, None)
            await self._page.go_back(wait_until="domcontentloaded")
            return await self._snapshot()

    async def screenshot(self, path: Path, *, full_page: bool = False) -> dict:
        async with self._operation():
            png = await self._page.screenshot(type="png", full_page=full_page)
            if full_page and len(png) > _MAX_SCREENSHOT:
                png = await self._page.screenshot(type="png")
            width, height = struct.unpack_from(">II", png, 16)
            try:
                _write_private(path, png)
            except OSError:
                raise BrowserError("无法保存浏览器截图") from None
            return {"width": width, "height": height}
