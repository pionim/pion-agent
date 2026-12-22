import base64
import mimetypes
from contextlib import aclosing
from urllib.parse import urlsplit

import httpx

from pion_agent.config import ResolvedModel, resolve_model
from pion_agent.errors import UserFacingError
from pion_agent.grants import skill_grant
from pion_agent.llm import ChatModel, Completed, LLMError
from pion_agent.tools.files import SKILL_PATH_ERROR, resolve_protected_path
from pion_agent.tools.registry import Tool, ToolContext
from pion_agent.tools.web import UnsafeURL, safe_fetch

_MAX_BYTES = 10 * 1024 * 1024


def _vision_model(ctx: ToolContext) -> ResolvedModel | None:
    for ref in (ctx.config.auxiliary, ctx.config.chat):
        if ref is None:
            continue
        try:
            model = resolve_model(ctx.config, ctx.secrets, ref)
        except UserFacingError:
            continue
        if model.info.vision:
            return model
    return None


def _available(ctx: ToolContext) -> bool:
    return _vision_model(ctx) is not None


async def _analyze(args: dict, ctx: ToolContext) -> dict:
    source, question = args["image_url"], args["question"]
    if not all(isinstance(value, str) and value.strip() for value in (source, question)):
        return {"error": "image_url 和 question 必须是非空字符串。"}
    selected = _vision_model(ctx)
    if selected is None:
        return {"error": "没有可用的视觉模型。"}

    try:
        if urlsplit(source).scheme in {"http", "https"}:
            result = await safe_fetch(source, ctx, max_bytes=_MAX_BYTES)
            if not 200 <= result.status < 300:
                return {"error": f"图片下载失败（HTTP {result.status}）。"}
            mime = result.content_type.partition(";")[0].strip().lower()
            data = result.body
            # safe_fetch 会在达到上限时截断且不返回截断标记。
            if len(data) == _MAX_BYTES:
                return {"error": "图片达到下载上限（10 MB），可能已被截断。"}
        else:
            path, risk = resolve_protected_path(source, ctx, skill_grant(ctx.turn, ctx.config))
            if risk == "secret":
                return {"error": "不能分析密钥文件。"}
            if risk == "skill":
                return {"error": SKILL_PATH_ERROR}
            if not path.is_file():
                return {"error": "图片文件不存在或不是普通文件。"}
            mime = mimetypes.guess_type(path.name)[0] or ""
            if path.stat().st_size > _MAX_BYTES:
                return {"error": "图片太大（上限 10 MB）"}
            with path.open("rb") as file:
                data = file.read(_MAX_BYTES + 1)
            if len(data) > _MAX_BYTES:
                return {"error": "图片太大（上限 10 MB）"}
    except UnsafeURL:
        return {"error": "图片网址被安全检查拒绝，请使用允许访问的公网地址。"}
    except (TimeoutError, OSError, ValueError, RuntimeError, httpx.HTTPError):
        return {"error": "无法读取或下载图片。"}

    if not mime.startswith("image/") or not data:
        return {"error": "来源没有提供有效的图片内容类型或数据。"}
    data_url = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
    messages = [
        {"role": "system", "content": "Inspect the image and answer the user's question."},
        {"role": "user", "content": [
            {"type": "text", "text": question},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]},
    ]
    model = ChatModel([selected])
    try:
        async with aclosing(model.stream(messages, retry=False)) as stream:
            async for event in stream:
                if isinstance(event, Completed):
                    return {"analysis": event.message.get("content") or ""}
    except LLMError as error:
        return {"error": error.user_message}
    finally:
        await model.aclose()
    return {"error": "视觉模型没有返回分析结果。"}


TOOLS: list[Tool] = [
    Tool(
        name="vision_analyze",
        toolset="vision",
        description="Inspect an image from an HTTP(S) URL or a local path and answer a question.",
        parameters={
            "type": "object",
            "properties": {"image_url": {"type": "string"}, "question": {"type": "string"}},
            "required": ["image_url", "question"],
        },
        handler=_analyze,
        read_only=True,
        available=_available,
    ),
]
