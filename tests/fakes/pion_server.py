"""供离线测试使用的Pion IM Bot API 服务。"""

import asyncio
import time
from collections import defaultdict, deque

from aiohttp import web

_ERRORS = {
    "INVALID_TOKEN": (401, "Unauthorized"),
    "INTERNAL": (500, "Internal Server Error"),
    "UNAVAILABLE": (503, "Service Unavailable"),
    "PROXY_502": (502, "Bad Gateway"),
    "RATE_LIMITED": (429, "Too Many Requests"),
    "POLL_PREEMPTED": (409, "Poll preempted by another request"),
    "WEBHOOK_ACTIVE": (409, "Webhook is active"),
    "PAIRING_PENDING": (428, "Pairing is pending"),
    "PAIRING_EXPIRED": (410, "Pairing has expired"),
    "PAIRING_DENIED": (403, "Pairing was denied"),
    "PAIRING_SLOW_DOWN": (429, "Poll pairing less frequently"),
    "BAD_REQUEST": (400, "Bad Request"),
    "TEXT_EMPTY": (400, "Text is required"),
    "TEXT_TOO_LONG": (400, "Text is too long"),
    "INVALID_SEQ": (400, "Sequence must be a positive 32-bit integer"),
    "UNSUPPORTED_CHUNK_TYPE": (400, "Unsupported chunk type"),
    "STREAM_SEQ_GAP": (409, "Stream sequence gap"),
    "STREAM_ENDED": (409, "Message is no longer streaming"),
    "STREAM_TOO_LONG": (413, "Stream is too long"),
    "MESSAGE_NOT_FOUND": (404, "Message not found"),
}


def _error(code, retry_after=None, message=None):
    status, default_message = _ERRORS[code]
    if code == "PROXY_502":
        return web.Response(status=status, text=default_message)
    error = {"code": code, "message": message or default_message}
    headers = {}
    if retry_after is not None:
        error["retry_after"] = retry_after
        headers["Retry-After"] = str(retry_after)
    return web.json_response({"ok": False, "error": error}, status=status, headers=headers)


def _message(chat_id, message_id, text, format, *, sender=None, status="sent"):
    content = {"type": "text", "format": format}
    if text:
        content["text"] = text
    return {
        "message_id": message_id, "chat": {"id": chat_id, "type": "private"},
        "from": sender, "date": int(time.time()), "content": content, "status": status,
    }


