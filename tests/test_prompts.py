import errno
import os
import pty
import select
import signal
import sys
import time
from contextlib import suppress
from types import SimpleNamespace

import pytest

from pion_agent.cli import prompts
from pion_agent.cli.prompts import confirm, format_choice, parse_yes_no


@pytest.mark.parametrize(("answer", "default", "expected"), [
    ("", True, True),
    ("", False, False),
    ("Y", False, True),
    (" YES ", False, True),
    ("n", True, False),
    ("No", True, False),
    ("是", True, None),
    ("否", False, None),
    ("maybe", True, None),
])
def test_parse_yes_no(answer, default, expected):
    assert parse_yes_no(answer, default) is expected


@pytest.mark.parametrize(("default", "expected"), [(True, "[Y/n]"), (False, "[y/N]")])
def test_format_choice(default, expected):
    assert format_choice(default) == expected


@pytest.mark.parametrize(("lang", "retry", "fallback"), [
    ("en", "Please enter Y or N.", "Invalid input. Using the default."),
    ("zh", "请输入 Y 或 N。", "输入无效，使用默认选项。"),
])
@pytest.mark.parametrize(("answers", "expected", "exhausted"), [
    (("x", "y"), True, False),
    (("x", "是", "maybe"), False, True),
])
def test_confirm_reasks_then_defaults(lang, retry, fallback, answers, expected, exhausted):
    replies = iter(answers)
    events = []

    def read(prompt):
        events.append(prompt)
        return next(replies)

    assert confirm("Continue?", False, read=read, say=events.append, lang=lang) is expected
    prompt = "Continue? [y/N] "
    assert events == [prompt, retry, prompt] + ([retry, prompt, fallback] if exhausted else [])


def test_confirm_eof_propagates():
    def read(prompt):
        raise EOFError

    with pytest.raises(EOFError):
        confirm("继续？", True, read=read)


@pytest.mark.parametrize("stdin", [False, True])
@pytest.mark.parametrize("stdout", [False, True])
@pytest.mark.parametrize("env", [{}, {"TERM": ""}, {"TERM": "dumb"}, {"TERM": "xterm"}])
def test_use_arrow_keys(stdin, stdout, env):
    assert prompts.use_arrow_keys(
        SimpleNamespace(isatty=lambda: stdin), SimpleNamespace(isatty=lambda: stdout), env,
    ) is (stdin and stdout and env == {"TERM": "xterm"})


OPTIONS = [("a", "Alpha"), ("b", "Beta")]
MODELS = [(str(i), f"model-{i:02}") for i in range(49)] + [("gpt", "GPT model")]


@pytest.mark.parametrize(("count", "index", "height", "expected"), [
    (0, 0, 10, range(0)),
    (3, 2, 10, range(3)),
    (50, 0, 10, range(10)),
    (50, 10, 10, range(5, 15)),
    (50, 49, 10, range(40, 50)),
    (50, 10, 1, range(10, 11)),
])
def test_visible_option_indices(count, index, height, expected):
    assert prompts._visible_option_indices(count, index, height) == expected


def select_numbered(options, *answers, default=None):
    replies = iter(answers)
    output = []
    result = prompts.select_numbered(
        "选择", options, default=default, read=lambda _: next(replies), say=output.append,
    )
    return result, output


def test_select_numbered_by_number():
    assert select_numbered(OPTIONS, "2")[0] == "b"


def test_select_numbered_default_on_enter():
    assert select_numbered(OPTIONS, "", default="b")[0] == "b"
    assert select_numbered(OPTIONS, "", "1")[0] == "a"


def test_select_numbered_filter_then_pick():
    result, output = select_numbered(MODELS, "gPt", "1")
    assert result == "gpt"
    assert output[-1] == "1. GPT model"


def test_select_numbered_caps_display():
    result, output = select_numbered(MODELS, "20")
    assert result == "19"
    assert [line for line in output if ". model-" in line] == [
        f"{i + 1}. model-{i:02}" for i in range(20)
    ]
    assert any("关键字" in line for line in output)


