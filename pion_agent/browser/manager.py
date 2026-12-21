"""Chromium 进程、会话配额和登录状态的生命周期。"""

import asyncio
import json
import logging
import os
import platform
import sys
import time
from collections.abc import Callable
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING

from pion_agent.config import Config, load_env_file
from pion_agent.paths import Home

from .policy import RequestPolicy, RestrictedProxy
from .session import BrowserError, BrowserSession, _write_private

if TYPE_CHECKING:
    from playwright.async_api import Browser, Playwright

_log = logging.getLogger(__name__)
_START_ERROR = "无法启动 Chromium，请检查 Playwright 和 Chromium 是否已安装"
_INSTALL_PLAYWRIGHT = "Playwright 未安装，请运行 pip install 'pion-agent[browser]'"
INSTALL_CHROMIUM_DEPS = "请运行 playwright install-deps chromium（需要管理员权限）"


@lru_cache(maxsize=1)
def _browser_revisions(manifest: Path) -> dict[str, str]:
    browsers = json.loads(manifest.read_text(encoding="utf-8"))["browsers"]
    return {item["name"]: item["revision"] for item in browsers}


def _chromium_paths(headless: bool) -> tuple[Path, ...]:
    spec = find_spec("playwright")
    if spec is None or not spec.origin:
        return ()
    package = Path(spec.origin).parent / "driver" / "package"
    revisions = _browser_revisions(package / "browsers.json")
    # 较早的 Playwright 使用 Chromium 本体运行无头模式。
    shell = headless and "chromium-headless-shell" in revisions
    name = "chromium-headless-shell" if shell else "chromium"
    arm = platform.machine().lower() in {"aarch64", "arm64"}
    arch = "arm64" if arm else "x64"
    # 同时支持 Chrome for Testing 和较早的 Chromium 下载目录。
    if sys.platform == "linux":
        cache = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
        linux_arch = "linux-arm64" if arm else "linux64"
        paths = (
            (f"chrome-headless-shell-{linux_arch}/chrome-headless-shell",
             "chrome-linux/headless_shell")
            if shell else (f"chrome-{linux_arch}/chrome", "chrome-linux/chrome")
        )
    elif sys.platform == "darwin":
        cache = Path.home() / "Library" / "Caches"
        paths = (
            (f"chrome-headless-shell-mac-{arch}/chrome-headless-shell", "chrome-mac/headless_shell",
             f"chrome-mac-{arch}/headless_shell")
            if shell else (
                f"chrome-mac-{arch}/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
                "chrome-mac/Chromium.app/Contents/MacOS/Chromium",
                f"chrome-mac-{arch}/Chromium.app/Contents/MacOS/Chromium",
            )
        )
    elif sys.platform == "win32":
        cache = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
        paths = (
            ("chrome-headless-shell-win64/chrome-headless-shell.exe", "chrome-win/headless_shell.exe")
            if shell else ("chrome-win64/chrome.exe", "chrome-win/chrome.exe")
        )
    else:
        return ()
    override = os.environ.get(
        "PLAYWRIGHT_BROWSERS_PATH", os.environ.get("npm_config_playwright_browsers_path"),
    )
    if override == "0":
        root = package / ".local-browsers"
    elif override:
        root = Path(os.environ.get("INIT_CWD") or Path.cwd()) / override
    else:
        root = Path(cache) / "ms-playwright"
    directory = root / f"{name.replace('-', '_')}-{revisions[name]}"
    return tuple(directory / path for path in paths)


def chromium_installation(config: Config) -> tuple[Path | None, str | None]:
    """检查安装文件，不加载 Playwright 或启动其驱动。"""
    if not BrowserManager.installed():
        return None, _INSTALL_PLAYWRIGHT
    custom = config.browser_executable_path
    try:
        paths = (Path(custom),) if custom is not None else _chromium_paths(config.browser_headless)
        for path in paths:
            if path.is_file():
                return path, None
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        paths = ()
    if custom is not None:
        return None, "Chromium 可执行文件不存在，请检查 browser.executable_path"
    if not paths:
        return None, "无法确定 Chromium 可执行文件路径，请检查 Playwright 安装"
    return None, "Chromium 可执行文件不存在，请运行 playwright install chromium"