class FakePionServer:
    def __init__(self, *, enforce_chat_rate=False):
        self.bot_id = "00000000-0000-0000-0000-000000000001"
        self.token = "bcn_bot_" + "a" * 32 + "_" + "b" * 43
        self.calls = defaultdict(list)
        self.authorizations = []
        self.commands = []
        self.messages = []
        self.answered = []
        self.media = []
        self._files = {}
        self.download_authorizations = []
        self._enforce_chat_rate = enforce_chat_rate
        self._chat_writes = {}
        self._errors = defaultdict(deque)
        self._events = []
        self._next_seq = 1
        self._changed = asyncio.Event()
        self._pair_state = "expired"
        self._pair_number = 0
        self._revoked = False

    async def __aenter__(self):
        app = web.Application()
        app.router.add_post("/bot/v1/{method:.+}", self._handle)
        app.router.add_get("/downloads/{file_id}", self._download)
        self._runner = web.AppRunner(app, handler_cancellation=True)
        await self._runner.setup()
        try:
            await web.TCPSite(self._runner, "127.0.0.1", 0).start()
        except BaseException:
            await self._runner.cleanup()
            raise
        port = self._runner.addresses[0][1]
        self.api_root = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *exc):
        await self._runner.cleanup()

    def push_text(
        self, chat_id, user_id, text, *, user_name="小明", kind="text", is_bot=False,
    ) -> int:
        seq = self._next_seq
        sender = None if is_bot is None else {
            "id": user_id, "first_name": user_name, "is_bot": is_bot,
        }
        message = _message(chat_id, seq, text, "plain", sender=sender)
        if kind != "text":
            message["content"] = {"type": kind, "caption": text}
        self.push_event({
            "schema": "1", "event_id": f"evt_{self.bot_id.replace('-', '')}_{seq}",
            "seq": seq, "event_type": "message.created", "create_time": time.time_ns() // 1_000_000,
            "bot_id": self.bot_id,
            "event": {"message": message},
        })
        return seq

    def push_interaction(self, chat_id, user_id, message_id, data) -> str:
        interaction_id = f"cb_{self._next_seq}"
        self.push_event({
            "schema": "1", "event_id": f"evt_{interaction_id}",
            "create_time": time.time_ns() // 1_000_000,
            "event_type": "interaction.created", "bot_id": self.bot_id,
            "event": {
                "id": interaction_id, "source": {"type": "keyboard_button"},
                "from": {"id": user_id, "first_name": "小明", "is_bot": False},
                "message": {"message_id": int(message_id),
                            "chat": {"id": chat_id, "type": "private"}},
                "data": data,
            },
        })
        return interaction_id

    def _push_media(self, chat_id, user_id, kind, name, mime, data, caption):
        file_id = f"file_{self._next_seq}"
        self._files[file_id] = data
        seq = self.push_text(chat_id, user_id, caption, kind=kind)
        self._events[-1]["event"]["message"]["content"]["file"] = {
            "file_id": file_id, "name": name, "mime_type": mime, "size": len(data),
        }
        return seq

    def push_image(self, chat_id, user_id, data: bytes, *, caption=""):
        return self._push_media(chat_id, user_id, "image", "image.png", "image/png", data, caption)

    def push_file(self, chat_id, user_id, name, data: bytes):
        return self._push_media(
            chat_id, user_id, "file", name, "application/octet-stream", data, "",
        )

    async def _download(self, request):
        self.download_authorizations.append(request.headers.get("Authorization"))
        file_id = request.match_info["file_id"]
        if request.query.get("signature") != file_id or file_id not in self._files:
            raise web.HTTPNotFound()
        # 分块应答以测试实际读取时的字节上限。
        response = web.StreamResponse()
        await response.prepare(request)
        await response.write(self._files[file_id])
        return response

    def push_event(self, raw: dict):
        event = dict(raw)
        event.setdefault("seq", self._next_seq)
        self._next_seq = max(self._next_seq, event["seq"] + 1)
        self._events.append(event)
        self._changed.set()

    def fail_next(self, method, code, *, retry_after=None, message=None):
        self._errors[method].append((code, retry_after, message))
        self._changed.set()

    def confirm_pairing(self):
        self._pair_state = "confirmed"

    def deny_pairing(self):
        self._pair_state = "denied"

    def revoke_token(self):
        self._revoked = True
        self._changed.set()

    async def _handle(self, request):
        method = request.match_info["method"]
        if method not in ("pair", "pair/token"):
            auth = request.headers.get("Authorization")
            self.authorizations.append(auth)
            if self._revoked or auth != f"Bearer {self.token}":
                return _error("INVALID_TOKEN")
        upload = None
        try:
            if request.content_type == "multipart/form-data":
                parts = await request.multipart()
                payload = await parts.next()
                if payload is None or payload.name != "payload":
                    return _error("BAD_REQUEST")
                params = await payload.json()
                part = await parts.next()
                if part is not None:
                    if part.name != "file" or not part.filename:
                        return _error("BAD_REQUEST")
                    upload = (part.filename, bytes(await part.read()))
                    if await parts.next() is not None:
                        return _error("BAD_REQUEST")
            else:
                params = await request.json()
            if not isinstance(params, dict):
                return _error("BAD_REQUEST")
        except (ValueError, UnicodeError):
            return _error("BAD_REQUEST")
        self.calls[method].append(params)
        if self._errors[method]:
            return _error(*self._errors[method].popleft())
        try:
            result = (
                await self._dispatch(method, params)
                if upload is None else await self._dispatch(method, params, upload)
            )
        except (KeyError, TypeError):
            return _error("BAD_REQUEST")
        if isinstance(result, web.Response):
            return result
        return web.json_response({"ok": True, "result": result})

    async def _dispatch(self, method, params, upload=None):
        if method == "me.get":
            return {
                "id": self.bot_id, "username": "test_bot", "name": "测试机器人",
                "is_personal": True,
            }
        if method == "events.poll":
            return await self._poll(params)
        if method == "pair":
            self._pair_number += 1
            self._pair_state = "pending"
            self._pair_deadline = time.monotonic() + 600
            self._device_code = f"test-device-{self._pair_number}"
            return {
                "verification_url": f"{self.api_root}/pair/ABCD-EFGH",
                "user_code": "ABCD-EFGH", "device_code": self._device_code,
                "interval": 5, "expires_in": 600,
            }
        if method == "pair/token":
            return self._pair_token(params)
        if method == "commands.set":
            self.commands = params["commands"]
            return True
        if method == "chats.sendAction":
            return True if params["chat_id"] and params["action"] else _error("BAD_REQUEST")
        if method == "interactions.answer":
            self.answered.append(params)
            return True
        if method == "files.get":
            file_id = params["file_id"]
            return {"file_id": file_id, "size": len(self._files[file_id]),
                    "url": f"{self.api_root}/downloads/{file_id}?signature={file_id}"}
        if method == "messages.history":
            return [
                self._message_result(item) for item in reversed(self.messages)
                if item["chat_id"] == params["chat_id"]
            ][:params.get("limit", 20)]
        if method in ("messages.edit", "messages.editMarkup"):
            message = self._find_message(params)
            if message is None:
                return _error("MESSAGE_NOT_FOUND")
            if method == "messages.edit":
                if not params["text"]:
                    return _error("TEXT_EMPTY")
                message["text"] = params["text"]
            message.pop("reply_markup", None)
            if params.get("reply_markup"):
                message["reply_markup"] = params["reply_markup"]
            return self._message_result(message)
        if method == "messages.send" and params["content"]["type"] in ("image", "file"):
            content = params["content"]
            if upload is None or content["source"] != {"attach": "file"}:
                return _error("BAD_REQUEST")
            name, data = upload
            kind = content["type"]
            if len(data) > (10 if kind == "image" else 20) * 2**20:
                return _error("BAD_REQUEST")
            result = self._new_message(method, params)
            if isinstance(result, web.Response):
                return result
            file_id = f"upload_{len(self.media) + 1}"
            self._files[file_id] = data
            self.media.append({
                "chat_id": params["chat_id"], "kind": kind, "name": name,
                "data": data, "caption": content.get("caption"),
            })
            wire_content = {"type": kind, "file": {
                "file_id": file_id, "name": name, "size": len(data),
            }}
            if "caption" in content:
                wire_content["caption"] = content["caption"]
            self.messages[-1]["content"] = wire_content
            return self._message_result(self.messages[-1])
        if method in ("messages.send", "messages.startStream"):
            return self._new_message(method, params)
        if method in ("messages.appendStream", "messages.finishStream"):
            return self._update_stream(method, params)
        return web.Response(status=404)

    def _pair_token(self, params):
        if (self._pair_state == "expired" or params["device_code"] != self._device_code
                or time.monotonic() >= self._pair_deadline):
            return _error("PAIRING_EXPIRED")
        if self._pair_state == "denied":
            return _error("PAIRING_DENIED")
        if self._pair_state == "pending":
            return _error("PAIRING_PENDING")
        self._pair_state = "expired"
        self._revoked = False
        return {"token": self.token, "bot_id": self.bot_id, "api_root": self.api_root}

    async def _poll(self, params):
        cursor = params.get("cursor", 0)
        limit = params.get("limit", 100)
        timeout = params.get("timeout", 0)
        if (any(type(value) is not int for value in (cursor, limit, timeout))
                or not 1 <= limit <= 100 or not 0 <= timeout <= 30):
            return _error("BAD_REQUEST")
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            if self._revoked:
                return _error("INVALID_TOKEN")
            events = sorted(
                (event for event in self._events if event["seq"] >= cursor),
                key=lambda event: event["seq"],
            )
            if events:
                return events[:limit]
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return []
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), remaining)
            except TimeoutError:
                return []

    def _new_message(self, method, params):
        if self._enforce_chat_rate:
            chat_id = params["chat_id"]
            now = time.monotonic()
            if now - self._chat_writes.get(chat_id, float("-inf")) < 1:
                return _error("RATE_LIMITED", retry_after=1)
            self._chat_writes[chat_id] = now

        streaming = method == "messages.startStream"
        content = params if streaming else params["content"]
        text = content.get("text", "")
        format = content.get("format") or "markdown"
        if format not in ("markdown", "plain") or (streaming and text):
            return _error("BAD_REQUEST")
        if not streaming and content["type"] == "text" and not text:
            return _error("TEXT_EMPTY")
        if len(text) > 16000:
            return _error("TEXT_TOO_LONG")
        message_id = len(self.messages) + 1
        self.messages.append({
            "message_id": message_id, "chat_id": params["chat_id"], "text": text,
            "format": format, "finished": not streaming, "seq": 0,
        })
        if params.get("reply_markup"):
            self.messages[-1]["reply_markup"] = params["reply_markup"]
        return self._message_result(self.messages[-1])

    @staticmethod
    def _message_result(message):
        result = _message(
            message["chat_id"], message["message_id"], message["text"], message["format"],
            status="sent" if message["finished"] else "streaming",
        )
        for key in ("reply_markup", "content"):
            if key in message:
                result[key] = message[key]
        return result

    def _find_message(self, params):
        return next((
            item for item in self.messages
            if item["message_id"] == params["message_id"] and item["chat_id"] == params["chat_id"]
        ), None)

    def _update_stream(self, method, params):
        message = self._find_message(params)
        if message is None:
            return _error("MESSAGE_NOT_FOUND")
        if method == "messages.finishStream":
            message["finished"] = True
            return _message(
                message["chat_id"], message["message_id"], message["text"], message["format"],
            )
        if message["finished"]:
            return _error("STREAM_ENDED")
        seq = params["seq"]
        if type(seq) is not int or not 1 <= seq <= 2**31 - 1:
            return _error("INVALID_SEQ")
        chunk = params["chunk"]
        if chunk["type"] != "text_delta":
            return _error("UNSUPPORTED_CHUNK_TYPE")
        delta = chunk["text"]
        if not delta:
            return _error("TEXT_EMPTY")
        if len(delta) > 4000:
            return _error("TEXT_TOO_LONG")
        if seq > message["seq"] + 1:
            return _error("STREAM_SEQ_GAP")
        if seq == message["seq"] + 1:
            if len(message["text"]) + len(delta) > 64000:
                return _error("STREAM_TOO_LONG")
            message["text"] += delta
            message["seq"] = seq
        return {"message_id": message["message_id"], "seq": message["seq"]}
