"""飞书/Lark REST 客户端。"""

import asyncio
import json
import math
import tempfile
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Literal
from urllib.parse import quote

import httpx

from pion_agent.errors import UserFacingError

_TOKEN_PATH = "/auth/v3/tenant_access_token/internal"
_MESSAGES_PATH = "/im/v1/messages"
_INVALID_TOKEN_CODES = frozenset({20013, 99991663, 99991665})
_BAD_CREDENTIAL_CODES = frozenset({10003, 10005, 10014, 10015})
_RATE_LIMIT_CODES = frozenset({99991400, 230020})
_RETRY_DELAYS = (1, 2, 4)


class FeishuError(UserFacingError):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code = code
        self.msg = msg


@dataclass(frozen=True)
class _TenantToken:
    value: str = field(repr=False)
    expires_at: float


def _read_json(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except (ValueError, RecursionError):
        return {}
    return body if isinstance(body, dict) else {}


def _object_field(body: dict, key: str) -> dict:
    value = body.get(key)
    if not isinstance(value, dict):
        raise FeishuError(-1, "飞书返回了无效的响应")
    return value


def _string_field(body: dict, key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value:
        raise FeishuError(-1, "飞书返回了无效的响应")
    return value


def _path_segment(value: str) -> str:
    if value in ("", ".", ".."):
        raise UserFacingError("飞书消息或资源标识无效")
    return quote(value, safe="")


def _retry_delay(headers: httpx.Headers, now: float, fallback: float) -> float:
    for name in ("x-ogw-ratelimit-reset", "retry-after"):
        value = headers.get(name)
        if value is None:
            continue
        try:
            delay = float(value)
        except ValueError:
            if name != "retry-after":
                continue
            try:
                delay = max(0.0, parsedate_to_datetime(value).timestamp() - now)
            except (ValueError, TypeError, OverflowError, OSError):
                continue
        if math.isfinite(delay) and delay >= 0:
            return delay
    return fallback


class FeishuClient:
    def __init__(
        self, app_id: str, app_secret: str, *, base_url: str, sleep=asyncio.sleep, clock=time.time,
    ):
        self._app_id = app_id
        self._app_secret = app_secret
        self._root = f"{base_url.rstrip('/')}/open-apis"
        self._sleep = sleep
        self._clock = clock
        self._http = httpx.AsyncClient(trust_env=False, timeout=30)
        self._token_lock = asyncio.Lock()
        self._token: _TenantToken | None = None

    async def _get_token(self, rejected: _TenantToken | None = None) -> _TenantToken:
        observed = self._token
        async with self._token_lock:
            cached = self._token
            if cached is not None and cached is not rejected:
                remaining = cached.expires_at - self._clock()
                # 即使平台返回短有效期，排队的请求也共用刚取得的令牌。
                already_refreshed = cached is not observed or rejected is not None
                if remaining >= 300 or (remaining > 0 and already_refreshed):
                    return cached
            self._token = None
            body = await self._request(
                "POST", _TOKEN_PATH, authenticated=False,
                json={"app_id": self._app_id, "app_secret": self._app_secret},
            )
            value = _string_field(body, "tenant_access_token")
            lifetime = body.get("expire")
            # 令牌会被用于 HTTP 请求头，仅允许可见的 ASCII 字符。
            if type(lifetime) is not int or lifetime <= 0 or not all("!" <= c <= "~" for c in value):
                raise FeishuError(-1, "飞书返回了无效的访问令牌")
            self._token = _TenantToken(value, self._clock() + lifetime)
            return self._token

    @asynccontextmanager
    async def _response(
        self, method: str, path: str, *, authenticated: bool = True, binary: bool = False, **kwargs,
    ):
        token = await self._get_token() if authenticated else None
        refreshed = False
        retries = 0
        try:
            while True:
                headers = {"Authorization": f"Bearer {token.value}"} if token is not None else {}
                async with self._http.stream(
                    method, self._root + path, headers=headers, **kwargs,
                ) as response:
                    status = response.status_code
                    if binary and response.is_success:
                        yield response, {}
                        return
                    await response.aread()
                    body = _read_json(response)
                    code = body.get("code")
                    if response.is_success and type(code) is int and code == 0:
                        yield response, body
                        return
                    if type(code) is not int or code == 0:
                        code = status if status >= 300 else -1
                    limited = status == 429 or code in _RATE_LIMIT_CODES
                    retry_headers = response.headers

                if limited and retries < len(_RETRY_DELAYS):
                    delay = _retry_delay(retry_headers, self._clock(), _RETRY_DELAYS[retries])
                    retries += 1
                    await self._sleep(delay)
                elif token is not None and (code in _INVALID_TOKEN_CODES or status == 401):
                    if refreshed:
                        if self._token is token:
                            self._token = None
                        raise FeishuError(code, f"飞书访问令牌无效（错误码 {code}）")
                    token = await self._get_token(rejected=token)
                    refreshed = True
                elif not authenticated and (code in _BAD_CREDENTIAL_CODES or status == 401):
                    raise FeishuError(
                        code, "飞书应用的 App ID 或 App Secret 无效，请重新运行 pion-agent setup",
                    )
                elif limited:
                    raise FeishuError(code, f"飞书接口请求过于频繁（错误码 {code}）")
                else:
                    # 平台错误正文可能回显凭据，异常只携带本地文案和数字错误码。
                    raise FeishuError(code, f"飞书接口请求失败（错误码 {code}）")
        except (httpx.HTTPError, httpx.InvalidURL):
            raise FeishuError(-1, "飞书网络请求失败") from None

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        async with self._response(method, path, **kwargs) as (_, body):
            return body

    async def bot_info(self) -> dict:
        bot = _object_field(await self._request("GET", "/bot/v3/info"), "bot")
        _string_field(bot, "open_id")
        _string_field(bot, "app_name")
        return bot

    async def send_message(self, chat_id: str, msg_type: str, content: dict) -> str:
        body = await self._request(
            "POST", _MESSAGES_PATH, params={"receive_id_type": "chat_id"},
            json={
                "receive_id": chat_id,
                "msg_type": msg_type,
                "content": json.dumps(content, ensure_ascii=False),
            },
        )
        return _string_field(_object_field(body, "data"), "message_id")

    async def update_card(self, message_id: str, card: dict) -> None:
        await self._request(
            "PATCH", f"{_MESSAGES_PATH}/{_path_segment(message_id)}",
            json={"content": json.dumps(card, ensure_ascii=False)},
        )

    async def upload_image(self, path: Path) -> str:
        return await self._upload(path, "image", {"image_type": "message"})

    async def upload_file(self, path: Path) -> str:
        return await self._upload(path, "file", {"file_type": "stream", "file_name": path.name})

    async def upload_voice(self, path: Path) -> str:
        return await self._upload(path, "file", {"file_type": "opus", "file_name": path.name})

    async def _upload(self, path: Path, kind: Literal["image", "file"], fields: dict) -> str:
        try:
            with path.open("rb") as source:
                body = await self._request(
                    "POST", f"/im/v1/{kind}s", data=fields,
                    files={kind: (path.name, source)}, timeout=60,
                )
        except OSError:
            raise UserFacingError("无法读取要上传到飞书的文件") from None
        return _string_field(_object_field(body, "data"), f"{kind}_key")

    async def download_resource(
        self, message_id: str, file_key: str, kind: Literal["image", "file"],
        dest: Path, *, max_bytes: int,
    ) -> None:
        path = f"{_MESSAGES_PATH}/{_path_segment(message_id)}/resources/{_path_segment(file_key)}"
        partial = None
        try:
            async with self._response(
                "GET", path, binary=True, params={"type": kind}, timeout=60,
            ) as (response, _):
                declared = response.headers.get("Content-Length", "")
                if declared.isascii() and declared.isdecimal() and int(declared) > max_bytes:
                    raise UserFacingError("飞书文件大小超过下载上限")
                total = 0
                with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as output:
                    partial = Path(output.name)
                    async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                        total += len(chunk)
                        if total > max_bytes:
                            raise UserFacingError("飞书文件大小超过下载上限")
                        output.write(chunk)
            partial.replace(dest)
        except OSError:
            raise UserFacingError("无法保存飞书下载的文件") from None
        finally:
            if partial is not None:
                partial.unlink(missing_ok=True)

    async def aclose(self) -> None:
        await self._http.aclose()
