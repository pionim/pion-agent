"""手动检查 Telegram 测试机器人的发件与回调。"""

import argparse
import asyncio
from base64 import b64decode
from collections.abc import Awaitable, Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from pion_agent.channels import feishu, telegram
from pion_agent.channels.base import Button, Channel, InboundMessage, Interaction
from pion_agent.channels.feishu.cards import text_card
from pion_agent.channels.feishu.client import FeishuClient
from pion_agent.channels.telegram.client import TelegramClient
from pion_agent.config import Config, load_config, load_secrets
from pion_agent.errors import UserFacingError
from pion_agent.lock import GatewayLock
from pion_agent.paths import resolve_home

_PNG = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAIAAAD8GO2jAAAAKklEQVR4nGOQi1pAU8Qw"
    "asGoBaMWjFowasGoBaMWjFowasGoBaMWDBULAJHrYD2B/r5iAAAAAElFTkSuQmCC"
)


class _Click:
    def __init__(self, channel: Channel, chat: str):
        self.channel = channel
        self.chat = chat
        self.data = {f"smoke:{uuid4().hex}" for _ in range(2)}
        self.clicked = asyncio.Event()

    async def on_message(self, message: InboundMessage) -> None:
        # 冒烟只处理自己发出的按钮，不启动模型或网关。
        pass

    async def on_interaction(self, interaction: Interaction) -> None:
        if interaction.chat_id == self.chat and interaction.data in self.data:
            await self.channel.answer_interaction(interaction.interaction_id, "已收到冒烟点击")
            self.clicked.set()

    async def run(self) -> None:
        rows = [[Button(label, data) for label, data in zip(("甲", "乙"), sorted(self.data))]]
        print("请在目标聊天中点击刚发送的任意一个按钮（60 秒）。", flush=True)
        message_id = await self.channel.send_buttons(self.chat, "冒烟测试：请选择一个按钮", rows)
        try:
            async with asyncio.timeout(60):
                await self.clicked.wait()
        finally:
            await self.channel.close_buttons(self.chat, message_id, "按钮测试结束")


async def _step(label: str, action: Callable[[], Awaitable]) -> bool:
    try:
        detail = await action()
    except TimeoutError:
        print(f"✗ {label}：等待超时", flush=True)
    except UserFacingError as error:
        print(f"✗ {label}：{error}", flush=True)
    except OSError:
        print(f"✗ {label}：无法访问文件或监听地址", flush=True)
    else:
        suffix = f"：{detail}" if isinstance(detail, str) else ""
        print(f"✓ {label}{suffix}", flush=True)
        return True
    return False


async def _stream_edits(channel: str, chat: str, config: Config, secrets: dict[str, str]) -> None:
    text = "冒烟流式测试"
    if channel == "telegram":
        client = TelegramClient(secrets["TELEGRAM_BOT_TOKEN"], api_base=config.telegram.api_base)
        try:
            message = await client.send_message(chat, text)
            for part in ("\n第一段", "\n第二段", "\n第三段"):
                await asyncio.sleep(3.1 if chat.startswith("-") else 1.1)
                text += part
                await client.edit_message_text(chat, str(message["message_id"]), text)
        finally:
            await client.aclose()
    else:
        client = FeishuClient(
            secrets["FEISHU_APP_ID"], secrets["FEISHU_APP_SECRET"], base_url=config.feishu.base_url,
        )
        try:
            message_id = await client.send_message(chat, "interactive", text_card(text))
            for part in ("\n第一段", "\n第二段", "\n第三段"):
                await asyncio.sleep(1)
                text += part
                await client.update_card(message_id, text_card(text))
        finally:
            await client.aclose()


async def _smoke(name: str, args: argparse.Namespace) -> int:
    home = resolve_home(profile=args.profile)
    config, secrets = load_config(home), load_secrets(home)
    lock = GatewayLock(home.lock_file)
    lock.acquire()
    try:
        factory = telegram.factory if name == "telegram" else feishu.factory
        channel = factory(home, config, secrets)
        if channel is None:
            raise UserFacingError(f"{name} 尚未启用，请运行 pion-agent setup")
        try:
            if not await _step("验证机器人身份", channel.check):
                return 1
            sent = await _step("发送文字", lambda: channel.send_text(args.chat, "pion-agent 冒烟测试"))
            edited = await _step("编辑流式消息三次",
                                 lambda: _stream_edits(name, args.chat, config, secrets))
            click = _Click(channel, args.chat)

            async def check_click():
                await channel.start(click)
                await click.run()

            clicked = await _step("发送两个按钮并收到一次点击", check_click)

            async def send_image():
                with TemporaryDirectory(dir=home.root) as directory:
                    image = Path(directory) / "smoke.png"
                    image.write_bytes(_PNG)
                    await channel.send_image(args.chat, image)

            pictured = await _step("发送小图片", send_image)
            return int(not all((sent, edited, clicked, pictured)))
        finally:
            await channel.stop()
    finally:
        lock.release()


def main(name: str = "telegram") -> int:
    parser = argparse.ArgumentParser(description=f"手动运行 {name} 渠道冒烟测试")
    parser.add_argument("--chat", required=True, help="目标聊天的 chat_id")
    parser.add_argument("--profile", help="选择已配置测试机器人的 profile")
    args = parser.parse_args()
    try:
        return asyncio.run(_smoke(name, args))
    except (UserFacingError, OSError) as error:
        message = str(error) if isinstance(error, UserFacingError) else "无法访问主目录"
        print(f"✗ {message}", flush=True)
        return 1
    except KeyboardInterrupt:
        print("✗ 冒烟测试已中断", flush=True)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
