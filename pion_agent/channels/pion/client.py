"""Pion IM Bot API 客户端。"""

import asyncio
import json
import math
import tempfile
from contextlib import aclosing
from pathlib import Path
from typing import Any, Literal

import httpx


class BotAPIError(Exception):
    def __init__(self, code: str, message: str, retry_after: float | None = None):
        super().__init__(f"{code}：{message}")
        self.code = code
        self.message = message
        self.retry_after = retry_after


def _retry_delay(value: Any) -> float | None:
    try:
        delay = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return delay if math.isfinite(delay) and delay >= 0 else None


async def _post(http, url, *, secret="", **kwargs) -> httpx.Response:
    try:
        return await http.post(url, follow_redirects=False, **kwargs)
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        message = f"Pion IM请求失败（{type(exc).__name__}）"
        if secret:
            message = message.replace(secret, "***")
    raise BotAPIError("NETWORK_ERROR", message)


def _result(response: httpx.Response, secret: str = "") -> Any:
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        if response.is_success and body.get("ok") is True and "result" in body:
            return body["result"]
        error = body.get("error")
    else:
        error = None
    if not isinstance(error, dict):
        error = {}
    default_code = {401: "INVALID_TOKEN", 429: "RATE_LIMITED"}.get(
        response.status_code, "INVALID_RESPONSE",
    )
    code = str(error.get("code") or default_code)
    message = str(error.get("message") or f"Pion IM返回异常响应（HTTP {response.status_code}）")
    if secret:
        code = code.replace(secret, "***")
        message = message.replace(secret, "***")
    delay = _retry_delay(error.get("retry_after"))
    if delay is None:
        delay = _retry_delay(response.headers.get("Retry-After"))
    raise BotAPIError(code, message, delay)


