import re
import stat

import pytest

from pion_agent.memory import (
    ENTRY_DELIMITER,
    MemoryError_,
    MemorySnapshot,
    MemoryStore,
)


@pytest.fixture
def memory(home):
    return MemoryStore(home, memory_char_limit=50, user_char_limit=20)


def test_add_and_read_back(home, memory):
    assert memory.snapshot() == MemorySnapshot((), (), (0, 50), (0, 20))
    memory.add("memory", "  第一条  ")
    memory.add("memory", "第二条")
    memory.add("user", "偏好中文")

    assert ENTRY_DELIMITER == "\n§\n"
    assert home.memory_file.read_text(encoding="utf-8") == "第一条\n§\n第二条"
    assert home.user_file.read_text(encoding="utf-8") == "偏好中文"
    reopened = MemoryStore(home, memory_char_limit=50, user_char_limit=20)
    snapshot = reopened.snapshot()
    assert snapshot == MemorySnapshot(("第一条", "第二条"), ("偏好中文",), (9, 50), (4, 20))
    home.memory_file.write_text("  第一条  \n§\n   \n§\n 第二条 \n", encoding="utf-8")
    assert reopened.entries("memory") == ["第一条", "第二条"]
    reopened.add("user", "偏好短句")
    assert snapshot.user == ("偏好中文",)


def test_add_duplicate_is_noop(home, memory):
    memory.add("memory", "same entry")
    before = home.memory_file.stat()

    memory.add("memory", "same entry")

    after = home.memory_file.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert memory.entries("memory") == ["same entry"]


def test_replace_unique_substring(memory):
    memory.add("memory", "The shell is Bash")
    memory.add("memory", "Run pytest")
    memory.replace("memory", "is Bash", "The shell is Zsh")
    assert memory.entries("memory") == ["The shell is Zsh", "Run pytest"]


def test_replace_ambiguous_lists_matches(memory):
    memory.add("memory", "Morning: run tests")
    memory.add("memory", "Evening: run tests")
    with pytest.raises(MemoryError_, match=r"(?i)matches") as error:
        memory.replace("memory", "run tests", "Run tests once")

    assert "Morning:" in str(error.value)
    assert "Evening:" in str(error.value)
    assert memory.entries("memory") == ["Morning: run tests", "Evening: run tests"]


def test_remove_missing_reports_error(memory):
    memory.add("user", "Prefers text")
    with pytest.raises(MemoryError_, match=r"(?i)no .*match"):
        memory.remove("user", "email")
    assert memory.entries("user") == ["Prefers text"]


def test_limit_rejects_and_reports_numbers(memory):
    memory.add("memory", "甲" * 40)
    with pytest.raises(MemoryError_) as error:
        memory.add("memory", "乙" * 10)

    assert re.findall(r"\d+", str(error.value)) == ["40", "50", "53"]
    assert memory.usage("memory") == (40, 50)
    assert memory.entries("memory") == ["甲" * 40]


@pytest.mark.parametrize(("content", "reason"), [
    ("a§b", "delimiter"),
    ("a\x00b", "control"),
    ("a\u200bb", "invisible"),
    ("a\u202eb", "invisible"),
    ("\rtrimmed", "control"),
    ("\r", "control"),
    ("第一行\n第二行", None),
    ("第一列\t第二列", None),
])
def test_rejects_delimiter_control_and_invisible_chars(memory, content, reason):
    if reason is None:
        memory.add("memory", content)
        assert memory.entries("memory") == [content]
    else:
        with pytest.raises(MemoryError_, match=reason):
            memory.add("memory", content)
        assert memory.entries("memory") == []
        memory.add("memory", "original")
        with pytest.raises(MemoryError_, match=reason):
            memory.replace("memory", "original", content)
        assert memory.entries("memory") == ["original"]


def test_hand_edited_oversized_file_still_loads(home, memory):
    oversized = "字" * 5000
    home.memory_file.write_text(oversized, encoding="utf-8")
    assert memory.entries("memory") == [oversized]
    assert memory.usage("memory") == (5000, 50)
    with pytest.raises(MemoryError_, match=r"(?i)(merge|remove).*first"):
        memory.add("memory", "extra")
    with pytest.raises(MemoryError_):
        memory.replace("memory", "字", "新" * 5000)
    memory.replace("memory", "字", "短" * 100)
    assert memory.usage("memory") == (100, 50)
    memory.add("memory", "短" * 100)
    memory.remove("memory", "短")
    assert memory.entries("memory") == []


def test_file_mode_0600_and_atomic(home, memory):
    assert not home.memory_file.exists()
    memory.add("memory", "first")
    assert stat.S_IMODE(home.memory_file.stat().st_mode) == 0o600
    home.memory_file.chmod(0o644)
    with home.memory_file.open(encoding="utf-8") as original:
        memory.add("memory", "second")
        assert original.read() == "first"
        assert home.memory_file.read_text(encoding="utf-8") == "first\n§\nsecond"
    assert stat.S_IMODE(home.memory_file.stat().st_mode) == 0o600
    assert list(home.memories_dir.iterdir()) == [home.memory_file]
