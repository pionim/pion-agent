"""供离线测试使用的飞书开放平台服务。"""

import asyncio
import json
from collections import defaultdict, deque

from aiohttp import web


class FakeFeishu:
    def __init__(self):
        self.app_id = "cli_test"
        self.app_secret = "fake-app-secret"
        self.token = ""
        self.token_expires_in = 7200
        self.token_expired = False
        self.bot = {
            "open_id": "ou_bot",
            "app_name": "测试机器人",
            "activate_status": 2,
            "avatar_url": "",
            "ip_white_list": [],
        }
        self.calls = defaultdict(list)
        self.authorizations = []
        self.messages = []
        self.updates = []
        self.uploads = []
        self.resources = {}
        self._errors = defaultdict(deque)

    def script_error(self, operation, code, *, msg="scripted error", status=200, headers=None):
        self._errors[operation].append((code, msg, status, headers))

    def expire_token(self):
        self.token_expired = True

    async def __aenter__(self):
        app = web.Application()
        routes = (
            ("POST", "/auth/v3/tenant_access_token/internal", self._token),
            ("GET", "/bot/v3/info", self._bot_info),
            ("POST", "/im/v1/messages", self._send_message),
            ("PATCH", "/im/v1/messages/{message_id}", self._update_card),
            ("POST", "/im/v1/images", self._upload_image),
            ("POST", "/im/v1/files", self._upload_file),
            ("GET", "/im/v1/messages/{message_id}/resources/{file_key}", self._download_resource),
        )
        for method, path, handler in routes:
            app.router.add_route(method, f"/open-apis{path}", handler)
        self._runner = web.AppRunner(app, handler_cancellation=True)
        await self._runner.setup()
        try:
            await web.TCPSite(self._runner, "127.0.0.1", 0).start()
        except BaseException:
            await self._runner.cleanup()
            raise
        self.base_url = f"http://127.0.0.1:{self._runner.addresses[0][1]}"
        return self

    async def __aexit__(self, *exc):
        await self._runner.cleanup()

    @staticmethod
    def _error(code, msg, status=200, headers=None):
        return web.json_response({"code": code, "msg": msg}, status=status, headers=headers)

    @staticmethod
    def _ok(**body):
        return web.json_response({"code": 0, "msg": "ok", **body})

    def _record(self, operation, request, payload, *, authenticated=True):
        self.calls[operation].append(payload)
        if authenticated:
            auth = request.headers.get("Authorization")
            self.authorizations.append(auth)
            if not self.token or self.token_expired or auth != f"Bearer {self.token}":
                return self._error(99991663, "invalid access token", status=401)
        if self._errors[operation]:
            return self._error(*self._errors[operation].popleft())
        return None

    async def _token(self, request):
        payload = await request.json()
        error = self._record("token", request, payload, authenticated=False)
        if error is not None:
            return error
        if payload != {"app_id": self.app_id, "app_secret": self.app_secret}:
            code = 10015 if payload.get("app_id") == self.app_id else 10014
            return self._error(code, "invalid app credentials")
        # 保留一次事件循环切换，让并发令牌请求有机会重叠。
        await asyncio.sleep(0)
        self.token = f"t-fake-token-{len(self.calls['token'])}"
        self.token_expired = False
        return self._ok(tenant_access_token=self.token, expire=self.token_expires_in)

    async def _bot_info(self, request):
        error = self._record("bot_info", request, None)
        return error if error is not None else self._ok(bot=self.bot)

    async def _send_message(self, request):
        payload = await request.json()
        error = self._record("send_message", request, payload)
        if error is not None:
            return error
        if request.query.get("receive_id_type") != "chat_id" or not payload.get("receive_id"):
            return self._error(230001, "invalid receiver", status=400)
        message = {
            "message_id": f"om_{len(self.messages) + 1}",
            "chat_id": payload["receive_id"],
            "msg_type": payload["msg_type"],
            "body": {"content": payload["content"]},
        }
        json.loads(payload["content"])
        self.messages.append(message)
        return self._ok(data=message)

    async def _update_card(self, request):
        payload = await request.json()
        message_id = request.match_info["message_id"]
        error = self._record("update_card", request, (message_id, payload))
        if error is not None:
            return error
        self.updates.append((message_id, json.loads(payload["content"])))
        return self._ok()

    async def _upload_image(self, request):
        return await self._upload(request, "image", {"image_type": "message"})

    async def _upload_file(self, request):
        return await self._upload(request, "file", {})

    async def _upload(self, request, kind, required_fields):
        fields = {}
        parts = await request.multipart()
        async for part in parts:
            fields[part.name] = bytes(await part.read()) if part.filename else await part.text()
        error = self._record(f"upload_{kind}", request, fields)
        if error is not None:
            return error
        if any(fields.get(key) != value for key, value in required_fields.items()):
            return self._error(230001, "invalid upload fields", status=400)
        if kind == "file" and fields.get("file_type") not in {"stream", "opus"}:
            return self._error(230001, "invalid file type", status=400)
        if not isinstance(fields.get(kind), bytes) or (kind == "file" and not fields.get("file_name")):
            return self._error(230001, "missing file", status=400)
        self.uploads.append(fields)
        return self._ok(data={f"{kind}_key": f"{kind}_key_{len(self.uploads)}"})

    async def _download_resource(self, request):
        resource = (
            request.match_info["message_id"], request.match_info["file_key"], request.query.get("type"),
        )
        error = self._record("download_resource", request, resource)
        if error is not None:
            return error
        if resource not in self.resources:
            return self._error(234003, "resource not found", status=400)
        response = web.StreamResponse(headers={"Content-Type": "application/octet-stream"})
        await response.prepare(request)
        await response.write(self.resources[resource])
        await response.write_eof()
        return response
