"""飞书卡片构造与入站消息内容解析。"""

import json
import re
from collections.abc import Sequence

from pion_agent.channels.base import Attachment, Button

# 卡片被包在字符串形式的 content 中。即使每个字符经两层 JSON
# 转义占 7 字节，也为 30 KB 请求体的其他字段留有余量。
MAX_CARD_CHARS: int = 4000

_MENTION = re.compile(r"@_user_[0-9]+")


def text_card(markdown: str) -> dict:
    return {
        "config": {"update_multi": True},
        "elements": [{"tag": "markdown", "content": markdown}],
    }


def buttons_card(text: str, rows: Sequence[Sequence[Button]]) -> dict:
    card = text_card(text)
    for row in rows:
        if row:
            card["elements"].append({
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": button.label},
                        "type": "default",
                        "value": {"data": button.data},
                    }
                    for button in row
                ],
            })
    return card


def closed_card(text: str) -> dict:
    return text_card(text)


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""


def _parse_post(body: dict) -> tuple[str, list[Attachment]]:
    # 入站正文通常直接含 title 和 content，也兼容带语言键的正文。
    if "content" not in body:
        body = next(
            (value for value in body.values()
             if isinstance(value, dict) and isinstance(value.get("content"), list)),
            {},
        )
    title = _string(body.get("title"))
    lines = [title] if title else []
    attachments = []
    paragraphs = body.get("content")
    if isinstance(paragraphs, list):
        for paragraph in paragraphs:
            if not isinstance(paragraph, list):
                continue
            parts = []
            for node in paragraph:
                if not isinstance(node, dict):
                    continue
                tag = node.get("tag")
                if tag in ("text", "a", "code_block", "md"):
                    parts.append(_string(node.get("text")))
                elif tag == "at":
                    parts.append(_string(node.get("user_id")))
                elif tag == "img":
                    key = _string(node.get("image_key"))
                    if key:
                        attachments.append(Attachment("image", key, key))
            if parts or not paragraph:
                lines.append("".join(parts))
    return "\n".join(lines), attachments


def parse_message_content(msg_type: str, content: str) -> tuple[str, list[Attachment]]:
    try:
        body = json.loads(content)
    except (ValueError, RecursionError):
        return "", []
    if not isinstance(body, dict):
        return "", []
    if msg_type == "text":
        return _string(body.get("text")), []
    if msg_type == "post":
        return _parse_post(body)
    if msg_type == "image":
        key = _string(body.get("image_key"))
        return "", [Attachment("image", key, key)] if key else []
    if msg_type in ("file", "audio"):
        key = _string(body.get("file_key"))
        name = _string(body.get("file_name")) or key
        kind = "file" if msg_type == "file" else "voice"
        return "", [Attachment(kind, key, name)] if key else []
    return "", []


def strip_mentions(text: str, mentions: list[dict], bot_open_id: str) -> tuple[str, bool]:
    replacements = {}
    addressed = False
    for mention in mentions:
        if not isinstance(mention, dict):
            continue
        key = _string(mention.get("key"))
        identity = mention.get("id")
        if bot_open_id and isinstance(identity, dict) and identity.get("open_id") == bot_open_id:
            addressed = True
            replacements[key] = ""
        else:
            name = _string(mention.get("name"))
            if name:
                replacements[key] = f"@{name}"
    return _MENTION.sub(lambda match: replacements.get(match[0], match[0]), text).strip(), addressed
