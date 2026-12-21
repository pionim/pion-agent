import asyncio
from dataclasses import replace
from typing import Literal

import httpx

from pion_agent.agent import _until_cancelled
from pion_agent.media_models import (
    MediaError,
    generate_image,
    media_model,
    save_outbox,
)
from pion_agent.tools import web
from pion_agent.tools.registry import Tool, ToolContext

_MAX_IMAGE_BYTES = 20 * 1024 * 1024


async def _fetch_image(url: str, ctx: ToolContext, provider_host: bytes) -> bytes:
    # safe_fetch 会把同一个内网开关应用到所有跳转。服务商例外需逐跳判断。
    target = httpx.URL(url)
    async with asyncio.timeout(20):
        for _ in range(6):
            if target.raw_host != provider_host:
                result = await web.safe_fetch(url=str(target), ctx=ctx, max_bytes=_MAX_IMAGE_BYTES)
                status, body = result.status, result.body
                break
            address = await web.checked_address(target, True, None)
            async with (
                httpx.AsyncClient(trust_env=False, follow_redirects=False) as client,
                client.stream(
                    "GET", target.copy_with(host=str(address)),
                    headers={"Host": target.netloc.decode("ascii"), "Accept-Encoding": "identity"},
                    extensions={"sni_hostname": target.raw_host.decode("ascii")},
                ) as response,
            ):
                status = response.status_code
                location = response.headers.get("location")
                if 300 <= status < 400 and location:
                    target = target.join(location)
                    continue
                response.raise_for_status()
                if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
                    raise ValueError("图像下载返回了不支持的压缩响应")
                content = bytearray()
                async for chunk in response.aiter_raw():
                    if len(content) + len(chunk) > _MAX_IMAGE_BYTES:
                        raise ValueError("图像下载超过 20 MiB")
                    content.extend(chunk)
                body = bytes(content)
                return body
        else:
            raise ValueError("图像网址跳转次数过多")
    if not 200 <= status < 300 or len(body) == _MAX_IMAGE_BYTES:
        raise ValueError("图像下载失败或达到大小上限")
    return body


async def _save_and_send(
    ctx: ToolContext, data: bytes, suffix: str, kind: Literal["image", "voice"],
) -> dict:
    if ctx.cancel.is_set():
        return {"error": "interrupted"}
    path = save_outbox(ctx.home, data, suffix)
    result = {"path": str(path), "sent": False}
    if ctx.turn.mode not in ("chat", "cron"):
        return result
    gateway = ctx.services.get("gateway")
    channel = gateway.channel(ctx.turn.channel) if gateway is not None else None
    if channel is None:
        return result
    try:
        send = channel.send_image if kind == "image" else channel.send_voice
        await send(ctx.turn.chat_id, path, None)
    except Exception:  # noqa: BLE001 - 渠道异常可能包含密钥，文件仍可供调用方使用。
        result["error"] = "媒体已保存，但无法发送到当前对话"
    else:
        result["sent"] = True
    return result


def _available(ctx: ToolContext) -> bool:
    return media_model(ctx.config, ctx.secrets, "image") is not None


async def _generate(args: dict, ctx: ToolContext) -> dict:
    model = media_model(ctx.config, ctx.secrets, "image")
    if model is None:
        return {"error": "图像模型不可用"}
    prompt = args.get("prompt")
    size = args.get("size", ctx.config.image_size)
    if not isinstance(prompt, str) or not prompt.strip():
        return {"error": "prompt 必须是非空字符串"}
    if not isinstance(size, str) or not size.strip():
        return {"error": "size 必须是非空字符串"}

    async def fetch(url: str) -> bytes:
        # 网页工具的全局内网开关不适用于服务商返回的图片网址。
        public_ctx = replace(ctx, config=replace(ctx.config, web_allow_private_hosts=False))
        return await _fetch_image(url, public_ctx, httpx.URL(model.provider.base_url).raw_host)

    async def run() -> dict:
        data, suffix = await generate_image(
            model, prompt, size=size, timeout=ctx.config.image_timeout, fetch=fetch,
        )
        return await _save_and_send(ctx, data, suffix, "image")

    if ctx.cancel.is_set():
        return {"error": "interrupted"}
    try:
        return await _until_cancelled(run(), ctx.cancel) or {"error": "interrupted"}
    except MediaError as error:
        return {"error": str(error)}


TOOLS = [
    Tool(
        name="image_generate",
        toolset="image",
        description="Generate an image, save it locally, and send it to the current conversation.",
        parameters={
            "type": "object",
            "properties": {"prompt": {"type": "string"}, "size": {"type": "string"}},
            "required": ["prompt"],
        },
        handler=_generate,
        available=_available,
    ),
]
