import logging
from abc import abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pion_agent.channels.base import Channel
from pion_agent.errors import UserFacingError
from pion_agent.i18n import t

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DeliveryPart:
    kind: Literal["text", "file", "image", "voice"]
    text: str = ""
    path: Path | None = None
    caption: str | None = None

    def __post_init__(self) -> None:
        if self.kind == "text":
            if self.path is not None or self.caption is not None:
                raise ValueError("文字投递项不能带文件或说明")
        elif self.kind not in {"file", "image", "voice"} or self.path is None or self.text:
            raise ValueError("附件投递项需要有效类型和文件路径")


@dataclass(frozen=True)
class DeliveryReceipt:
    """按请求顺序记录每一项的投递结果。"""

    delivered: tuple[bool, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.delivered, tuple) or any(type(item) is not bool for item in self.delivered):
            raise ValueError("投递回执必须是布尔值元组")


class PartialDeliveryError(Exception):
    """投递中断时携带完整的逐项回执，未确认的项填 False。"""

    def __init__(self, receipt: DeliveryReceipt):
        super().__init__("Partial delivery")
        self.receipt = receipt


class InvalidDeliveryReceipt(ValueError):
    pass


class PluginChannel(Channel):
    @abstractmethod
    async def deliver(self, chat_id: str, parts: tuple[DeliveryPart, ...]) -> DeliveryReceipt:
        """逐项报告结果，即使只有部分内容发出。"""

    async def _send_part(self, chat_id: str, part: DeliveryPart) -> None:
        receipt = await deliver_parts(self, chat_id, (part,))
        if not receipt.delivered[0]:
            raise UserFacingError(t(self.language, "channel.delivery_failed"))

    async def send_text(self, chat_id: str, text: str) -> None:
        await self._send_part(chat_id, DeliveryPart("text", text=text))

    async def send_file(self, chat_id: str, path: Path, caption: str | None = None) -> None:
        await self._send_part(chat_id, DeliveryPart("file", path=path, caption=caption))

    async def send_image(self, chat_id: str, path: Path, caption: str | None = None) -> None:
        await self._send_part(chat_id, DeliveryPart("image", path=path, caption=caption))

    async def send_voice(self, chat_id: str, path: Path, caption: str | None = None) -> None:
        await self._send_part(chat_id, DeliveryPart("voice", path=path, caption=caption))


async def deliver_parts(
    channel: PluginChannel, chat_id: str, parts: tuple[DeliveryPart, ...],
) -> DeliveryReceipt:
    if not parts:
        return DeliveryReceipt(())
    try:
        receipt = await channel.deliver(chat_id, parts)
    except PartialDeliveryError as error:
        _logger.warning("插件渠道 %s 批次投递中断，收到部分回执。", channel.name)
        receipt = error.receipt
    if not isinstance(receipt, DeliveryReceipt) or len(receipt.delivered) != len(parts):
        raise InvalidDeliveryReceipt("回执必须与投递项逐项对应")
    return receipt
