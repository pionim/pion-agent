from html.parser import HTMLParser

import pytest


@pytest.fixture
def formatter():
    from pion_agent.channels.telegram import format

    return format


def test_inline_styles(formatter):
    assert formatter.to_html("**甲** __乙__ *丙* _丁_ ~~戊~~ `己`") == (
        "<b>甲</b> <b>乙</b> <i>丙</i> <i>丁</i> <s>戊</s> <code>己</code>"
    )


def test_fenced_code_with_language(formatter):
    assert formatter.to_html("```python\nx < 1\n```") == (
        '<pre><code class="language-python">x &lt; 1\n</code></pre>'
    )


def test_same_line_backticks_are_inline_code(formatter):
    assert formatter.to_html("```**x**```") == "<code>**x**</code>"


def test_html_special_chars_escaped(formatter):
    assert formatter.to_html("a < b && c > d") == "a &lt; b &amp;&amp; c &gt; d"


def test_code_content_not_formatted(formatter):
    assert formatter.to_html("`**x**`\n```\n**y**\n```") == (
        "<code>**x**</code>\n<pre><code>**y**\n</code></pre>"
    )


@pytest.mark.parametrize("source", ["未闭合 **粗体", "`行内", "```py\n**代码**"])
def test_unclosed_markers_literal(formatter, source):
    assert formatter.to_html(source) == source


@pytest.mark.parametrize("source", ["**粗 *斜***", "**粗 _斜_**", "___粗斜___"])
def test_nested_bold_italic_well_formed(formatter, source):
    expected = "<b><i>粗斜</i></b>" if source.startswith("___") else "<b>粗 <i>斜</i></b>"
    assert formatter.to_html(source) == expected


def test_links_and_headings_and_lists_and_quotes(formatter):
    assert formatter.to_html(
        "# 标题\n> 引用\n> **下一行**\n- [链接](https://example.test/a_(b)?a=1&b=2)\n1. 项"
    ) == (
        '<b>标题</b>\n<blockquote>引用\n<b>下一行</b></blockquote>\n'
        '• <a href="https://example.test/a_(b)?a=1&amp;b=2">链接</a>\n• 项'
    )


@pytest.mark.parametrize("source", [
    "**甲 *乙***", "**甲 _乙** 丙_", "`</b>`", "\n> **甲\n> 乙**",
    "[**链**](https://example.test/q?x=\"a\")", "```py\n<b>\n```",
    "[甲](javascript:alert(1))", "[甲](https://test/a(b)c)",
])
def test_output_tags_balanced(formatter, source):
    stack = []

    class Parser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            assert tag in {"b", "i", "s", "pre", "code", "a", "blockquote"}
            if tag == "a":
                assert dict(attrs)["href"].startswith("https://")
            stack.append(tag)

        def handle_endtag(self, tag):
            assert stack and stack.pop() == tag

    parser = Parser()
    parser.feed(formatter.to_html(source))
    parser.close()
    assert not stack


def test_split_prefers_paragraph_then_line(formatter):
    assert formatter.split_text("aa\n\nbbb\ncccc\nddddd", 8) == [
        "aa\n\n", "bbb\n", "cccc\n", "ddddd",
    ]


def test_split_hard_cuts_long_line(formatter):
    assert formatter.split_text("abcdefghijk", 4) == ["abcd", "efgh", "ijk"]


def test_split_does_not_break_surrogate_pairs_or_exceed_limit(formatter):
    pair = "\ud83d\ude00"
    assert formatter.split_text(f"ab{pair}c😀d", 3) == ["ab", pair + "c", "😀d"]
