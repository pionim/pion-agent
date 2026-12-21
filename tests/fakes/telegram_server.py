"""供离线测试使用的 Telegram Bot API 服务。"""

import asyncio
import time
from collections import defaultdict, deque

from aiohttp import web

_DESCRIPTIONS = {
    400: "Bad Request: can't parse entities",
    401: "Unauthorized",
    404: "Not Found",
    409: "Conflict: terminated by other getUpdates request",
    429: "Too Many Requests",
    500: "Internal Server Error",
}


def _error(code, description=None, retry_after=None):
    body = {
        "ok": False, "error_code": code,
        "description": description or _DESCRIPTIONS.get(code, "Telegram API error"),
    }
    if retry_after is not None:
        body["parameters"] = {"retry_after": retry_after}
    return web.json_response(body, status=code)


def _user(user_id, first_name="小明"):
    return {"id": int(user_id), "first_name": first_name, "is_bot": False}


def _chat(chat_id, kind):
    chat = {"id": int(chat_id), "type": kind}
    if kind == "private":
        chat["first_name"] = "小明"
    else:
        chat["title"] = "测试群"
    return chat


class FakeTelegram:
    def __init__(self):
        self.token = "123456:fake_telegram_token"
        self.bot = {
            "id": 123456, "is_bot": True, "first_name": "测试机器人", "username": "pion_test_bot",
            "can_join_groups": True, "can_read_all_group_messages": False,
            "supports_inline_queries": False,
        }
        self.calls = defaultdict(list)
        self.messages = []
        self.webhook = None
        self.commands = []
        self.files = {}
        self._files_by_path = {}
        self._errors = defaultdict(deque)
        self._updates = []
        self._next_update_id = 1
        self._next_message_id = 1
        self._changed = asyncio.Event()
        self._allowed_updates = None

    async def __aenter__(self):
        app = web.Application()
        app.router.add_post("/bot{token}/{method}", self._handle)
        app.router.add_get("/file/bot{token}/{path:.+}", self._download)
        self._runner = web.AppRunner(app, access_log=None, handler_cancellation=True)
        await self._runner.setup()
        try:
            await web.TCPSite(self._runner, "127.0.0.1", 0).start()
        except BaseException:
            await self._runner.cleanup()
            raise
        port = self._runner.addresses[0][1]
        self.api_base = f"http://127.0.0.1:{port}"
        self.api_root = self.api_base
        return self

    async def __aexit__(self, *exc):
        await self._runner.cleanup()

    def fail_next(self, method, code, description=None, *, retry_after=None):
        self._errors[method].append((code, description, retry_after))

    def push_update(self, update):
        update_id = update.get("update_id", self._next_update_id)
        self._next_update_id = max(self._next_update_id, update_id + 1)
        self._updates.append({**update, "update_id": update_id})
        self._changed.set()
        return update_id

    def push_text(self, chat_id, user_id, text, *, chat_kind="private", user_name="小明", **fields):
        message = self._message(_chat(chat_id, chat_kind), _user(user_id, user_name))
        return self.push_update({"message": {**message, "text": text, **fields}})

    def push_callback(self, chat_id, user_id, message_id, data, *, chat_kind="private"):
        message = next((msg for msg in self.messages if msg["message_id"] == message_id), None)
        if message is None:
            message = {**self._message(_chat(chat_id, chat_kind), self.bot), "message_id": message_id}
        return self.push_update({"callback_query": {
            "id": str(self._next_update_id), "from": _user(user_id), "message": message,
            "chat_instance": str(chat_id), "data": data,
        }})

    def add_file(self, file_id, file_path, data, *, chunked=False):
        self.files[file_id] = {
            "file_id": file_id, "file_unique_id": f"unique:{file_id}",
            "file_path": file_path, "file_size": len(data),
        }
        self._files_by_path[file_path] = (data, chunked)

    def _message(self, chat, sender):
        message_id = self._next_message_id
        self._next_message_id += 1
        return {"message_id": message_id, "date": int(time.time()), "chat": chat, "from": sender}

    async def _handle(self, request):
        if request.match_info["token"] != self.token:
            return _error(401)
        method = request.match_info["method"]
        if request.content_type == "multipart/form-data":
            payload = {}
            async for part in await request.multipart():
                payload[part.name] = (
                    await part.text() if part.filename is None
                    else (part.filename, bytes(await part.read()))
                )
        else:
            payload = await request.json()
        self.calls[method].append(payload)
        if self._errors[method]:
            return _error(*self._errors[method].popleft())

        if method == "getMe":
            result = self.bot
        elif method == "getUpdates":
            if self.webhook is not None:
                return _error(409, "Conflict: can't use getUpdates while webhook is active")
            result = await self._poll(payload)
        elif method in ("sendMessage", "sendPhoto", "sendDocument", "sendVoice", "sendAudio"):
            result = self._send(method, payload)
        elif method == "editMessageText":
            result, error = self._edit(payload)
            if error:
                return _error(400, error)
        elif method == "getFile":
            result = self.files.get(payload["file_id"])
            if result is None:
                return _error(400, "Bad Request: invalid file_id")
        elif method == "setWebhook":
            self.webhook = payload.copy()
            result = True
        elif method == "deleteWebhook":
            self.webhook = None
            result = True
        elif method == "setMyCommands":
            self.commands = payload["commands"]
            result = True
        elif method in ("sendChatAction", "answerCallbackQuery"):
            result = True
        else:
            return _error(404)
        return web.json_response({"ok": True, "result": result})

    def _send(self, method, payload):
        chat_id = int(payload["chat_id"])
        result = self._message(_chat(chat_id, "supergroup" if chat_id < 0 else "private"), self.bot)
        if method == "sendMessage":
            result["text"] = payload["text"]
        else:
            key = {
                "sendPhoto": "photo", "sendDocument": "document",
                "sendVoice": "voice", "sendAudio": "audio",
            }[method]
            filename, data = payload[key]
            file_id = f'{key}-{result["message_id"]}'
            self.add_file(file_id, f"{key}/{filename}", data)
            info = {k: v for k, v in self.files[file_id].items() if k != "file_path"}
            result[key] = [dict(info, width=1, height=1)] if key == "photo" else dict(
                info, file_name=filename,
            )
        for field in ("reply_markup", "caption"):
            if field in payload:
                result[field] = payload[field]
        self.messages.append(result)
        return result

    def _edit(self, payload):
        for index, message in enumerate(self.messages):
            if (message["message_id"], message["chat"]["id"]) != (
                int(payload["message_id"]), int(payload["chat_id"]),
            ):
                continue
            edited = {**message, "text": payload["text"]}
            if "reply_markup" in payload:
                edited["reply_markup"] = payload["reply_markup"]
            else:
                edited.pop("reply_markup", None)
            if edited == message:
                return None, "Bad Request: message is not modified"
            self.messages[index] = edited
            return edited, None
        return None, "Bad Request: message to edit not found"

    async def _poll(self, payload):
        offset = payload.get("offset")
        if offset is not None:
            if offset < 0:
                self._updates = self._updates[offset:]
            else:
                self._updates = [u for u in self._updates if u["update_id"] >= offset]
        if "allowed_updates" in payload:
            self._allowed_updates = set(payload["allowed_updates"]) or None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + payload.get("timeout", 0)
        while True:
            updates = [
                u for u in self._updates if self._allowed_updates is None
                or self._allowed_updates.intersection(u)
            ][:payload.get("limit", 100)]
            if updates or loop.time() >= deadline:
                return updates
            self._changed.clear()
            try:
                async with asyncio.timeout_at(deadline):
                    await self._changed.wait()
            except TimeoutError:
                return []

    async def _download(self, request):
        if request.match_info["token"] != self.token:
            return _error(401)
        path = request.match_info["path"]
        self.calls["download"].append(path)
        if self._errors["download"]:
            return _error(*self._errors["download"].popleft())
        if path not in self._files_by_path:
            return _error(404)
        data, chunked = self._files_by_path[path]
        if not chunked:
            return web.Response(body=data)
        response = web.StreamResponse()
        await response.prepare(request)
        for start in range(0, len(data), 8192):
            await response.write(data[start:start + 8192])
        return response
