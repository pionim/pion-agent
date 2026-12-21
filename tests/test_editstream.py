from dataclasses import dataclass, field

import pytest

from pion_agent.channels.base import StreamHandle


@dataclass
class Transport:
    now: float = 0.0
    failures: int = 0
    messages: dict[str, str] = field(default_factory=dict)
    calls: list[tuple[str, str, str]] = field(default_factory=list)

    def clock(self):
        return self.now

    async def send(self, text):
        message_id = str(len(self.messages) + 1)
        self.calls.append(("send", message_id, text))
        self.messages[message_id] = text
        return message_id

    async def edit(self, message_id, text):
        self.calls.append(("edit", message_id, text))
        if self.failures:
            self.failures -= 1
            raise RuntimeError("secret-from-platform")
        self.messages[message_id] = text


@pytest.fixture
def make_stream():
    from pion_agent.channels.editstream import EditStream

    def make(max_chars=30) -> tuple[StreamHandle, Transport]:
        transport = Transport()
        return EditStream(
            transport.send, transport.edit, max_chars=max_chars, clock=transport.clock,
        ), transport

    return make


async def test_first_delta_sends_immediately(make_stream):
    stream, transport = make_stream()
    await stream.append("")
    assert transport.calls == []
    await stream.append("你好")
    assert transport.calls == [("send", "1", "你好")]


async def test_edits_are_throttled(make_stream):
    stream, transport = make_stream()
    await stream.append("a")
    transport.now = 0.2
    await stream.append("b")
    transport.now = 0.9
    await stream.append("c")
    assert transport.calls == [("send", "1", "a")]
    transport.now = 1.0
    await stream.append("d")
    await stream.append("e")
    assert transport.calls == [("send", "1", "a"), ("edit", "1", "abcd")]


async def test_finish_flushes_latest_text(make_stream):
    stream, transport = make_stream()
    await stream.append("a")
    await stream.append("bc")
    await stream.finish()
    assert transport.calls == [("send", "1", "a"), ("edit", "1", "abc")]


async def test_no_edit_when_text_unchanged(make_stream):
    stream, transport = make_stream()
    await stream.append("a")
    transport.now = 2.0
    await stream.append("")
    await stream.finish()
    assert transport.calls == [("send", "1", "a")]


async def test_overflow_continues_in_new_message_at_newline(make_stream):
    stream, transport = make_stream(8)
    await stream.append("甲")
    await stream.append("\n乙\n丙丁戊己庚")
    assert transport.calls == [
        ("send", "1", "甲"), ("edit", "1", "甲\n乙\n"), ("send", "2", "丙丁戊己庚"),
    ]
    await stream.append("辛")
    await stream.finish()
    assert transport.messages == {"1": "甲\n乙\n", "2": "丙丁戊己庚辛"}


async def test_overflow_without_newline_hard_splits(make_stream):
    stream, transport = make_stream(4)
    await stream.append("ab")
    await stream.append("cdef")
    assert transport.calls == [
        ("send", "1", "ab"), ("edit", "1", "abcd"), ("send", "2", "ef"),
    ]


async def test_very_long_single_delta_makes_multiple_messages(make_stream):
    stream, transport = make_stream(4)
    original = "abcdefghijkl"
    await stream.append(original)
    await stream.finish()
    assert len(transport.calls) == 3
    assert all(action == "send" and 0 < len(text) <= 4 for action, _, text in transport.calls)
    assert "".join(transport.messages.values()) == original


@pytest.mark.parametrize(
    ("limit", "expected"),
    [
        (9, [("send", "1", "正文"), ("edit", "1", "正文\n\n说明")]),
        (5, [("send", "1", "正文"), ("send", "2", "说明")]),
    ],
)
async def test_note_appended_or_sent_separately(make_stream, limit, expected):
    stream, transport = make_stream(limit)
    await stream.append("正文")
    await stream.finish(note="说明")
    assert transport.calls == expected


async def test_finish_without_text_sends_placeholder(make_stream):
    stream, transport = make_stream()
    await stream.finish()
    assert transport.calls == [("send", "1", "（没有内容）")]


async def test_finish_with_only_note_sends_note(make_stream):
    stream, transport = make_stream()
    await stream.finish(note="说明")
    assert transport.calls == [("send", "1", "说明")]


async def test_edit_failure_retried_on_next_write(make_stream, caplog):
    stream, transport = make_stream()
    await stream.append("a")
    transport.failures = 1
    transport.now = 1.0
    await stream.append("b")
    assert transport.messages == {"1": "a"}
    assert caplog.records
    assert "secret-from-platform" not in caplog.text
    transport.now = 2.0
    await stream.append("c")
    await stream.finish()
    assert transport.calls == [("send", "1", "a"), ("edit", "1", "ab"), ("edit", "1", "abc")]
    assert transport.messages == {"1": "abc"}


async def test_final_edit_failure_falls_back_to_send(make_stream):
    stream, transport = make_stream()
    await stream.append("a")
    transport.failures = 2
    transport.now = 1.0
    await stream.append("b")
    await stream.append("c")
    await stream.finish()
    assert transport.calls == [
        ("send", "1", "a"), ("edit", "1", "ab"), ("edit", "1", "abc"), ("send", "2", "abc"),
    ]
    assert transport.messages == {"1": "a", "2": "abc"}


async def test_failed_overflow_edit_preserves_pending_content(make_stream):
    stream, transport = make_stream(4)
    await stream.append("ab")
    transport.failures = 2
    await stream.append("cdef")
    await stream.finish()
    assert transport.calls == [
        ("send", "1", "ab"),
        ("edit", "1", "abcd"),
        ("edit", "1", "abcd"),
        ("send", "2", "abcd"),
        ("send", "3", "ef"),
    ]


async def test_note_fits_in_tail_after_failed_overflow_edit(make_stream):
    stream, transport = make_stream(6)
    await stream.append("ab")
    transport.failures = 1
    await stream.append("cdefg")
    await stream.finish(note="注")
    assert transport.messages == {"1": "abcdef", "2": "g\n\n注"}