def browser_unavailable_reason(config: Config) -> str | None:
    return chromium_installation(config)[1]


class BrowserManager:
    def __init__(self, home: Home, config: Callable[[], Config], *,
                 env: Callable[[], dict[str, str]] | None = None, resolver=None):
        self._home = home
        self._config = config
        self._env = env
        self._resolver = resolver
        self._lock = asyncio.Lock()
        self._browser: Browser | None = None
        self._driver: Playwright | None = None
        self._pid: int | None = None
        self._sessions: dict[str, BrowserSession] = {}
        self._idle_task: asyncio.Task | None = None

    @staticmethod
    @lru_cache(maxsize=1)
    def installed() -> bool:
        return find_spec("playwright") is not None

    async def _start(self, config: Config) -> None:
        if not self.installed():
            raise BrowserError(_START_ERROR)
        try:
            from playwright.async_api import Error, async_playwright
        except ImportError:
            raise BrowserError(_START_ERROR) from None

        try:
            environment = self._env() if self._env is not None else os.environ
            excluded = load_env_file(self._home)
            self._driver = await async_playwright().start()
            self._browser = await self._driver.chromium.launch(
                headless=config.browser_headless,
                executable_path=config.browser_executable_path,
                env={key: value for key, value in environment.items() if key not in excluded},
                args=[
                    "--disable-quic",
                    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                ],
            )
        except (Error, OSError) as exc:
            await self._stop()
            detail = str(exc).lower()
            if ("error while loading shared libraries" in detail
                    or "host system is missing dependencies" in detail):
                raise BrowserError(f"无法启动 Chromium，缺少系统依赖。{INSTALL_CHROMIUM_DEPS}") from None
            raise BrowserError(_START_ERROR) from None
        except BaseException:
            await self._stop()
            raise
        try:
            cdp = await self._browser.new_browser_cdp_session()
            processes = await cdp.send("SystemInfo.getProcessInfo")
            self._pid = next(
                entry["id"] for entry in processes["processInfo"] if entry["type"] == "browser"
            )
            await cdp.detach()
            self._browser.once("disconnected", self._disconnected)
        except (Error, KeyError, StopIteration):
            await self._stop()
            raise BrowserError("无法读取 Chromium 进程状态") from None
        except BaseException:
            await self._stop()
            raise

    async def _disconnected(self, browser: "Browser") -> None:
        async with self._lock:
            if self._browser is browser:
                await self._stop()

    async def _stop(self) -> None:
        if self._idle_task is not None:
            if self._idle_task is not asyncio.current_task():
                self._idle_task.cancel()
            self._idle_task = None
        browser, self._browser = self._browser, None
        driver, self._driver = self._driver, None
        self._pid = None
        sessions, self._sessions = self._sessions, {}
        try:
            if browser is not None and browser.is_connected():
                await browser.close()
        finally:
            try:
                if driver is not None:
                    await driver.stop()
            finally:
                await asyncio.gather(*(
                    session._proxy.close() for session in sessions.values()
                    if session._proxy is not None
                ), return_exceptions=True)

    async def _reap_idle(self) -> None:
        while True:
            await asyncio.sleep(0.25)
            async with self._lock:
                config = self._config()
                now = time.monotonic()
                expired = [
                    key for key, session in self._sessions.items()
                    if not session._lock.locked() and now - session._last_used >= config.browser_idle_timeout
                ]
                for key in expired:
                    # Another session may have started an operation during an earlier close.
                    if not self._sessions[key]._lock.locked():
                        await self._close(key)
                if not self._sessions:
                    await self._stop()
                    return

    def _load_state(self) -> dict | None:
        try:
            state = json.loads(self._home.browser_state_file.read_text(encoding="utf-8"))
            if not isinstance(state, dict) or not all(
                isinstance(state.get(key), list) for key in ("cookies", "origins")
            ):
                raise ValueError
            return state
        except FileNotFoundError:
            return None
        except (OSError, ValueError, RecursionError):
            _log.warning("无法读取浏览器登录状态，已忽略")
            return None

    async def _new_session(self, config: Config, *, persist: bool) -> BrowserSession:
        from playwright.async_api import Error

        policy = RequestPolicy(config.web_allow_private_hosts, self._resolver)
        proxy = None if policy.allow_private else RestrictedProxy(policy)
        context = None
        try:
            options = {
                "viewport": {"width": 1280, "height": 800},
                "accept_downloads": False,
                "service_workers": "block",
            }
            if proxy is not None:
                options["proxy"] = await proxy.start()
            state = self._load_state() if persist else None
            if state is not None:
                try:
                    context = await self._browser.new_context(**options, storage_state=state)
                except (Error, KeyError, TypeError, ValueError):
                    if not self._browser.is_connected():
                        raise
                    _log.warning("无法载入浏览器登录状态，已忽略")
            if context is None:
                context = await self._browser.new_context(**options)
            session = BrowserSession(
                context, policy, proxy, config.browser_navigation_timeout, persist=persist,
            )
            await session._open()
            return session
        except BaseException:
            try:
                if context is not None:
                    await context.close()
            finally:
                if proxy is not None:
                    await proxy.close()
            raise

    async def session(self, key: str, *, persist: bool) -> BrowserSession:
        async with self._lock:
            if self._browser is not None and not self._browser.is_connected():
                await self._stop()
            if key in self._sessions:
                session = self._sessions[key]
                session._last_used = time.monotonic()
                return session
            config = self._config()
            while len(self._sessions) >= config.browser_max_contexts:
                idle = [name for name, session in self._sessions.items() if not session._lock.locked()]
                if not idle:
                    raise BrowserError("浏览器会话已满，请稍后再试")
                await self._close(min(idle, key=lambda name: self._sessions[name]._last_used))
            if self._browser is None:
                await self._start(config)
            from playwright.async_api import Error

            try:
                session = await self._new_session(config, persist=persist)
            except BaseException as exc:
                if not self._sessions or not self._browser.is_connected():
                    await self._stop()
                if isinstance(exc, (Error, OSError)):
                    raise BrowserError("无法创建浏览器会话，请稍后再试") from None
                raise
            self._sessions[key] = session
            if self._idle_task is None:
                self._idle_task = asyncio.create_task(self._reap_idle())
            return session

    async def _close(self, key: str) -> None:
        from playwright.async_api import Error

        session = self._sessions.pop(key)
        session._closing = True
        try:
            if session._persist and self._browser.is_connected():
                try:
                    async with asyncio.timeout(2):
                        state = await session._context.storage_state()
                    self._home.browser_dir.mkdir(mode=0o700, exist_ok=True)
                    self._home.browser_dir.chmod(0o700)
                    _write_private(
                        self._home.browser_state_file, json.dumps(state).encode("utf-8"),
                    )
                except (Error, OSError):
                    _log.warning("无法保存浏览器登录状态")
        finally:
            try:
                await session._context.close()
            except Error:
                if self._browser.is_connected():
                    _log.warning("关闭浏览器上下文失败")
            finally:
                if session._proxy is not None:
                    await session._proxy.close()

    async def close(self, key: str) -> bool:
        async with self._lock:
            if key not in self._sessions:
                return False
            try:
                await self._close(key)
            finally:
                if not self._sessions:
                    await self._stop()
            return True

    async def close_all(self) -> None:
        async with self._lock:
            try:
                for key in tuple(self._sessions):
                    await self._close(key)
            finally:
                await self._stop()

    def status(self) -> dict:
        running = self._browser is not None and self._browser.is_connected()
        return {
            "running": running,
            "contexts": len(self._sessions) if running else 0,
            "pid": self._pid if running else None,
        }
