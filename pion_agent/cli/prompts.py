import logging
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import TextIO

from pion_agent.i18n import Lang, t

Option = tuple[str, str]


def parse_yes_no(text: str, default: bool) -> bool | None:
    answer = text.strip().lower()
    if not answer:
        return default
    if answer in ("y", "yes"):
        return True
    if answer in ("n", "no"):
        return False
    return None


def format_choice(default: bool) -> str:
    return "[Y/n]" if default else "[y/N]"


def confirm(
    prompt: str,
    default: bool,
    *,
    read: Callable[[str], str] = input,
    say: Callable[[str], None] = print,
    lang: Lang = "zh",
) -> bool:
    for attempt in range(3):
        answer = parse_yes_no(read(f"{prompt} {format_choice(default)} "), default)
        if answer is not None:
            return answer
        if attempt < 2:
            say(t(lang, "prompts.invalid_yes_no"))
    say(t(lang, "prompts.confirm_default"))
    return default


def use_arrow_keys(stdin: TextIO, stdout: TextIO, env: Mapping[str, str]) -> bool:
    return stdin.isatty() and stdout.isatty() and env.get("TERM", "") not in ("", "dumb")


def _filter_options(options: Sequence[Option], query: str) -> list[Option]:
    term = query.casefold()
    return [(value, label) for value, label in options if term in label.casefold() or term in value.casefold()]


def select_numbered(
    prompt: str,
    options: Sequence[Option],
    *,
    default: str | None = None,
    read: Callable[[str], str] = input,
    say: Callable[[str], None] = print,
    lang: Lang = "zh",
    limit: int = 20,
) -> str:
    matches = options
    while True:
        say(prompt)
        if len(matches) > limit:
            say(t(lang, "prompts.narrow"))
        for index, (value, label) in enumerate(matches[:limit], 1):
            suffix = t(lang, "prompts.option_default") if value == default else ""
            say(f"{index}. {label}{suffix}")
        answer = read(t(lang, "prompts.choose")).strip()
        if not answer:
            if default is not None:
                return default
            matches = options
            continue
        if answer.isdecimal():
            try:
                number = int(answer)
            except ValueError:
                number = 0
            if 1 <= number <= min(limit, len(matches)):
                return matches[number - 1][0]
            say(t(lang, "prompts.invalid_number"))
            continue
        matches = _filter_options(options, answer)
        if not matches:
            say(t(lang, "prompts.no_match"))
            matches = options


def _visible_option_indices(count: int, index: int, height: int) -> range:
    start = min(max(index - height // 2, 0), max(count - height, 0))
    return range(start, min(start + height, count))


def _select_interactive(prompt: str, options: Sequence[Option], default: str | None, lang: Lang) -> str:
    from prompt_toolkit import print_formatted_text
    from prompt_toolkit.application import Application
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import HSplit, Layout, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.styles import Style
    from prompt_toolkit.widgets import TextArea

    matches = list(options)
    index = next((i for i, (value, _) in enumerate(matches) if value == default), 0)
    list_height = 10

    def filter_changed(buffer):
        nonlocal matches, index
        matches = _filter_options(options, buffer.text)
        index = 0

    search = TextArea(height=1, prompt=t(lang, "prompts.filter"), multiline=False)
    search.buffer.on_text_changed += filter_changed

    def render_options():
        if not matches:
            return [("", t(lang, "prompts.no_match"))]
        lines = []
        visible = _visible_option_indices(len(matches), index, list_height)
        for i in visible:
            _, label = matches[i]
            if i == index:
                lines.extend([("[SetCursorPosition]", ""), ("class:selected", f"> {label}")])
            else:
                lines.append(("", f"  {label}"))
            lines.append(("", "\n"))
        return lines[:-1]

    def render_help():
        help_text = t(lang, "prompts.controls")
        hidden = len(matches) - list_height
        if hidden > 0:
            help_text = t(lang, "prompts.hidden", count=hidden, help=help_text)
        return help_text

    bindings = KeyBindings()

    @bindings.add("up")
    @bindings.add("down")
    def move(event):
        nonlocal index
        if matches:
            step = -1 if event.key_sequence[-1].key == "up" else 1
            index = (index + step) % len(matches)

    @bindings.add("enter")
    def choose(event):
        if matches:
            event.app.exit(result=matches[index])

    @bindings.add("c-c")
    def cancel(event):
        event.app.exit(exception=KeyboardInterrupt())

    @bindings.add("c-d")
    def end_input(event):
        if not search.text:
            event.app.exit(exception=EOFError())
        else:
            search.buffer.delete()

    layout = Layout(HSplit([
        Window(FormattedTextControl(prompt), height=1),
        search,
        Window(FormattedTextControl(render_options), height=lambda: max(1, min(len(matches), list_height)),
               wrap_lines=False),
        Window(FormattedTextControl(render_help), height=1),
    ]), focused_element=search)
    app: Application[Option] = Application(
        layout=layout, key_bindings=bindings, full_screen=False, erase_when_done=True,
        style=Style.from_dict({"selected": "reverse"}),
    )
    if sys.platform == "darwin" and os.ttyname(sys.stdin.fileno()) == "/dev/tty":
        import asyncio
        import selectors
        from concurrent.futures import ThreadPoolExecutor

        # macOS kqueue cannot register /dev/tty, which the installer opens for setup.
        def run_on_tty() -> Option:
            with asyncio.Runner(
                loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
            ) as runner:
                return runner.run(app.run_async(handle_sigint=False))

        with ThreadPoolExecutor(max_workers=1) as executor:
            value, label = executor.submit(run_on_tty).result()
    else:
        value, label = app.run(in_thread=True)
    print_formatted_text(f"{prompt} {label}", output=app.output)
    return value


def select(
    prompt: str, options: Sequence[Option], *, default: str | None = None, lang: Lang = "zh",
) -> str:
    if use_arrow_keys(sys.stdin, sys.stdout, os.environ):
        try:
            return _select_interactive(prompt, options, default, lang)
        except EOFError:
            raise
        except Exception:  # noqa: BLE001 - unsupported terminals can fail in several ways.
            logging.getLogger(__name__).debug(t(lang, "prompts.fallback"))
    return select_numbered(prompt, options, default=default, read=input, lang=lang)
