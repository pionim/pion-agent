import asyncio
import hashlib
import hmac
import json
import logging
import threading
from base64 import b64decode
from collections.abc import Awaitable, Callable
from concurrent.futures import CancelledError as ThreadCancelled
from dataclasses import dataclass, field
from functools import partial
from types import SimpleNamespace
from typing import Protocol

from aiohttp import web

from pion_agent.errors import UserFacingError

MESSAGE_RECEIVE = "im.message.receive_v1"
CARD_ACTION = "card.action.trigger"
CALLBACK_TIMEOUT = 2.5
_INSTALL_HINT = "飞书长连接需要额外的依赖，请执行：pip install 'pion-agent[feishu]'"
_logger = logging.getLogger(__name__)
_sdk_lock = threading.Lock()


@dataclass(frozen=True)
class FeishuEvent:
    event_id: str
    type: str
    body: dict = field(repr=False)


class EventSource(Protocol):
    async def start(self, on_event: Callable[[FeishuEvent], Awaitable[dict | None]]) -> None: ...

    async def stop(self) -> None: ...


async def _dispatch(on_event, event: FeishuEvent) -> dict | None:
    try:
        return await on_event(event)
    except Exception:  # noqa: BLE001 — 事件处理器来自网关或插件。
        # 事件处理异常可能带有消息内容或令牌。
        _logger.warning("处理飞书事件失败。")
        return None


def _event_from_envelope(payload: dict) -> FeishuEvent | None:
    header, body = payload.get("header"), payload.get("event")
    if not isinstance(header, dict) or not isinstance(body, dict):
        return None
    event_id, event_type = header.get("event_id"), header.get("event_type")
    if not isinstance(event_id, str) or not event_id:
        return None
    if event_type not in (MESSAGE_RECEIVE, CARD_ACTION):
        return None
    return FeishuEvent(event_id, event_type, body)


def _matches(value: object, expected: str) -> bool:
    return isinstance(value, str) and hmac.compare_digest(value.encode(), expected.encode())


def _decrypt(payload: dict, key: str) -> dict:
    encrypted = payload.get("encrypt")
    if not isinstance(encrypted, str):
        raise TypeError
    try:
        from Crypto.Cipher import AES
        from Crypto.Util.Padding import unpad
    except ImportError:
        raise UserFacingError(_INSTALL_HINT) from None

    data = b64decode(encrypted, validate=True)
    iv, ciphertext = data[:AES.block_size], data[AES.block_size:]
    cipher = AES.new(hashlib.sha256(key.encode()).digest(), AES.MODE_CBC, iv)
    decoded = json.loads(unpad(cipher.decrypt(ciphertext), AES.block_size))
    return decoded if isinstance(decoded, dict) else {}


