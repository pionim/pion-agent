from pion_agent.agent import _until_cancelled
from pion_agent.media_models import MediaError, media_model, synthesize
from pion_agent.tools.image import _save_and_send
from pion_agent.tools.registry import Tool, ToolContext


def _available(ctx: ToolContext) -> bool:
    return media_model(ctx.config, ctx.secrets, "speech") is not None


async def _speak(args: dict, ctx: ToolContext) -> dict:
    model = media_model(ctx.config, ctx.secrets, "speech")
    if model is None:
        return {"error": "语音合成模型不可用"}
    text = args.get("text")
    if not isinstance(text, str) or not (text := text.strip()):
        return {"error": "text 必须是字符串且不能为空"}
    if len(text) > ctx.config.voice_max_chars:
        return {"error": f"text 不能超过 {ctx.config.voice_max_chars} 个字符"}
    voice = args.get("voice", ctx.config.voice_name)
    if not isinstance(voice, str) or not voice.strip():
        return {"error": "voice 必须是非空字符串"}

    async def run() -> dict:
        fmt = ctx.config.voice_format
        data = await synthesize(model, text, voice=voice, fmt=fmt, timeout=ctx.config.voice_timeout)
        suffix = ".ogg" if fmt == "opus" else f".{fmt}"
        return await _save_and_send(ctx, data, suffix, "voice")

    if ctx.cancel.is_set():
        return {"error": "interrupted"}
    try:
        return await _until_cancelled(run(), ctx.cancel) or {"error": "interrupted"}
    except MediaError as error:
        return {"error": str(error)}


TOOLS = [
    Tool(
        name="text_to_speech",
        toolset="tts",
        description="Synthesize speech, save it locally, and send it to the current conversation.",
        parameters={
            "type": "object",
            "properties": {"text": {"type": "string"}, "voice": {"type": "string"}},
            "required": ["text"],
        },
        handler=_speak,
        available=_available,
    ),
]
