import asyncio
import base64
import hashlib
import json
import re
import time
from typing import TYPE_CHECKING
from uuid import uuid4

from aiohttp import web

from pion_agent.apikeys import ApiKey, ApiKeyStore
from pion_agent.config import ApiChannelConfig
from pion_agent.i18n import localize_error

if TYPE_CHECKING:
    from pion_agent.channels.api.channel import ApiChannel, _Turn

_SESSION_HEADER = "X-Pion-Session"
_SESSION = re.compile(r"[A-Za-z0-9._-]{1,64}")
_DATA_IMAGE = re.compile(r"data:(image/[a-zA-Z0-9][a-zA-Z0-9.+-]*);base64,")
_KEEPALIVE_SECONDS = 15


class _BadRequest(ValueError):
    pass


def _error(status: int, message: str, code: str, *, headers=None) -> web.Response:
    error_type = {429: "rate_limit_error", 502: "server_error"}.get(status, "invalid_request_error")
    return web.json_response(
        {"error": {"message": message, "type": error_type, "code": code}},
        status=status, headers=headers,
    )


def _historical_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part["text"] for part in content
            if isinstance(part, dict) and part.get("type") == "text"
            and isinstance(part.get("text"), str)
        )
    return ""


def _session_id(messages: list[dict], header: str | None) -> str:
    if header is not None:
        if not _SESSION.fullmatch(header):
            raise _BadRequest("X-Pion-Session 必须是 1 至 64 个字母、数字、点、下划线或连字符。")
        return header
    system = "\n".join(
        _historical_text(message.get("content")) for message in messages if message.get("role") == "system"
    )
    first_user = next(message for message in messages if message.get("role") == "user")
    first_text = _historical_text(first_user.get("content"))
    return hashlib.sha256(f"{system}\n{first_text}".encode()).hexdigest()[:16]


def _inline_image(part: dict, max_image_bytes: int) -> tuple[str, bytes]:
    image = part.get("image_url")
    url = image.get("url") if isinstance(image, dict) else None
    match = _DATA_IMAGE.match(url) if isinstance(url, str) else None
    if match is None:
        raise _BadRequest("image_url 必须是 data:image/...;base64, 形式的内联图片。")
    try:
        data = base64.b64decode(url[match.end():], validate=True)
    except ValueError:
        raise _BadRequest("image_url 的 Base64 数据无效。") from None
    if not data:
        raise _BadRequest("image_url 的图片不能为空。")
    if len(data) > max_image_bytes:
        raise _BadRequest("image_url 的图片超过大小上限。")
    return match[1], data


def _input(content: object, max_image_bytes: int) -> tuple[str, list[tuple[str, bytes]]]:
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        raise _BadRequest("messages 最后一条的 content 必须是文字或内容块数组。")
    texts = []
    images = []
    for part in content:
        if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
            texts.append(part["text"])
        elif isinstance(part, dict) and part.get("type") == "image_url":
            images.append(_inline_image(part, max_image_bytes))
        else:
            raise _BadRequest("messages 的 content 块必须是有效的 text 或 image_url。")
    return "".join(texts), images


def _declares_tool(tool: object) -> bool:
    if not isinstance(tool, dict) or tool.get("type") not in ("function", "custom"):
        return False
    return _named(tool.get(tool["type"]))


def _named(spec: object) -> bool:
    return isinstance(spec, dict) and isinstance(spec.get("name"), str) and bool(spec["name"])


def _check_client_tools(body: dict) -> None:
    """接受调用方的工具声明但不使用：工具只在服务端执行，响应里不会有 tool_calls。"""
    for field, valid in (("tools", _declares_tool), ("functions", _named)):
        declared = body.get(field)
        if declared is not None and not (isinstance(declared, list) and all(map(valid, declared))):
            raise _BadRequest(f"{field} 必须是有效的工具声明数组。")
    for field in ("tool_choice", "function_call"):
        # 其余取值要求模型必须调用调用方的工具，入口做不到。
        if body.get(field) not in (None, "auto", "none"):
            raise _BadRequest(f"{field} 只能是 auto 或 none。")


def _parse(body: object, header: str | None, max_image_bytes: int):
    if not isinstance(body, dict):
        raise _BadRequest("JSON 请求体必须是对象。")
    _check_client_tools(body)
    if type(body.get("n", 1)) is not int or body.get("n", 1) != 1:
        raise _BadRequest("n 必须为 1。")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages or not all(isinstance(m, dict) for m in messages):
        raise _BadRequest("messages 必须是非空的消息对象数组。")
    if messages[-1].get("role") != "user":
        raise _BadRequest("messages 的最后一条消息必须是 user。")
    session = _session_id(messages, header)
    text, pictures = _input(messages[-1].get("content"), max_image_bytes)
    text.encode()  # 尽早拒绝 JSON 转义中的孤立代理码位。
    streaming = body.get("stream", False)
    if type(streaming) is not bool:
        raise _BadRequest("stream 必须是布尔值。")
    options = body.get("stream_options")
    include_usage = isinstance(options, dict) and options.get("include_usage") is True
    return session, text, pictures, streaming, include_usage


