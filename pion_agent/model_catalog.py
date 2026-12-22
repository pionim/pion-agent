import asyncio
import logging
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import Literal

import httpx

DEFAULT_WINDOW = 128000
WINDOW_FIELDS = (
    "context_length", "max_model_len", "context_window", "max_input_tokens", "max_context_length", "n_ctx",
)
KNOWN_WINDOWS: dict[str, int] = {
    # https://developers.openai.com/api/docs/models/gpt-4.1
    "gpt-4.1": 1047576,
    # https://developers.openai.com/api/docs/models/gpt-4.1-mini
    "gpt-4.1-mini": 1047576,
    # https://developers.openai.com/api/docs/models/gpt-4.1-nano
    "gpt-4.1-nano": 1047576,
    # https://developers.openai.com/api/docs/models/gpt-4o
    "gpt-4o": 128000,
    # https://developers.openai.com/api/docs/models/gpt-4o-mini
    "gpt-4o-mini": 128000,
    # https://developers.openai.com/api/docs/models/gpt-5
    "gpt-5": 400_000,
    # https://developers.openai.com/api/docs/models/gpt-5-mini
    "gpt-5-mini": 400_000,
    # https://developers.openai.com/api/docs/models/gpt-5.4
    "gpt-5.4": 1_050_000,
    # https://developers.openai.com/api/docs/models/compare?model=gpt-5.4-mini
    "gpt-5.4-mini": 400_000,
    # https://developers.openai.com/api/docs/models/gpt-5.4-nano
    "gpt-5.4-nano": 400_000,
    # https://developers.openai.com/api/docs/models/gpt-5.5
    "gpt-5.5": 1_050_000,
    # https://developers.openai.com/api/docs/models/gpt-6.2-sol
    "gpt-6.2-sol": 1_050_000,
    # https://developers.openai.com/api/docs/models/gpt-6.3-astra
    "gpt-6.3-astra": 1_050_000,
    # https://api-docs.deepseek.com/api/list-models/
    "deepseek-flash": 1_048_576,
    "deepseek-v4-pro": 1_048_576,
    # https://api-docs.deepseek.com/quick_start/pricing/ (alias for deepseek-flash)
    "deepseek-v4-flash": 1_048_576,
    # https://help.aliyun.com/zh/model-studio/qwen-max
    "qwen-max": 32_768,
    # https://help.aliyun.com/zh/model-studio/qwen-plus
    "qwen-plus": 1_000_000,
    # https://help.aliyun.com/zh/model-studio/qwen3-6-plus
    "qwen3.6-plus": 1_000_000,
    # https://help.aliyun.com/zh/model-studio/qwen3-7-plus
    "qwen3.7-plus": 1_000_000,
    # https://help.aliyun.com/zh/model-studio/qwen3-8-max
    "qwen3.8-max": 1_000_000,
    # https://help.aliyun.com/zh/model-studio/text-generation-model
    "qwen3.8-flash": 1_000_000,
    # https://platform.kimi.ai/docs/pricing/chat
    "kimi-k3": 1_048_576,
    "kimi-k3.1-pro": 1_048_576,
    # https://www.kimi.ai/ko/resources/kimi-k2-6-pricing
    "kimi-k2.6": 262_144,
    # https://huggingface.co/moonshotai/Kimi-K2.5/raw/main/config.json
    "kimi-k2.5": 262_144,
    # https://docs.bigmodel.cn/cn/guide/models/text/glm-4.7
    "glm-4.7": 200_000,
    # https://docs.bigmodel.cn/cn/guide/models/text/glm-5
    "glm-5": 200_000,
    # https://docs.z.ai/guides/llm/glm-5.1
    "glm-5.1": 200_000,
    # https://docs.bigmodel.cn/cn/guide/models/text/glm-5.2
    "glm-5.2": 1_000_000,
    # https://platform.claude.com/docs/en/models/overview
    "claude-fable-5-2": 1_000_000,
    "claude-haiku-5-5": 1_000_000,
    "claude-opus-5-6": 1_000_000,
    "claude-sonnet-5-6": 1_000_000,
    # https://platform.claude.com/docs/en/models/haiku-4-5/overview
    "claude-haiku-4-5": 200_000,
    # https://platform.claude.com/docs/en/models/opus-4-6/overview
    "claude-opus-4-6": 1_000_000,
    # https://platform.claude.com/docs/en/models/sonnet-4-6/overview
    "claude-sonnet-4-6": 1_000_000,
    # https://docs.cloud.google.com/gemini/platform/models/gemini/3-1-pro
    "gemini-3.1-pro-preview": 1_048_576,
    # https://docs.cloud.google.com/gemini/platform/models/gemini/4-carbon
    "gemini-4-carbon": 1_048_576,
    # https://docs.cloud.google.com/gemini/platform/models/gemini/4-hydrogen
    "gemini-4-hydrogen": 1_048_576,
    # https://docs.cloud.google.com/gemini/platform/models/gemini/4-neon
    "gemini-4-neon": 1_048_576,
    # https://platform.minimax.io/docs/api-reference/text-openai-api
    "minimax-m3": 1_000_000,
    "minimax-m3.1-flash": 1_000_000,
    "minimax-m4": 1_000_000,
    "minimax-m4-highspeed": 1_000_000,
}


