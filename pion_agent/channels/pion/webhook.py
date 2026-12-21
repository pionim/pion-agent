"""Pion IM Webhook 的 HTTP 接收与签名校验。"""

import hmac
import json
import time
from collections.abc import Awaitable, Callable

from aiohttp import web


def verify_signature(
    secret: str, timestamp: str, body: bytes, signature: str, *, now: float,
) -> bool:
    try:
        seconds = int(timestamp)
        if timestamp != str(seconds) or abs(now - seconds) > 300:
            return False
    except (ValueError, OverflowError):
        return False

    payload = f"v1:{timestamp}:".encode() + body
    digest = hmac.digest(secret.encode(), payload, "sha256").hex()
    expected = f"v1={digest}".encode()
    return any(
        hmac.compare_digest(expected, candidate.strip().encode())
        for candidate in signature.split(",")
    )


def _reject_non_json_number(value: str) -> None:
    raise ValueError("JSON 数值必须有限")


class WebhookReceiver:
    def __init__(
        self, secret: str, host: str, port: int, path: str,
        on_event: Callable[[dict], Awaitable[None]],
    ):
        self.port = port
        self._secret = secret
        self._host = host
        self._bind_port = port
        self._path = path
        self._on_event = on_event
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        if self._runner is not None:
            return
        app = web.Application()
        app.router.add_post(self._path, self._receive)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, self._host, self._bind_port).start()
        except BaseException:
            await runner.cleanup()
            raise
        self.port = runner.addresses[0][1]
        self._runner = runner

    async def stop(self) -> None:
        runner, self._runner = self._runner, None
        if runner is not None:
            await runner.cleanup()

    async def _receive(self, request: web.Request) -> web.Response:
        body = await request.read()
        timestamp_header, signature_header = "X-Pion-Timestamp", "X-Pion-Signature"
        if timestamp_header not in request.headers and signature_header not in request.headers:
            timestamp_header, signature_header = "X-Beacon-Timestamp", "X-Beacon-Signature"
        timestamp = request.headers.get(timestamp_header, "")
        signature = ",".join(request.headers.getall(signature_header, ()))
        if not verify_signature(self._secret, timestamp, body, signature, now=time.time()):
            return web.Response(status=401)
        try:
            event = json.loads(body, parse_constant=_reject_non_json_number)
        except (ValueError, RecursionError):
            return web.Response(status=400)
        if not isinstance(event, dict):
            return web.Response(status=400)
        if event.get("event_type") == "url_verification":
            challenge = event.get("challenge")
            if not isinstance(challenge, str):
                return web.Response(status=400)
            return web.json_response({"challenge": challenge})
        await self._on_event(event)
        return web.Response(status=200)
