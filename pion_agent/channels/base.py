import re
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from pion_agent.errors import UserFacingError
from pion_agent.i18n import Lang, t
from pion_agent.identity import Role


def slash_command_name(text: str) -> str:
    match = re.match(r"/([\w-]+)(?=\s|$)", text)
    return match[1] if match else ""


@dataclass(frozen=True)
class Sender:
    user_id: str
    display_name: str


@dataclass(frozen=True)
class Button:
    label: str
    data: str


@dataclass(frozen=True)
class Attachment:
    kind: Literal["image", "file", "voice"]
    file_id: str
    name: str
    mime: str | None = None
    size: int | None = None


@dataclass(frozen=True)
class Interaction:
    channel: str
    interaction_id: str
    chat_id: str
    message_id: str
    sender: Sender
    data: str


@dataclass(frozen=True)
class InboundMessage:
    channel: str
    event_id: str
    chat_id: str
    chat_kind: Literal["dm", "group"]
    sender: Sender
    text: str
    kind: Literal["text", "image", "file", "voice", "other"] = "text"
    attachments: tuple[Attachment, ...] = ()
    addressed: bool = True
    chat_title: str = ""
    local_cwd: str | None = None


@dataclass(frozen=True)
class Command:
    name: str
    description: str


class StreamHandle(Protocol):
    async def append(self, delta: str) -> None: ...

    async def finish(self, *, note: str | None = None) -> None: ...


class MessageHandler(Protocol):
    async def on_message(self, message: InboundMessage) -> None: ...


    async def on_interaction(self, interaction: Interaction) -> None: ...


class AttachmentTooLarge(UserFacingError):
    pass


class ChannelFatal(UserFacingError):
    """渠道无法继续运行。"""


class Channel(ABC):
    language: Lang = "zh"
    name: str
    supports_buttons: bool = False
    can_prompt: bool = True

    def role_of(self, user_id: str) -> Role | None:
        return None

    def health(self) -> str | None:
        return None

    @abstractmethod
    async def start(self, handler: MessageHandler) -> None: ...

    @abstractmethod
    async def stop(self) -> None: ...

    @abstractmethod
    async def send_text(self, chat_id: str, text: str) -> None: ...

    @abstractmethod
    async def start_stream(self, chat_id: str) -> StreamHandle: ...

    async def send_typing(self, chat_id: str) -> None:
        pass

    async def set_commands(self, commands: Sequence[Command]) -> None:
        pass

    @abstractmethod
    async def check(self) -> str: ...

    async def send_buttons(
        self, chat_id: str, text: str, rows: Sequence[Sequence[Button]],
    ) -> str:
        options = [button for row in rows for button in row]
        lines = [f"{index}. {button.label}" for index, button in enumerate(options, 1)]
        if lines:
            text = "\n".join([text, *lines, "回复编号选择"])
        await self.send_text(chat_id, text)
        return ""

    async def answer_interaction(self, interaction_id: str, text: str | None = None) -> None:
        pass

    async def close_buttons(self, chat_id: str, message_id: str, text: str) -> None:
        pass

    async def download(self, attachment: Attachment, dest: Path, *, max_bytes: int) -> None:
        raise UserFacingError(t(self.language, "channel.receive_unsupported"))

    async def send_image(self, chat_id: str, path: Path, caption: str | None = None) -> None:
        await self.send_text(chat_id, t(self.language, "channel.send_unsupported", caption=caption or "", path=path))

    async def send_file(self, chat_id: str, path: Path, caption: str | None = None) -> None:
        await self.send_text(chat_id, t(self.language, "channel.send_unsupported", caption=caption or "", path=path))

    async def send_voice(self, chat_id: str, path: Path, caption: str | None = None) -> None:
        await self.send_file(chat_id, path, caption)
