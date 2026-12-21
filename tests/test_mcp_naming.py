import re

from pion_agent.mcp.naming import tool_name


def test_basic_and_sanitized():
    assert tool_name("files", "read_file", ()) == "mcp__files__read_file"
    assert tool_name("my-server", "get.item/v2", ()) == "mcp__my_server__get_item_v2"


def test_length_clamped_and_deterministic():
    raw = "x" * 69 + "A"
    name = tool_name("server", raw, ())
    assert re.fullmatch(r"[A-Za-z0-9_]{64}", name)
    assert name == tool_name("server", raw, ())
    assert name != tool_name("server", raw[:-1] + "B", ())


def test_collision_gets_suffix():
    first = tool_name("fake", "a.b", ())
    second = tool_name("fake", "a_b", {first})
    assert first == "mcp__fake__a_b"
    assert re.fullmatch(r"mcp__fake__a_b_[a-f0-9]{8}", second)
    third = tool_name("fake", "a_b", {first, second})
    assert third not in {first, second}
    assert third == tool_name("fake", "a_b", {first, second})
