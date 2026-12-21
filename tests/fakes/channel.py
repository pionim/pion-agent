import asyncio
from uuid import uuid4

from pion_agent.channels.base import Channel, InboundMessage, Interaction, Sender
from pion_agent.errors import UserFacingError


class FakeStream:
    def __init__(self):
        self.text = ""
        self.finished = False
        self.note = None
        self.done = asyncio.Event()
        self.deltas = []

    async def append(self, delta):
        self.text += delta
        self.deltas.append(delta)

    async def finish(self, *, note=None):
        if not self.finished:
            self.note = note
            self.finished = True
            self.done.set()


class FakeChannel(Channel):
    supports_buttons = True

    def __init__(self, name="fake"):
        self.name = name
        self.sent = []
        self.buttons = []
        self.closed = []
        self.answers = []
        self.files: dict[str, bytes] = {}
        self.sent_files = []
        self.sent_voice = []
        self.streams = []
        self.commands = []
        self.typing = []
        self.handler = None

    async def start(self, handler):
        self.handler = handler

    async def stop(self):
        self.handler = None

    async def send_text(self, chat_id, text):
        self.sent.append((chat_id, text))

    async def start_stream(self, chat_id):
        stream = FakeStream()
        self.streams.append(stream)
        return stream

    async def send_typing(self, chat_id):
        self.typing.append(chat_id)

    async def set_commands(self, commands):
        self.commands = list(commands)

    async def check(self):
        return "内存渠道正常"

    async def inject(
        self, text, *, user_id="u1", chat_id="c1", chat_kind="dm", kind="text", event_id=None,
        attachments=(), addressed=None, chat_title="", display_name=None,
    ):
        # 群测试显式标记是否提及机器人，省略时模拟普通群聊。
        if addressed is None:
            addressed = chat_kind == "dm"
        await self.handler.on_message(InboundMessage(
            self.name, str(uuid4()) if event_id is None else event_id,
            chat_id, chat_kind, Sender(user_id, user_id if display_name is None else display_name),
            text, kind, attachments, addressed=addressed, chat_title=chat_title,
        ))

    async def send_buttons(self, chat_id, text, rows):
        if not self.supports_buttons:
            return await super().send_buttons(chat_id, text, rows)
        message_id = uuid4().hex
        self.buttons.append((chat_id, text, rows, message_id))
        return message_id

    async def close_buttons(self, chat_id, message_id, text):
        self.closed.append((message_id, text))

    async def answer_interaction(self, interaction_id, text=None):
        self.answers.append((interaction_id, text))

    async def click(self, message_id, data, *, user_id="u1"):
        chat_id = next(chat for chat, _, _, mid in self.buttons if mid == message_id)
        await self.handler.on_interaction(Interaction(
            self.name, uuid4().hex, chat_id, message_id, Sender(user_id, user_id), data,
        ))

    async def download(self, attachment, dest, *, max_bytes):
        if attachment.file_id not in self.files:
            raise UserFacingError("文件不存在")
        content = self.files[attachment.file_id]
        if len(content) > max_bytes:
            raise UserFacingError("文件太大")
        dest.write_bytes(content)

    async def send_image(self, chat_id, path, caption=None):
        self.sent_files.append((chat_id, "image", path, caption))

    async def send_file(self, chat_id, path, caption=None):
        self.sent_files.append((chat_id, "file", path, caption))

    async def send_voice(self, chat_id, path, caption=None):
        self.sent_voice.append((chat_id, path, caption))
        await super().send_voice(chat_id, path, caption)
