"""Pion IM设备授权配对。"""

import asyncio
import math
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from time import monotonic

import httpx

from pion_agent.errors import UserFacingError

from .client import BotAPIError, _post, _result

SOURCE = "pion-agent"
_TIMEOUT = "配对超时，请重新运行 pion-agent setup"


@dataclass
class PairStart:
    confirm_url: str
    user_code: str
    device_code: str = field(repr=False)
    interval: float
    expires_in: float


@asynccontextmanager
async def _pair_http(http):
    if http is not None:
        yield http
    else:
        async with httpx.AsyncClient(trust_env=False) as client:
            yield client


async def start_pairing(api_root: str, *, name: str, http=None) -> PairStart:
    url = f"{api_root.rstrip('/')}/bot/v1/pair"
    async with _pair_http(http) as client:
        response = await _post(client, url, json={"source": SOURCE, "name": name})
        result = _result(response)
    try:
        confirm_url = result["verification_url"]
        user_code = result["user_code"]
        device_code = result["device_code"]
        interval = float(result["interval"])
        expires_in = float(result["expires_in"])
        if (all(isinstance(value, str) and value for value in (confirm_url, user_code, device_code))
                and all(math.isfinite(value) and value > 0 for value in (interval, expires_in))):
            return PairStart(confirm_url, user_code, device_code, interval, expires_in)
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    raise UserFacingError("Pion IM返回了无效的配对信息")


async def wait_for_token(api_root: str, start: PairStart, *, sleep=asyncio.sleep, http=None) -> str:
    url = f"{api_root.rstrip('/')}/bot/v1/pair/token"
    deadline = monotonic() + start.expires_in
    delay = start.interval
    async with _pair_http(http) as client:
        while (remaining := deadline - monotonic()) > 0:
            await sleep(min(remaining, delay))
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            try:
                async with asyncio.timeout(remaining):
                    response = await _post(
                        client, url, secret=start.device_code,
                        json={"device_code": start.device_code}, timeout=30,
                    )
            except TimeoutError:
                break
            if monotonic() >= deadline:
                break
            try:
                result = _result(response, start.device_code)
            except BotAPIError as error:
                if error.code == "PAIRING_PENDING":
                    delay = start.interval
                    continue
                if error.code == "PAIRING_EXPIRED":
                    break
                if error.code == "PAIRING_DENIED":
                    raise UserFacingError("配对被拒绝") from None
                if response.status_code != 429:
                    raise
                delay = max(start.interval, error.retry_after or 0)
                continue
            token = result.get("token") if isinstance(result, dict) else None
            if isinstance(token, str) and token.startswith("bcn_bot_"):
                return token
            raise UserFacingError("Pion IM返回了无效的 Bot Key")
    raise UserFacingError(_TIMEOUT)
