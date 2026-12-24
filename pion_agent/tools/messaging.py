import logging
import stat
from functools import partial

from pion_agent.channels.delivery import DeliveryPart, PluginChannel
from pion_agent.gateway import Gateway
from pion_agent.grants import skill_grant
from pion_agent.i18n import resolve_language, t
from pion_agent.tools.files import SKILL_PATH_ERROR, resolve_protected_path
from pion_agent.tools.registry import Tool, ToolContext

_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
_MAX_BYTES = 50 * 1024 * 1024
_logger = logging.getLogger(__name__)


async def _send_message(args: dict, ctx: ToolContext) -> dict:
    if ctx.cancel.is_set():
        return {"error": "interrupted"}
    lang = resolve_language(ctx.config.language)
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
        options = {"cancel": ctx.cancel} if isinstance(gateway, Gateway) else {}
        if not await send_text(ctx.turn.channel, chat_id, text, **options):
            return {"error": "消息已被钩子丢弃。"}
        ctx.delivery_attempted = True
        if ctx.cancel.is_set():
            return {"text_sent": True, "sent": [], "errors": []}
    pending = []
    for index, raw_path in enumerate(files):
        if ctx.cancel.is_set():
            errors.append((index, t(lang, "channel.delivery_skipped")))
            continue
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
                kind = "image" if path.suffix.lower() in _IMAGE_EXTENSIONS else "file"
                caption = (text or None) if index == 0 else None
                if isinstance(channel, PluginChannel):
                    pending.append((index, DeliveryPart(kind, path=path, caption=caption)))
                    continue
                method = channel.send_image if kind == "image" else channel.send_file
                ctx.delivery_attempted = True
                await method(chat_id, path, caption)
                sent.append(raw_path)
                continue
        except FileNotFoundError:
            error = "文件不存在。"
        except Exception:  # noqa: BLE001 — 单项发送失败时继续处理后续文件。
            error = "无法读取或发送文件。"
        errors.append((index, error))
    if pending and not ctx.cancel.is_set():
        ctx.delivery_attempted = True
        parts = tuple(part for _, part in pending)
        try:
            receipt = await Gateway.deliver(gateway, ctx.turn.channel, chat_id, parts)
            delivered = receipt.delivered
        except Exception as error:  # noqa: BLE001 — 渠道异常可能含敏感信息。
            _logger.warning("插件渠道 %s 批次投递异常（%s），%d 项状态未知。",
                            channel.name, type(error).__name__, len(parts))
            delivered = (False,) * len(parts)
        for (index, _), success in zip(pending, delivered, strict=True):
            if success:
                sent.append(files[index])
            else:
                errors.append((index, t(lang, "channel.delivery_unconfirmed")))
    return {"sent": sent, "errors": [
        {"path": files[index], "error": error} for index, error in sorted(errors)
    ]}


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