class WebhookSource:
    def __init__(self, host, port, path, *, verification_token: str, encrypt_key: str = ""):
        self._host, self._port, self._path = host, port, path
        self._token = verification_token
        self._encrypt_key = encrypt_key
        self._runner: web.AppRunner | None = None
        self._tasks: set[asyncio.Task] = set()

    async def start(self, on_event: Callable[[FeishuEvent], Awaitable[dict | None]]) -> None:
        if self._runner is not None:
            return

        async def receive(request: web.Request) -> web.StreamResponse:
            raw = await request.read()
            try:
                payload = self._verify(raw, request.headers)
            except (TypeError, ValueError, RecursionError):
                raise web.HTTPForbidden() from None
            except UserFacingError as error:
                raise web.HTTPServiceUnavailable(text=str(error)) from None

            if payload.get("type") == "url_verification":
                challenge = payload.get("challenge")
                if not isinstance(challenge, str):
                    raise web.HTTPForbidden()
                return web.json_response({"challenge": challenge})

            event = _event_from_envelope(payload)
            if event is None:
                return web.json_response({})
            if event.type == CARD_ACTION:
                try:
                    async with asyncio.timeout(CALLBACK_TIMEOUT):
                        return web.json_response(await _dispatch(on_event, event) or {})
                except TimeoutError:
                    return web.json_response({})

            # 先将应答写入连接，再交给可能耗时的网关处理。
            response = web.json_response({})
            await response.prepare(request)
            await response.write_eof()
            task = asyncio.create_task(_dispatch(on_event, event))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            return response

        app = web.Application()
        app.router.add_post(self._path, receive)
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            await web.TCPSite(runner, self._host, self._port).start()
        except BaseException:
            await runner.cleanup()
            raise
        self._runner = runner

    def _verify(self, raw: bytes, headers) -> dict:
        unsigned_challenge = False
        if self._encrypt_key:
            timestamp = headers.get("X-Lark-Request-Timestamp", "")
            nonce = headers.get("X-Lark-Request-Nonce", "")
            signature = headers.get("X-Lark-Signature", "")
            unsigned_challenge = not (timestamp or nonce or signature)
            if not unsigned_challenge:
                signed = (timestamp + nonce + self._encrypt_key).encode() + raw
                if not timestamp or not nonce or not _matches(
                    signature, hashlib.sha256(signed).hexdigest(),
                ):
                    raise ValueError

        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise TypeError
        if self._encrypt_key:
            payload = _decrypt(payload, self._encrypt_key)
        if payload.get("type") == "url_verification":
            token = payload.get("token")
        else:
            # 开放平台的 URL 验证可缺少签名，普通推送必须通过签名。
            header = payload.get("header")
            if unsigned_challenge or not isinstance(header, dict):
                raise ValueError
            token = header.get("token")
        if not self._token or not _matches(token, self._token):
            raise ValueError
        return payload

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class WebsocketSource:
    def __init__(self, app_id, app_secret, *, domain):
        self._app_id, self._app_secret, self._domain = app_id, app_secret, domain
        self._thread: threading.Thread | None = None
        self._stop_client: Callable[[], None] | None = None
        self._stopping = threading.Event()
        self._dispatching: set[asyncio.Task] = set()
        self.receive_error: str | None = None

    async def start(self, on_event: Callable[[FeishuEvent], Awaitable[dict | None]]) -> None:
        if self._thread is not None:
            return
        try:
            import lark_oapi as lark
            from lark_oapi.event.callback.model.p2_card_action_trigger import (
                P2CardActionTriggerResponse,
            )
            from lark_oapi.ws import client as sdk
        except ImportError:
            raise UserFacingError(_INSTALL_HINT) from None

        main_loop = asyncio.get_running_loop()
        ready = main_loop.create_future()
        self._stopping.clear()
        self.receive_error = None

        async def dispatch(event: FeishuEvent) -> dict | None:
            if self._stopping.is_set():
                return None
            task = asyncio.current_task()
            self._dispatching.add(task)
            try:
                return await _dispatch(on_event, event)
            finally:
                self._dispatching.discard(task)

        def forward(data):
            if self._stopping.is_set():
                return None
            event = _event_from_envelope(json.loads(lark.JSON.marshal(data)))
            if event is None:
                return None
            future = asyncio.run_coroutine_threadsafe(dispatch(event), main_loop)
            if event.type == CARD_ACTION:
                try:
                    return future.result(timeout=CALLBACK_TIMEOUT)
                except (TimeoutError, ThreadCancelled):
                    future.cancel()
            return None

        def finish_start(ok: bool) -> None:
            if not ready.done():
                ready.set_result(ok)
            elif not ok and not self._stopping.is_set():
                self.receive_error = "飞书长连接已退出。"
                _logger.warning(self.receive_error)

        def make_client():
            handler = (
                lark.EventDispatcherHandler.builder("", "")
                .register_p2_im_message_receive_v1(forward)
                .register_p2_card_action_trigger(
                    lambda data: P2CardActionTriggerResponse(forward(data) or {}),
                )
                .build()
            )
            return self._client_class(lark.ws.Client)(
                self._app_id, self._app_secret, domain=self._domain, event_handler=handler,
                log_level=lark.LogLevel.CRITICAL,
            )

        def worker() -> None:
            # SDK 的阻塞式 start() 使用模块级循环，单进程只运行一个客户端。
            if not _sdk_lock.acquire(blocking=False):
                main_loop.call_soon_threadsafe(finish_start, False)
                return
            log_level = sdk.logger.level
            try:
                self._run_client(sdk, make_client, partial(main_loop.call_soon_threadsafe, finish_start))
            except Exception:  # noqa: BLE001 — SDK 网络和初始化异常不得携带凭据。
                return
            finally:
                sdk.logger.setLevel(log_level)
                _sdk_lock.release()
                main_loop.call_soon_threadsafe(finish_start, False)

        self._thread = threading.Thread(target=worker, name="feishu-ws", daemon=True)
        self._thread.start()
        try:
            if not await ready:
                raise UserFacingError("无法启动飞书长连接")
        except BaseException:
            await self.stop()
            raise

    def _run_client(self, sdk, make_client, notify) -> None:
        loop = asyncio.new_event_loop()

        active = False
        client = None

        def request_stop() -> None:
            def stop_active_loop() -> None:
                if active:
                    loop.stop()

            try:
                loop.call_soon_threadsafe(stop_active_loop)
            except RuntimeError:
                pass  # SDK 线程已关闭循环。

        self._stop_client = request_stop
        original_loop, original_requests = sdk.loop, sdk.requests
        try:
            asyncio.set_event_loop(loop)
            sdk.loop = loop
            with original_requests.Session() as session:
                session.trust_env = False
                # SDK 的同步端点发现请求没有超时，显式限定它的连接及读取时间。
                sdk.requests = SimpleNamespace(post=partial(session.post, timeout=(5, 5)))
                if not self._stopping.is_set():
                    client = make_client()
                    active = True
                    loop.call_soon(notify, True)
                    client.start()
        finally:
            active = False
            try:
                tasks = asyncio.all_tasks(loop)
                for task in tasks:
                    task.cancel()
                if tasks:
                    loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
                if client is not None:
                    loop.run_until_complete(client._disconnect())
            finally:
                sdk.loop, sdk.requests = original_loop, original_requests
                self._stop_client = None
                asyncio.set_event_loop(None)
                loop.close()

    def _client_class(self, base):
        source = self

        class Client(base):
            # SDK 初次连接和每次自动重连都经过 _connect，包括 HTTP 端点发现。
            async def _connect(self) -> None:
                try:
                    await super()._connect()
                except Exception:
                    # 异常仍由 SDK 的重连流程处理。
                    source.receive_error = "飞书收件长连接建立失败。"
                    raise
                source.receive_error = None

            async def _disconnect(self) -> None:
                if not source._stopping.is_set() and source.receive_error is None:
                    source.receive_error = "飞书收件长连接已断开。"
                await super()._disconnect()

        return Client

    async def stop(self) -> None:
        thread = self._thread
        if thread is None:
            return
        self._stopping.set()
        tasks = self._dispatching - {asyncio.current_task()}
        for task in tasks:
            task.cancel()
        stop_client = self._stop_client
        if stop_client is not None:
            stop_client()
        await asyncio.to_thread(thread.join)
        await asyncio.gather(*tasks, return_exceptions=True)
        self._thread = None
