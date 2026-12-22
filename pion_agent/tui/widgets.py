import re

from markdown_it import MarkdownIt
from textual import events
from textual.binding import Binding
from textual.containers import Vertical
from textual.content import Content
from textual.message import Message
from textual.widgets import Markdown, Static, TextArea

from pion_agent.i18n import Lang, t

_ESCAPE = re.compile(
    r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c|$)"
    r"|(?:\x1b[P^_X]|[\x90\x98\x9e\x9f])[^\x1b\x9c]*(?:\x1b\\|\x9c|$)"
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]?"
    r"|\x1b[ -/]*[0-~]?"
)
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def safe_text(text: str) -> str:
    return _CONTROLS.sub("", _ESCAPE.sub("", text))


def _markdown_parser() -> MarkdownIt:
    parser = MarkdownIt("commonmark", {"html": False}).disable(["link", "image", "autolink"])

    def clean_tokens(state):
        for token in state.tokens:
            token.content = safe_text(token.content)
            for child in token.children or ():
                child.content = safe_text(child.content)

    parser.core.ruler.after("inline", "clean_console_text", clean_tokens)
    return parser


class AssistantMessage(Markdown):
    def __init__(self, text: str | None = None):
        super().__init__(
            safe_text(text) if text is not None else None,
            parser_factory=_markdown_parser, open_links=False,
        )
        self.chunks: list[str] = []

    async def flush(self) -> None:
        await self.update(safe_text("".join(self.chunks)))


class ChatInput(TextArea):
    BINDINGS = (
        Binding("ctrl+j", "newline", show=False),
        Binding("up", "history_up", show=False),
        Binding("down", "history_down", show=False),
    )

    class Submitted(Message):
        def __init__(self, text: str):
            super().__init__()
            self.text = text

    def __init__(self, lang: Lang = "zh"):
        super().__init__(
            id="input", compact=True, disabled=True, placeholder=t(lang, 'tui.widgets.input'),
        )
        self._sent_history: list[str] = []
        self._history_index: int | None = None
        self._recalled = ""

    def on_key(self, event: events.Key) -> None:
        # TextArea 直接处理 Enter，先拦截以免它插入换行。
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            self._submit()

    def on_paste(self, event: events.Paste) -> None:
        event.stop()

    def _submit(self) -> None:
        if self.text.strip():
            text = self.text
            self._sent_history.append(text)
            self._history_index = None
            self.clear()
            self.post_message(self.Submitted(text))

    def action_newline(self) -> None:
        self.replace("\n", *self.selection, maintain_selection_offset=False)

    def action_history_up(self) -> None:
        if not self._recall(-1):
            self.action_cursor_up()

    def action_history_down(self) -> None:
        if not self._recall(1):
            self.action_cursor_down()

    def _recall(self, offset: int) -> bool:
        if not self._sent_history:
            return False
        if self._history_index is None or self.text != self._recalled:
            self._history_index = None
            if self.text:
                return False
            self._history_index = len(self._sent_history)
        index = min(len(self._sent_history), max(0, self._history_index + offset))
        self._history_index = index
        self._recalled = self._sent_history[index] if index < len(self._sent_history) else ""
        self.load_text(self._recalled)
        self.move_cursor(self.document.end)
        return True


class ToolSummary(Static, can_focus=True):
    BINDINGS = (Binding("enter,space", "toggle", show=False),)

    def action_toggle(self) -> None:
        details = self.parent.query_one(".tool-details", Static)
        details.display = not details.display
        if details.display:
            details.scroll_visible(animate=False)

    def on_click(self) -> None:
        self.action_toggle()


class ToolLine(Vertical):
    def __init__(self, name: str, arguments: str, *, expandable: bool = True):
        super().__init__()
        self._arguments = safe_text(arguments)
        summary = " ".join(self._arguments.split())
        if len(summary) > 80:
            summary = summary[:79] + "…"
        self._label = f"▸ {safe_text(name)} {summary}".rstrip()
        summary_type = ToolSummary if expandable else Static
        self._summary = summary_type(self._label, markup=False, classes="tool-summary")
        self._details = Static(self._arguments, markup=False, classes="tool-details") if expandable else None
        if self._details is not None:
            self._details.display = False

    def compose(self):
        yield self._summary
        if self._details is not None:
            yield self._details

    def set_output(self, output: str) -> None:
        if self._details is not None:
            self._details.update(f"{self._arguments}\n{safe_text(output)}")

    def finish(self, ok: bool, seconds: float | None = None) -> None:
        duration = "" if seconds is None else f" {seconds:.1f}s"
        self._summary.update(f"{self._label}  {'✓' if ok else '✗'}{duration}")


class PromptChoice(Static):
    def __init__(self, index: int, label: str):
        super().__init__(f"{index + 1}. {safe_text(label)}", markup=False, classes="prompt-choice")
        self.index = index

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.parent.choose(self.index)


class PromptCard(Vertical, can_focus=True):
    BINDINGS = (
        Binding("up,left", "move(-1)", show=False),
        Binding("down,right", "move(1)", show=False),
        Binding("enter", "choose_selected", show=False),
    )

    class Answered(Message):
        def __init__(self, card: "PromptCard", value: str):
            super().__init__()
            self.card = card
            self.value = value

    def __init__(self, event: dict):
        super().__init__(classes="prompt-card")
        self.message_id = event["message_id"]
        self._text = safe_text(event["text"])
        self._options = event["options"]
        self._choices = [PromptChoice(i, item["label"]) for i, item in enumerate(self._options)]
        self._selected = 0
        self._answered = False
        if self._choices:
            self._choices[0].add_class("selected")

    def compose(self):
        yield Static(self._text, markup=False)
        yield from self._choices

    def action_move(self, offset: int) -> None:
        if self._choices and not self._answered:
            self._choices[self._selected].remove_class("selected")
            self._selected = (self._selected + offset) % len(self._choices)
            choice = self._choices[self._selected]
            choice.add_class("selected")
            choice.scroll_visible(animate=False)

    def action_choose_selected(self) -> None:
        self.choose(self._selected)

    def on_key(self, event: events.Key) -> None:
        if event.character in ("1", "2", "3", "4"):
            event.stop()
            self.choose(int(event.character) - 1)

    def choose(self, index: int) -> None:
        if index < len(self._options) and not self._answered:
            self._answered = True
            self.add_class("answered")
            self.post_message(self.Answered(self, self._options[index]["value"]))


def plain(text: str) -> Content:
    return Content(safe_text(text))