def test_select_numbered_invalid_then_valid():
    assert select_numbered(OPTIONS, "99", "x_no_match", "1")[0] == "a"


@pytest.mark.parametrize("failure", [RuntimeError, KeyboardInterrupt, EOFError])
def test_select_falls_back_when_pt_fails(monkeypatch, failure):
    def broken(*args):
        raise failure

    monkeypatch.setattr(prompts, "use_arrow_keys", lambda *args: True)
    monkeypatch.setattr(prompts, "_select_interactive", broken)
    monkeypatch.setattr("builtins.input", lambda _: "2")
    if failure is RuntimeError:
        assert prompts.select("选择", OPTIONS) == "b"
    else:
        with pytest.raises(failure):
            prompts.select("选择", OPTIONS)


def test_select_non_tty_uses_numbered(monkeypatch):
    def unexpected(*args):
        pytest.fail("interactive selector called for non-tty input")

    monkeypatch.setattr(prompts, "use_arrow_keys", lambda *args: False)
    monkeypatch.setattr(prompts, "_select_interactive", unexpected)
    monkeypatch.setattr("builtins.input", lambda _: "1")
    assert prompts.select("选择", OPTIONS) == "a"


@pytest.mark.parametrize(("lang", "notice"), [
    ("en", "Invalid input. Using the default."),
    ("zh", "输入无效，使用默认选项。"),
])
def test_confirm_localizes_notice_but_keeps_english_choices(lang, notice):
    requests = []
    output = []

    def read(prompt):
        requests.append(prompt)
        return "?"

    assert prompts.confirm("Continue?", True, lang=lang, read=read, say=output.append)
    assert requests == ["Continue? [Y/n] "] * 3
    assert output == [prompts.t(lang, "prompts.invalid_yes_no")] * 2 + [notice]


@pytest.mark.parametrize(("lang", "no_match", "invalid_number", "choose"), [
    ("en", "No matching options.", "Enter a valid number.", "Choose: "),
    ("zh", "没有匹配项。", "请输入有效编号。", "请选择："),
])
def test_numbered_menu_localizes_feedback(lang, no_match, invalid_number, choose):
    output = []
    requests = []
    replies = iter(["unmatched", "99", "2"])

    def read(prompt):
        requests.append(prompt)
        return next(replies)

    assert prompts.select_numbered("Select", OPTIONS, lang=lang, read=read, say=output.append) == "b"
    assert no_match in output
    assert invalid_number in output
    assert requests == [choose] * 3
@pytest.mark.skipif(sys.platform != "darwin", reason="macOS /dev/tty kqueue regression")
def test_interactive_selector_reads_from_controlling_tty():
    child, terminal = pty.fork()
    if child == 0:
        os.execve(
            "/bin/bash",
            [
                "/bin/bash", "-c", 'exec "$1" -c "$2" </dev/tty', "_", sys.executable,
                (
                    'from pion_agent.cli.prompts import select; '
                    'assert select("Choose fixture", [("item", "Fixture")], default="item") == "item"'
                ),
            ],
            {**os.environ, "TERM": "xterm"},
        )

    output = bytearray()
    answered = False
    reaped = False
    deadline = time.monotonic() + 10
    try:
        while True:
            readable, _, _ = select.select([terminal], [], [], max(0, deadline - time.monotonic()))
            if not readable:
                pytest.fail(f"TTY picker timed out: {bytes(output)!r}")
            try:
                chunk = os.read(terminal, 4096)
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
                break
            if not chunk:
                break
            output.extend(chunk)
            if not answered and b"Choose fixture" in output:
                os.write(terminal, b"\r")
                answered = True
        _, status = os.waitpid(child, 0)
        reaped = True
        assert os.waitstatus_to_exitcode(status) == 0, bytes(output)
        assert b"Choose fixture Fixture" in output
    finally:
        os.close(terminal)
        if not reaped:
            with suppress(ProcessLookupError):
                os.kill(child, signal.SIGKILL)
            os.waitpid(child, 0)