@dataclass(frozen=True)
class ModelEntry:
    id: str
    raw: dict


@dataclass(frozen=True)
class WindowResult:
    value: int
    source: Literal["api", "table", "default"]


def lookup_known_window(model_id: str) -> int | None:
    name = model_id.rsplit("/", 1)[-1].lower()
    if name in KNOWN_WINDOWS:
        return KNOWN_WINDOWS[name]
    # A dot can start a different model version, such as gpt-5.4 vs gpt-5.
    prefix = max(
        (key for key in KNOWN_WINDOWS if name.startswith((f"{key}-", f"{key}:"))),
        key=len,
        default="",
    )
    return KNOWN_WINDOWS.get(prefix)


def resolve_context_window(model_id: str, entry: ModelEntry | None) -> WindowResult:
    if entry is not None:
        values = [entry.raw.get(field) for field in WINDOW_FIELDS]
        top_provider = entry.raw.get("top_provider")
        if isinstance(top_provider, dict):
            values.append(top_provider.get("context_length"))
        for value in values:
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                return WindowResult(value, "api")
    known = lookup_known_window(model_id)
    if known is not None:
        return WindowResult(known, "table")
    return WindowResult(DEFAULT_WINDOW, "default")


@asynccontextmanager
async def _model_client(client: httpx.AsyncClient | None):
    if client is not None:
        yield client
        return
    async with httpx.AsyncClient(
        trust_env=False, follow_redirects=False, timeout=httpx.Timeout(10.0, connect=5.0),
    ) as owned:
        yield owned


@contextmanager
def _protect_http_logs(api_key: str):
    # HTTP transports at DEBUG can include headers echoed by the server.
    loggers = [logging.getLogger(name) for name in (
        "httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2",
        "httpcore.proxy", "httpcore.socks",
    )]

    def keep(record: logging.LogRecord) -> bool:
        return not api_key or api_key not in record.getMessage()

    for logger in loggers:
        logger.addFilter(keep)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeFilter(keep)


def _contains_key(value: object, api_key: str) -> bool:
    if isinstance(value, str):
        return api_key in value
    if isinstance(value, list):
        return any(_contains_key(item, api_key) for item in value)
    if isinstance(value, dict):
        return any(api_key in key or _contains_key(item, api_key) for key, item in value.items())
    return False


async def fetch_models(
    base_url: str, api_key: str, *, client: httpx.AsyncClient | None = None,
) -> list[ModelEntry]:
    if api_key and (not api_key.isascii() or not api_key.isprintable() or " " in api_key):
        return []
    try:
        with _protect_http_logs(api_key):
            async with asyncio.timeout(10.0), _model_client(client) as http:
                request = http.build_request(
                    "GET",
                    f"{base_url.rstrip('/')}/models",
                    headers={"Authorization": f"Bearer {api_key}"} if api_key else None,
                )
                if not api_key:
                    request.headers.pop("Authorization", None)
                response = await http.send(request, auth=None, follow_redirects=False)
        if not response.is_success:
            return []
        body = response.json()
        if not isinstance(body, dict) or not isinstance(body.get("data"), list):
            return []
        entries: dict[str, ModelEntry] = {}
        for item in body["data"]:
            model_id = item.get("id") if isinstance(item, dict) else None
            if not isinstance(model_id, str) or not model_id.strip() or model_id in entries:
                continue
            if api_key and _contains_key(item, api_key):
                continue
            entries[model_id] = ModelEntry(model_id, item)
        return list(entries.values())
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, RuntimeError, TimeoutError):
        return []
