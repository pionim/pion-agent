"""将常见 Markdown 转成 Telegram 支持的 HTML。"""

import re
from html import escape
from urllib.parse import urlsplit

_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})([^\r\n]*)")
_HEADING = re.compile(r" {0,3}#{1,6}[ \t]+(.+)")
_QUOTE = re.compile(r" {0,3}>[ \t]?(.*)")
_LIST = re.compile(r"^([ \t]*)(?:[-+*]|[0-9]+[.)])[ \t]+")
_MARKERS = re.compile(r"`+|\*+|_+|~+|\[|\\.")
_URL_PART = re.compile(r"[()]")
_TAGS = {"**": "b", "__": "b", "*": "i", "_": "i", "~~": "s"}


def _link(text: str, start: int) -> tuple[str, int] | None:
    label_end = text.find("]", start + 1)
    if label_end == -1 or text[label_end + 1:label_end + 2] != "(":
        return None
    url_start = label_end + 2
    depth = 1
    for mark in _URL_PART.finditer(text, url_start):
        depth += 1 if mark[0] == "(" else -1
        if depth:
            continue
        url = text[url_start:mark.start()]
        try:
            parsed = urlsplit(url)
        except ValueError:
            return None
        if parsed.scheme not in {"http", "https", "tg", "mailto"}:
            return None
        if any(char.isspace() or ord(char) < 32 for char in url):
            return None
        if not (parsed.path if parsed.scheme == "mailto" else parsed.netloc):
            return None
        label = _inline(text[start + 1:label_end], links=False)
        return f'<a href="{escape(url)}">{label}</a>', mark.end()
    return None


def _inline(text: str, *, links: bool = True) -> str:
    output: list[str] = []
    frames: list[tuple[str, list[str]]] = [("", output)]
    pos = 0
    while match := _MARKERS.search(text, pos):
        marker = match[0]
        start = match.start()
        previous = frames[-1][1]
        previous.append(escape(text[pos:start]))
        pos = match.end()
        if marker[0] == "\\":
            previous.append(escape(marker[1:] if marker[1] in r"\`*_~[]()>" else marker))
        elif marker == "[":
            link = _link(text, start) if links else None
            if link is None:
                previous.append("[")
            else:
                link_html, pos = link
                previous.append(link_html)
        elif marker[0] == "`":
            closing = next(
                (run for run in re.finditer(r"`+", text[pos:]) if run[0] == marker), None,
            )
            if closing is None:
                previous.append(escape(text[start:]))
                pos = len(text)
                break
            previous.append(f"<code>{escape(text[pos:pos + closing.start()])}</code>")
            pos += closing.end()
        elif marker[0] in "*_" or marker == "~~":
            before = text[start - 1] if start else ""
            after = text[pos:pos + 1]
            intraword = marker[0] == "_" and before.isalnum() and after.isalnum()
            remaining = len(marker)
            if before and not before.isspace() and not intraword:
                while len(frames) > 1:
                    opened, content = frames[-1]
                    if opened[0] != marker[0] or len(opened) > remaining:
                        break
                    frames.pop()
                    remaining -= len(opened)
                    tag = _TAGS[opened]
                    frames[-1][1].append(f"<{tag}>{''.join(content)}</{tag}>")
            if remaining and after and not after.isspace() and not intraword:
                # Strong precedes emphasis for a run of three opening markers.
                while remaining:
                    width = min(remaining, 2)
                    frames.append((marker[0] * width, []))
                    remaining -= width
            frames[-1][1].append(marker[0] * remaining)
        else:
            previous.append(escape(marker))
    frames[-1][1].append(escape(text[pos:]))
    while len(frames) > 1:
        marker, content = frames.pop()
        frames[-1][1].extend((marker, "".join(content)))
    return "".join(output)


def to_html(markdown: str) -> str:
    lines = markdown.split("\n")
    output = []
    pos = 0
    while pos < len(lines):
        line = lines[pos]
        pos += 1
        fence = _FENCE.fullmatch(line.rstrip("\r"))
        if fence and (fence[1][0] != "`" or "`" not in fence[2]):
            marker, info = fence.groups()
            closer = re.compile(rf" {{0,3}}{marker[0]}{{{len(marker)},}}[ \t]*\r?")
            end = next((i for i in range(pos, len(lines)) if closer.fullmatch(lines[i])), None)
            if end is None:
                output.append(escape("\n".join(lines[pos - 1:])))
                break
            language = info.strip().split(maxsplit=1)
            attr = f' class="language-{language[0]}"' if language and re.fullmatch(
                r"[\w+.-]+", language[0],
            ) else ""
            code = escape("\n".join(lines[pos:end]) + "\n") if pos < end else ""
            output.append(f"<pre><code{attr}>{code}</code></pre>")
            pos = end + 1
        elif quote := _QUOTE.fullmatch(line):
            quoted = [quote[1]]
            while pos < len(lines) and (quote := _QUOTE.fullmatch(lines[pos])):
                quoted.append(quote[1])
                pos += 1
            # Telegram 不支持嵌套引用，将引用内的标记留在同一个引用块里。
            content = _inline("\n".join(quoted))
            output.append(f"<blockquote>{content}</blockquote>")
        elif heading := _HEADING.fullmatch(line):
            title = re.sub(r"[ \t]+#+[ \t]*$", "", heading[1])
            output.append(f"<b>{_inline(title)}</b>")
        else:
            output.append(_inline(_LIST.sub(r"\1• ", line, count=1)))
    return "\n".join(output)


def split_text(text: str, limit: int = 4096) -> list[str]:
    if limit <= 0:
        raise ValueError("文字分段上限必须大于 0")
    parts = []
    start = 0
    while start + limit < len(text):
        end = start + limit
        if "\ud800" <= text[end - 1] <= "\udbff" and "\udc00" <= text[end] <= "\udfff":
            end -= 1
            if end == start:
                raise ValueError("文字分段上限不足以容纳一个 UTF-16 代理对")
        paragraph = text.rfind("\n\n", start, end)
        newline = text.rfind("\n", start, end)
        if paragraph >= start:
            end = paragraph + 2
        elif newline >= start:
            end = newline + 1
        parts.append(text[start:end])
        start = end
    if start < len(text):
        parts.append(text[start:])
    return parts
