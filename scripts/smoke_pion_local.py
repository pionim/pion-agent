# Pion IM渠道的本地冒烟脚本。尚未在真实的Pion IM Bot API 环境运行过。
# 启动本地Pion IM及 App API 后，用测试 App 的访问令牌设置 PION_SMOKE_APP_TOKEN，
# 执行 .venv/bin/python scripts/smoke_pion_local.py
# --app http://127.0.0.1:28080 --bot http://127.0.0.1:28082（参数与命令写在同一行）。

import argparse
import asyncio
import os
import sys
from uuid import uuid4

import httpx

from pion_agent.channels.pion.client import BotAPIError, BotClient
from pion_agent.channels.pion.pairing import SOURCE, start_pairing, wait_for_token
from pion_agent.errors import UserFacingError


def local_root(value: str) -> str:
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        raise argparse.ArgumentTypeError("需要本机 HTTP 地址") from None
    if (url.scheme not in ("http", "https") or url.host not in ("127.0.0.1", "::1")
            or url.username or url.password or url.query or url.fragment):
        raise argparse.ArgumentTypeError("需要本机 HTTP 地址")
    return value.rstrip("/")


async def request(app: httpx.AsyncClient, method: str, path: str, **kwargs):
    response = await app.request(method, path, **kwargs)
    response.raise_for_status()
    if response.status_code != 204:
        return response.json()
    return None


async def exchange(app: httpx.AsyncClient, bot: BotClient, chat_id: str) -> None:
    message = f"冒烟测试 {uuid4().hex}"
    path = f"/v1/chats/{chat_id}/messages"
    sent = await request(app, "POST", path, json={"client_msg_id": str(uuid4()), "text": message})

    cursor = 0
    while True:
        events = await bot.poll_events(cursor, timeout=5)
        for event in events:
            cursor = max(cursor, event["seq"] + 1)
            if event["event_type"] != "message.created":
                continue
            inbound = event["event"]["message"]
            if inbound["content"].get("text") == message:
                bot_chat_id = inbound["chat"]["id"]
                break
        else:
            continue
        break

    answer = f"收到：{message}"
    await bot.send_text(bot_chat_id, answer, format="plain")
    while True:
        result = await request(app, "GET", path, params={"after_seq": sent["seq"], "limit": 50})
        if any(
            item["sender"] == "bot" and item["status"] == "sent" and item["text"] == answer
            for item in result["messages"]
        ):
            return
        await asyncio.sleep(1)


async def smoke(app_root: str, bot_root: str, app_token: str) -> None:
    name = f"pion-agent 冒烟 {uuid4().hex[:8]}"
    async with httpx.AsyncClient(
        base_url=app_root, headers={"Authorization": f"Bearer {app_token}"}, trust_env=False,
    ) as app:
        start = await start_pairing(bot_root, name=name)
        pairing = f"/v1/me/agents/pairings/{start.user_code}"
        preview = await request(app, "GET", pairing)
        if preview["source"] != SOURCE:
            raise UserFacingError("App 返回了不匹配的配对来源")
        await request(app, "POST", f"{pairing}/confirm", json={"action": "create", "name": name})
        token = await wait_for_token(bot_root, start)
        bot = BotClient(bot_root, token)
        try:
            me = await bot.get_me()
            if me["is_personal"] is not True:
                raise UserFacingError("配对后未得到个人机器人")
            result = await request(app, "GET", "/v1/me/agents")
            agent = next((item for item in result["agents"] if str(item["id"]) == str(me["id"])), None)
            if agent is None:
                raise UserFacingError("App 中找不到新配对的机器人")
            print("✓ App 已确认配对，Bot Key 有效", flush=True)
            async with asyncio.timeout(30):
                await exchange(app, bot, agent["chat_id"])
        finally:
            await bot.aclose()


def main() -> int:
    parser = argparse.ArgumentParser(description="扮演Pion IM App，验证本机的配对和消息往返")
    parser.add_argument("--app", type=local_root, required=True, help="本机 App API 地址")
    parser.add_argument("--bot", type=local_root, required=True, help="本机 Bot API 地址")
    args = parser.parse_args()
    token = os.environ.get("PION_SMOKE_APP_TOKEN")
    if not token:
        print("✗ 请设置 PION_SMOKE_APP_TOKEN", file=sys.stderr)
        return 1
    try:
        asyncio.run(smoke(args.app, args.bot, token))
    except UserFacingError as error:
        print(f"✗ {error}", file=sys.stderr)
        return 1
    except httpx.HTTPStatusError as error:
        print(f"✗ App API 返回 HTTP {error.response.status_code}", file=sys.stderr)
        return 1
    except (BotAPIError, httpx.HTTPError, TimeoutError, KeyError, ValueError, TypeError):
        print("✗ 配对或消息往返失败，请检查本机Pion IM服务和凭据", file=sys.stderr)
        return 1
    print("✓ App 和机器人完成一轮消息往返")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
