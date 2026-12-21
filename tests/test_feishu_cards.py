import json

from pion_agent.channels.base import Attachment, Button
from pion_agent.channels.feishu.cards import (
    MAX_CARD_CHARS,
    buttons_card,
    closed_card,
    parse_message_content,
    strip_mentions,
    text_card,
)


def test_text_card_shape():
    assert text_card("**你好**") == {
        "config": {"update_multi": True},
        "elements": [{"tag": "markdown", "content": "**你好**"}],
    }
    worst_case = text_card("\0" * MAX_CARD_CHARS)
    assert len(json.dumps({"content": json.dumps(worst_case)}, ensure_ascii=False)) < 30_000


def test_buttons_card_carries_data():
    rows = [[Button("批准", "allow:1"), Button("拒绝", "deny:1")], [Button("详情", "info:1")]]
    card = buttons_card("请选择", rows)
    assert card["config"]["update_multi"] is True
    body, first, second = card["elements"]
    assert body == {"tag": "markdown", "content": "请选择"}
    for element, row in zip((first, second), rows, strict=True):
        assert element["tag"] == "action"
        assert [(item["tag"], item["text"], item["value"]) for item in element["actions"]] == [
            ("button", {"tag": "plain_text", "content": button.label}, {"data": button.data})
            for button in row
        ]
    assert closed_card("已批准") == {
        "config": {"update_multi": True},
        "elements": [{"tag": "markdown", "content": "已批准"}],
    }


def test_parse_text_post_image_file_audio():
    assert parse_message_content("text", '{"text":"你好"}') == ("你好", [])
    post = {
        "title": "标题",
        "content": [
            [{"tag": "text", "text": "读"}, {"tag": "a", "text": "文档", "href": "https://example.test"}],
            [{"tag": "at", "user_id": "@_user_1"}, {"tag": "text", "text": " 看图"},
             {"tag": "img", "image_key": "img_post"}],
        ],
    }
    expected = ("标题\n读文档\n@_user_1 看图", [Attachment("image", "img_post", "img_post")])
    assert parse_message_content("post", json.dumps(post)) == expected
    assert parse_message_content("post", json.dumps({"zh_cn": post})) == expected
    assert parse_message_content("image", '{"image_key":"img_dm"}') == (
        "", [Attachment("image", "img_dm", "img_dm")],
    )
    assert parse_message_content("file", '{"file_key":"file_dm","file_name":"资料.pdf"}') == (
        "", [Attachment("file", "file_dm", "资料.pdf")],
    )
    assert parse_message_content("audio", '{"file_key":"voice_dm","duration":1234}') == (
        "", [Attachment("voice", "voice_dm", "voice_dm")],
    )


def test_parse_unknown_and_malformed():
    for msg_type, content in (
        ("video", '{"file_key":"x"}'), ("text", '{"text":'), ("text", '["你好"]'),
        ("text", '{"text":123}'), ("image", '{"file_key":"x"}'),
        ("post", '{"content":[null,[4,{"tag":"img"}]]}'),
    ):
        assert parse_message_content(msg_type, content) == ("", [])


def test_strip_mentions_bot_and_others():
    bot = {"key": "@_user_1", "id": {"open_id": "ou_bot"}, "name": "机器人"}
    other = {"key": "@_user_10", "id": {"open_id": "ou_other"}, "name": "小明"}
    assert strip_mentions("@_user_1 你好", [bot], "ou_bot") == ("你好", True)
    assert strip_mentions("@_user_10 你好", [other], "ou_bot") == ("@小明 你好", False)
    assert strip_mentions("@_user_1 @_user_10 你好", [bot, other], "ou_bot") == ("@小明 你好", True)
    assert strip_mentions("@_user_10 你好", [bot], "ou_bot") == ("@_user_10 你好", True)
