import stat
from functools import partial

from pion_agent.gateway import Gateway
from pion_agent.grants import skill_grant
from pion_agent.tools.files import SKILL_PATH_ERROR, resolve_protected_path
from pion_agent.tools.registry import Tool, ToolContext

_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
_MAX_BYTES = 50 * 1024 * 1024


async def _send_message(args: dict, ctx: ToolContext) -> dict:
    text = args.get("text", "")
    files = args.get("files", [])
    if not isinstance(text, str):
        return {"error": "text 必须是字符串。"}
    if not isinstance(files, list) or len(files) > 10 or not all(
        isinstance(path, str) and path for path in files
    ):
        return {"error": "files 必须是最多包含 10 个非空路径的数组。"}
    if not text.strip() and not files:
        return {"error": "请提供文字或文件。"}

    gateway = ctx.services.get("gateway")
    channel = gateway.channel(ctx.turn.channel) if gateway else None
    if channel is None:
        return {"error": "当前对话的渠道不可用。"}
    chat_id = ctx.turn.chat_id
    grant = skill_grant(ctx.turn, ctx.config)
    sent = []
    errors = []
    if not files:
        # 兼容只提供 channel() 的嵌入端，整条文字仍使用同一个发送入口。
        send_text = getattr(gateway, "send_text", None)
        if send_text is None:
            send_text = partial(Gateway.send_text, gateway)
        if not await send_text(ctx.turn.channel, chat_id, text):
            return {"error": "消息已被钩子丢弃。"}
    for index, raw_path in enumerate(files):
        try:
            path, risk = resolve_protected_path(raw_path, ctx, grant)
            if risk == "secret":
                error = "不能发送密钥文件。"
            elif risk == "skill":
                error = SKILL_PATH_ERROR
            elif not stat.S_ISREG((metadata := path.stat()).st_mode):
                error = "只能发送普通文件。"
            elif metadata.st_size > _MAX_BYTES:
                error = "文件太大（上限 50 MB）"
            else:
                method = channel.send_image if path.suffix.lower() in _IMAGE_EXTENSIONS else (
                    channel.send_file
                )
                await method(chat_id, path, (text or None) if index == 0 else None)
                sent.append(raw_path)
                continue
        except FileNotFoundError:
            error = "文件不存在。"
        except Exception:  # noqa: BLE001 — 单项发送失败时继续处理后续文件。
            error = "无法读取或发送文件。"
        errors.append({"path": raw_path, "error": error})
    return {"sent": sent, "errors": errors}


TOOLS: list[Tool] = [
    Tool(
        name="send_message",
        toolset="messaging",
        description="Send text or local files to the current conversation.",
        parameters={
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "files": {"type": "array", "items": {"type": "string"}, "maxItems": 10},
            },
        },
        handler=_send_message,
    ),
]