class BotClient:
    def __init__(self, api_root: str, token: str, *, http: httpx.AsyncClient | None = None):
        self._root = api_root.rstrip("/")
        self._token = token
        self._download_urls: dict[httpx.URL, None] = {}
        self._http = http if http is not None else httpx.AsyncClient(trust_env=False)

    def __repr__(self) -> str:
        return "BotClient()"

    async def call(
        self, method: str, payload: dict | None = None, *,
        files: dict | None = None, timeout: float = 30,
    ) -> Any:
        url = f"{self._root}/bot/v1/{method}"
        body = {"json": payload or {}}
        if files:
            body = {"data": {"payload": json.dumps(payload or {}, ensure_ascii=False)}, "files": files}
        headers = {"Authorization": f"Bearer {self._token}"}
        for attempt in range(2):
            response = await _post(
                self._http, url, secret=self._token, headers=headers, timeout=timeout, **body,
            )
            try:
                return _result(response, self._token)
            except BotAPIError as error:
                if attempt or (response.status_code != 429 and error.code != "RATE_LIMITED"):
                    raise
                delay = error.retry_after if error.retry_after is not None else 1
            await asyncio.sleep(delay)

    async def get_me(self):
        return await self.call("me.get")

    async def poll_events(self, cursor: int, limit: int = 100, timeout: int = 30) -> list[dict]:
        return await self.call(
            "events.poll", {"cursor": cursor, "limit": limit, "timeout": timeout},
            timeout=timeout + 10,
        )

    async def send_text(self, chat_id, text, *, format: str | None = None):
        content = {"type": "text", "text": text}
        if format is not None:
            content["format"] = format
        return await self.call("messages.send", {"chat_id": chat_id, "content": content})

    async def send_buttons(self, chat_id, text, rows: list[list[dict]]):
        return await self.call("messages.send", {
            "chat_id": chat_id,
            "content": {"type": "text", "text": text},
            "reply_markup": {"inline_keyboard": rows},
        })

    async def edit_message(self, chat_id, message_id, text, *, remove_markup: bool = True):
        message_id = int(message_id)
        payload = {"chat_id": chat_id, "message_id": message_id, "text": text}
        if not remove_markup:
            history = await self.call("messages.history", {"chat_id": chat_id, "limit": 100})
            message = next((item for item in history if item["message_id"] == message_id), None)
            if message is None:
                raise BotAPIError("MESSAGE_NOT_FOUND", "无法从最近的消息中取得原键盘")
            if "reply_markup" in message:
                payload["reply_markup"] = message["reply_markup"]
        return await self.call("messages.edit", payload)

    async def answer_interaction(self, interaction_id, text: str | None = None):
        payload = {"interaction_id": interaction_id}
        if text is not None:
            payload["text"] = text
        return await self.call("interactions.answer", payload)

    async def get_file(self, file_id) -> dict:
        info = await self.call("files.get", {"file_id": file_id})
        if not isinstance(info, dict):
            raise BotAPIError("INVALID_RESPONSE", "Pion IM返回了无效的文件信息")
        url = self._download_url(info.get("url"))
        self._download_urls[url] = None
        if len(self._download_urls) > 128:
            del self._download_urls[next(iter(self._download_urls))]
        return info

    @staticmethod
    def _download_url(url) -> httpx.URL:
        if isinstance(url, str) and url:
            try:
                parsed = httpx.URL(url)
                if parsed.scheme in ("http", "https") and parsed.host and not parsed.userinfo:
                    return parsed
            except httpx.InvalidURL:
                pass
        raise BotAPIError("INVALID_DOWNLOAD_URL", "Pion IM文件下载地址无效")

    async def download(self, url, dest: Path, *, max_bytes: int) -> None:
        target = self._download_url(url)
        root = httpx.URL(self._root)
        same_origin = (target.scheme, target.host, target.port) == (
            root.scheme, root.host, root.port,
        )
        signed = target in self._download_urls
        if not same_origin and not signed:
            raise BotAPIError("INVALID_DOWNLOAD_URL", "下载地址未经Pion IM服务授权")

        request = self._http.build_request("GET", target, timeout=60)
        request.headers.pop("Authorization", None)
        if same_origin and not signed:
            request.headers["Authorization"] = f"Bearer {self._token}"
        partial = None
        try:
            response = await self._http.send(
                request, stream=True, follow_redirects=False, auth=None,
            )
            async with aclosing(response):
                response.raise_for_status()
                declared = response.headers.get("Content-Length", "")
                if declared.isascii() and declared.isdecimal() and int(declared) > max_bytes:
                    raise BotAPIError("DOWNLOAD_TOO_LARGE", "文件大小超过下载上限")
                total = 0
                with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as output:
                    partial = Path(output.name)
                    async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                        total += len(chunk)
                        if total > max_bytes:
                            raise BotAPIError("DOWNLOAD_TOO_LARGE", "文件大小超过下载上限")
                        output.write(chunk)
            partial.replace(dest)
        except httpx.HTTPError:
            raise BotAPIError("DOWNLOAD_FAILED", "Pion IM文件下载失败") from None
        finally:
            if partial is not None:
                partial.unlink(missing_ok=True)

    async def send_media(
        self, chat_id, kind: Literal["image", "file"], path: Path, caption: str | None = None,
    ):
        content = {"type": kind, "source": {"attach": "file"}}
        if caption is not None:
            content["caption"] = caption
        with path.open("rb") as handle:
            return await self.call(
                "messages.send", {"chat_id": chat_id, "content": content},
                files={"file": (path.name, handle)}, timeout=60,
            )

    async def start_stream(self, chat_id, *, format="markdown") -> dict:
        return await self.call("messages.startStream", {"chat_id": chat_id, "format": format})

    async def append_stream(self, chat_id, message_id, seq, text):
        return await self.call("messages.appendStream", {
            "chat_id": chat_id, "message_id": message_id, "seq": seq,
            "chunk": {"type": "text_delta", "text": text},
        })

    async def finish_stream(self, chat_id, message_id):
        return await self.call("messages.finishStream", {"chat_id": chat_id, "message_id": message_id})

    async def send_action(self, chat_id, action):
        return await self.call("chats.sendAction", {"chat_id": chat_id, "action": action})

    async def set_commands(self, commands: list[dict]):
        return await self.call("commands.set", {"commands": commands})

    async def aclose(self) -> None:
        await self._http.aclose()
