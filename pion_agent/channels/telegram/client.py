"""Telegram Bot API 的异步 HTTP 客户端。"""

import asyncio
import json
import logging
import math
import tempfile
from collections.abc import Sequence
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import quote

import httpx

from pion_agent.channels.base import Command
from pion_agent.errors import UserFacingError

_MESSAGES = {
    401: "Telegram 的机器人 Token 无效，请重新运行 pion-agent setup",
    409: "另一个程序正在用同一个 Token 收消息，或这个机器人设置了 Webhook",
}
_secrets: ContextVar[tuple[str, ...]] = ContextVar("telegram_http_secrets", default=())


def _redact(text: str) -> str:
    for secret in _secrets.get():
        if secret:
            text = text.replace(secret, "***")
    return text


class _SecretFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if _secrets.get():
            message = record.getMessage()
            redacted = _redact(message)
            if redacted != message:
                record.msg, record.args = redacted, ()
        return True


_secret_filter = _SecretFilter()


class TelegramError(UserFacingError):
    def __init__(self, code: int, description: str, retry_after: float | None = None):
        self.code = code
        self.description = description
        self.retry_after = retry_after
        default = f"Telegram 请求失败（错误码 {code}）" if code else description
        super().__init__(_MESSAGES.get(code, default))


def _result(response: httpx.Response, body: bytes | None = None):
    try:
        data = response.json() if body is None else json.loads(body)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        data = {}
    if response.is_success and data.get("ok") is True and "result" in data:
        return data["result"]

    code = data.get("error_code")
    if type(code) is not int or response.status_code in (401, 409, 429) or response.status_code >= 500:
        code = response.status_code
    parameters = data.get("parameters")
    retry_after = None
    if isinstance(parameters, dict):
        try:
            delay = float(parameters.get("retry_after"))
            if math.isfinite(delay) and delay >= 0:
                retry_after = delay
        except (TypeError, ValueError, OverflowError):
            pass
    description = _redact(str(data.get("description") or f"Telegram 返回异常响应（HTTP {code}）"))
    raise TelegramError(code, description, retry_after)


def _text_payload(chat_id, text, html, reply_markup):
    payload = {"chat_id": chat_id, "text": text}
    if html:
        payload["parse_mode"] = "HTML"
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    return payload