def _chunk(metadata: dict, choices: list[dict], **fields) -> bytes:
    body = {**metadata, "object": "chat.completion.chunk", "choices": choices, **fields}
    return f"data: {json.dumps(body, ensure_ascii=False)}\n\n".encode()


async def _stream(
    request: web.Request, turn: "_Turn", metadata: dict, headers: dict, *, include_usage: bool,
):
    fields = {"usage": None} if include_usage else {}

    def chunk(delta: dict, finish_reason: str | None = None) -> bytes:
        choices = [{"index": 0, "delta": delta, "finish_reason": finish_reason}]
        return _chunk(metadata, choices, **fields)

    response = web.StreamResponse(headers={
        **headers, "Content-Type": "text/event-stream", "Cache-Control": "no-cache",
    })
    await response.prepare(request)
    await response.write(chunk({"role": "assistant"}))
    while True:
        try:
            async with asyncio.timeout(_KEEPALIVE_SECONDS):
                delta = await turn.deltas.get()
        except TimeoutError:
            await response.write(b": keepalive\n\n")
            continue
        if delta is None:
            break
        await response.write(chunk({"content": delta}))
    await response.write(chunk({}, "stop"))
    if include_usage:
        await response.write(_chunk(metadata, [], usage=turn.usage))
    await response.write(b"data: [DONE]\n\n")
    return response


async def _completion(turn: "_Turn", metadata: dict, headers: dict) -> web.Response:
    await turn.done.wait()
    if turn.note and not turn.text:
        return _error(502, turn.note, "turn_failed", headers=headers)
    text = "".join(turn.text)
    if turn.note:
        text += "\n\n" + turn.note
    return web.json_response({
        **metadata, "object": "chat.completion",
        "choices": [{
            "index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop",
        }],
        "usage": turn.usage,
    }, headers=headers)


def create_app(
    channel: "ApiChannel", config: ApiChannelConfig, keys: ApiKeyStore, max_image_bytes: int,
) -> web.Application:
    body_limit = max_image_bytes * 3 // 2

    def authenticate(request: web.Request) -> ApiKey | None:
        scheme, _, secret = request.headers.get("Authorization", "").partition(" ")
        return keys.verify(secret.strip()) if scheme.lower() == "bearer" else None

    def client_error(status: int, message: str | BaseException, code: str) -> web.Response:
        return _error(status, localize_error(channel.language, message), code)

    def unauthorized():
        return client_error(401, "需要有效的访问密钥。", "invalid_api_key")

    def overloaded():
        return client_error(429, "排队请求已达上限，请稍后再试。", "rate_limit_exceeded")

    async def models(request: web.Request) -> web.Response:
        if authenticate(request) is None:
            return unauthorized()
        return web.json_response({
            "object": "list", "data": [{
                "id": config.model_name, "object": "model", "created": 0, "owned_by": "pion-agent",
            }],
        })

    async def respond(request: web.Request, key: ApiKey) -> web.StreamResponse:
        try:
            raw = await request.read()
            if len(raw) > body_limit:
                raise _BadRequest("请求体超过大小上限。")
            session, text, pictures, streaming, include_usage = _parse(
                json.loads(raw), request.headers.get(_SESSION_HEADER), max_image_bytes,
            )
        except web.HTTPRequestEntityTooLarge:
            return client_error(400, "请求体超过大小上限。", "invalid_request")
        except _BadRequest as error:
            return client_error(400, error, "invalid_request")
        except UnicodeEncodeError:
            return client_error(400, "messages 包含无效的 Unicode 文字。", "invalid_request")
        except (ValueError, RecursionError):
            return client_error(400, "请求体必须是有效的 JSON。", "invalid_request")
        turn = channel.submit(key, session, text, pictures, streaming=streaming)
        if turn is None:
            return overloaded()
        headers = {_SESSION_HEADER: session}
        metadata = {"id": f"chatcmpl-{uuid4().hex}", "created": int(time.time()), "model": config.model_name}
        try:
            if streaming:
                return await _stream(request, turn, metadata, headers, include_usage=include_usage)
            return await _completion(turn, metadata, headers)
        finally:
            channel.disconnect(turn)

    active = 0

    async def completions(request: web.Request):
        nonlocal active
        key = authenticate(request)
        if key is None:
            return unauthorized()
        if active >= 64:
            return overloaded()
        active += 1
        try:
            return await respond(request, key)
        finally:
            active -= 1

    # 兼容在达到 client_max_size 时就拒绝正文的 aiohttp 版本。
    app = web.Application(client_max_size=body_limit + 1)
    app.router.add_get("/v1/models", models)
    app.router.add_post("/v1/chat/completions", completions)
    return app