class TelegramClient:
    def __init__(self, token: str, *, api_base: str = "https://api.telegram.org", sleep=asyncio.sleep):
        self._base = api_base.rstrip("/")
        self._token = token
        self._token_path = quote(token, safe=":")
        self._sleep = sleep
        self._http = httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=30)
        # HTTPX 记录完整请求 URL，HTTP Core 调试日志也可能包含服务端回显的头。
        # 过滤器只在当前 Telegram 请求的上下文内脱敏，其他并发请求的日志照常输出。
        for name in (
            "httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2",
            "httpcore.proxy", "httpcore.socks",
        ):
            logging.getLogger(name).addFilter(_secret_filter)

    async def _retry(self, operation, *, retries: int = 3, secret: str = ""):
        context = _secrets.set((self._token, self._token_path, quote(self._token, safe=""), secret))
        try:
            for attempt in range(retries + 1):
                try:
                    return await operation()
                except TelegramError as error:
                    if attempt == retries:
                        raise
                    if error.code == 429:
                        delay = error.retry_after if error.retry_after is not None else 1
                    elif 500 <= error.code <= 599:
                        delay = 2 ** attempt
                    else:
                        raise
                except httpx.TransportError:
                    if attempt == retries:
                        break
                    delay = 2 ** attempt
                except (httpx.HTTPError, httpx.InvalidURL):
                    break
                await self._sleep(delay)
            # 离开底层异常的处理块后再抛出，避免异常链保留请求 URL。
            raise TelegramError(0, "无法连接 Telegram，请检查网络与 Bot API 地址")
        finally:
            _secrets.reset(context)

    async def _call(self, method, payload=None, *, timeout=30, retries=3, upload=None):
        async def request():
            url = f"{self._base}/bot{self._token_path}/{method}"
            if upload is None:
                response = await self._http.post(url, json=payload or {}, timeout=timeout)
            else:
                field, path = upload
                # 每次重开文件，重试时仍从头发送整个 multipart 内容。
                with path.open("rb") as handle:
                    response = await self._http.post(
                        url, data=payload, files={field: (path.name, handle)}, timeout=timeout,
                    )
            return _result(response)

        return await self._retry(
            request, retries=retries, secret=(payload or {}).get("secret_token", ""),
        )

    async def get_me(self) -> dict:
        return await self._call("getMe")

    async def get_updates(
        self, offset: int | None, *, timeout: int = 30, allowed_updates=("message", "callback_query"),
    ) -> list[dict]:
        payload = {"timeout": timeout, "allowed_updates": list(allowed_updates)}
        if offset is not None:
            payload["offset"] = offset
        return await self._call("getUpdates", payload, timeout=timeout + 10, retries=0)

    async def send_message(
        self, chat_id: str, text: str, *, html: bool = False, reply_markup: dict | None = None,
    ) -> dict:
        return await self._call("sendMessage", _text_payload(chat_id, text, html, reply_markup))

    async def edit_message_text(
        self, chat_id: str, message_id: str, text: str, *,
        html: bool = False, reply_markup: dict | None = None,
    ) -> None:
        payload = _text_payload(chat_id, text, html, reply_markup)
        payload["message_id"] = int(message_id)
        try:
            await self._call("editMessageText", payload)
        except TelegramError as error:
            if error.code != 400 or "message is not modified" not in error.description.lower():
                raise

    async def send_chat_action(self, chat_id: str, action: str = "typing") -> None:
        await self._call("sendChatAction", {"chat_id": chat_id, "action": action})

    async def set_my_commands(self, commands: Sequence[Command]) -> None:
        await self._call("setMyCommands", {"commands": [
            {"command": command.name, "description": command.description} for command in commands
        ]})

    async def answer_callback_query(self, callback_query_id: str, text: str | None = None) -> None:
        payload = {"callback_query_id": callback_query_id}
        if text is not None:
            payload["text"] = text
        await self._call("answerCallbackQuery", payload)

    async def get_file(self, file_id: str) -> dict:
        return await self._call("getFile", {"file_id": file_id})

    async def download_file(self, file_path: str, dest: Path, *, max_bytes: int) -> None:
        if not file_path or any(part in ("", ".", "..") for part in file_path.split("/")):
            raise UserFacingError("Telegram 返回了无效的文件路径")

        async def download():
            url = f"{self._base}/file/bot{self._token_path}/{quote(file_path, safe='/')}"
            partial = None
            try:
                async with self._http.stream("GET", url, timeout=60) as response:
                    if not response.is_success:
                        # 错误响应也可能来自反向代理，只读有限的内容用于解析错误。
                        body = b""
                        async for chunk in response.aiter_bytes(chunk_size=8192):
                            body += chunk
                            if len(body) >= 8192:
                                break
                        _result(response, body)
                    declared = response.headers.get("Content-Length", "")
                    if declared.isascii() and declared.isdecimal() and int(declared) > max_bytes:
                        raise UserFacingError("Telegram 文件大小超过下载上限")
                    total = 0
                    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as output:
                        partial = Path(output.name)
                        async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                            total += len(chunk)
                            if total > max_bytes:
                                raise UserFacingError("Telegram 文件大小超过下载上限")
                            output.write(chunk)
                partial.replace(dest)
            finally:
                if partial is not None:
                    partial.unlink(missing_ok=True)

        await self._retry(download)

    async def send_photo(self, chat_id: str, path: Path, caption: str | None = None) -> dict:
        return await self._send_upload("sendPhoto", "photo", chat_id, path, caption)

    async def send_document(self, chat_id: str, path: Path, caption: str | None = None) -> dict:
        return await self._send_upload("sendDocument", "document", chat_id, path, caption)

    async def send_voice(self, chat_id: str, path: Path, caption: str | None = None):
        return await self._send_upload("sendVoice", "voice", chat_id, path, caption)

    async def send_audio(self, chat_id: str, path: Path, caption: str | None = None):
        return await self._send_upload("sendAudio", "audio", chat_id, path, caption)

    async def _send_upload(self, method, field, chat_id, path, caption):
        payload = {"chat_id": chat_id}
        if caption is not None:
            payload["caption"] = caption
        return await self._call(method, payload, timeout=60, upload=(field, path))

    async def set_webhook(self, url: str, secret_token: str) -> None:
        await self._call("setWebhook", {"url": url, "secret_token": secret_token})

    async def delete_webhook(self) -> None:
        await self._call("deleteWebhook")

    async def aclose(self) -> None:
        await self._http.aclose()
