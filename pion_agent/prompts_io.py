import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from secrets import token_hex
from typing import TYPE_CHECKING, Literal

from pion_agent.channels.base import Button
from pion_agent.i18n import Lang, t

if TYPE_CHECKING:
    from pion_agent.gateway import Gateway

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Answer:
    kind: Literal["button", "text", "timeout", "cancelled", "undeliverable"]
    value: str = ""


@dataclass
class _PromptRace:
    events: dict[tuple[str, str], asyncio.Event]
    cancel: asyncio.Event | None
    winner: tuple[str, str] | None = None
    answer: Answer | None = None

    def cancelled(self) -> bool:
        return self.cancel is not None and self.cancel.is_set()

    def resolve(self, target: tuple[str, str], answer: Answer) -> None:
        self.winner, self.answer = target, answer
        for other, event in self.events.items():
            if other != target:
                event.set()


@dataclass
class _PendingPrompt:
    target: tuple[str, str]
    options: tuple[Button, ...]
    numbered: bool
    accept_text: bool
    owner_only: bool
    only_user: str | None
    result: asyncio.Future[Answer]
    cancel: asyncio.Event | None
    message_id: str | None = None
    deadline: float | None = None
    race: _PromptRace | None = None

    def can_cancel(self, user_id: str, *, is_owner: bool) -> bool:
        if self.owner_only and not is_owner:
            return False
        return (
            self.only_user is None or self.only_user == user_id
            or (is_owner and not self.owner_only)
        )

    def is_open(self) -> bool:
        return (
            not self.result.done()
            and (self.cancel is None or not self.cancel.is_set())
            and (self.race is None or not self.race.cancelled())
            and (self.deadline is None or self.deadline > asyncio.get_running_loop().time())
        )

    def resolve(self, answer: Answer) -> None:
        # 在接收回答时立即关闭其他目标的答题窗口。
        if self.race is not None:
            self.race.resolve(self.target, answer)
        self.result.set_result(answer)

    def text_answer(self, text: str) -> Answer | None:
        if self.numbered:
            for index, option in enumerate(self.options, 1):
                if text.strip() == str(index):
                    return Answer("button", option.data)
        if self.accept_text:
            return Answer("text", text)
        return None

    def closed_text(self, answer: Answer, lang: Lang) -> str:
        if answer.kind == "button":
            label = next(option.label for option in self.options if option.data == answer.value)
            return t(lang, "chat.prompt_selected", label=label)
        if answer.kind == "text":
            return t(lang, "chat.prompt_received")
        if (
            answer.kind == "cancelled" and self.race is not None
            and self.race.winner != self.target and self.race.answer is not None
            and self.race.answer.kind in {"button", "text"} and not self.race.cancelled()
        ):
            return t(lang, "chat.prompt_handled_elsewhere")
        key = "chat.prompt_timeout" if answer.kind == "timeout" else "chat.prompt_cancelled"
        return t(lang, key)


class Prompter:
    def __init__(self, gateway: "Gateway"):
        self._gateway = gateway

    def can_prompt(self, channel_name: str) -> bool:
        channel = self._gateway.channel(channel_name)
        return channel is not None and channel.can_prompt

    async def ask_first(
        self, targets: Sequence[tuple[str, str]], text, rows, *,
        timeout, owner_only=True, cancel=None,
    ) -> Answer:
        if self._gateway._stopping or (cancel is not None and cancel.is_set()):
            return Answer("cancelled")
        race = _PromptRace({target: asyncio.Event() for target in targets}, cancel)

        async def relay_cancel(signal: asyncio.Event) -> None:
            await signal.wait()
            for event in race.events.values():
                event.set()

        relay = asyncio.create_task(relay_cancel(cancel)) if cancel is not None else None
        try:
            answers = await asyncio.gather(
                *(self.ask(
                    target, text, rows, timeout=timeout, owner_only=owner_only,
                    cancel=event, _race=race,
                ) for target, event in race.events.items()),
            )
        finally:
            if relay is not None:
                relay.cancel()
                await asyncio.gather(relay, return_exceptions=True)
        if race.answer is not None:
            return race.answer
        for kind in ("cancelled", "timeout"):
            for answer in answers:
                if answer.kind == kind:
                    return answer
        return Answer("cancelled" if race.cancelled() else "undeliverable")

    async def ask(
        self, target: tuple[str, str], text: str, rows: Sequence[Sequence[Button]], *,
        timeout: float, accept_text: bool = False, owner_only: bool = True,
        only_user: str | None = None,
        closed_text: Callable[[Answer], str] | None = None,
        cancel: asyncio.Event | None = None,
        _race: _PromptRace | None = None,
    ) -> Answer:
        channel = self._gateway.channel(target[0])
        if channel is None or not channel.can_prompt:
            return Answer("undeliverable")
        if (
            self._gateway._stopping or (cancel is not None and cancel.is_set())
            or (_race is not None and _race.cancelled())
        ):
            return Answer("cancelled")

        pending = self._gateway._pending_prompts
        prompt_id = token_hex(4)
        while prompt_id in pending:
            prompt_id = token_hex(4)
        prefix = f"p:{prompt_id}:"
        options = tuple(button for row in rows for button in row)
        if channel.supports_buttons and any(
            len((prefix + button.data).encode("utf-8")) > 64 for button in options
        ):
            return Answer("undeliverable")
        outgoing = tuple(
            tuple(Button(button.label, prefix + button.data) for button in row)
            for row in rows
        )
        result = asyncio.get_running_loop().create_future()
        prompt = _PendingPrompt(
            target, options, not channel.supports_buttons, accept_text, owner_only, only_user,
            result, cancel, race=_race,
        )
        pending[prompt_id] = prompt
        cancel_task = None
        answer = Answer("cancelled")
        try:
            try:
                prompt.message_id = await channel.send_buttons(target[1], text, outgoing)
            except Exception as error:  # noqa: BLE001 — 渠道故障作为投递失败返回。
                _logger.warning("无法发送提问（%s）。", type(error).__name__)
                return Answer("undeliverable")

            prompt.deadline = asyncio.get_running_loop().time() + timeout
            waiters = [result]
            if cancel is not None:
                cancel_task = asyncio.create_task(cancel.wait())
                waiters.append(cancel_task)
            await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if result.done():
                answer = result.result()
            elif (
                (cancel is None or not cancel.is_set())
                and (_race is None or not _race.cancelled())
            ):
                answer = Answer("timeout")
            return answer
        finally:
            del pending[prompt_id]
            if cancel_task is not None:
                cancel_task.cancel()
                await asyncio.gather(cancel_task, return_exceptions=True)
            if prompt.message_id is not None:
                try:
                    note = (
                        closed_text(answer) if closed_text is not None
                        else prompt.closed_text(answer, self._gateway.language)
                    )
                    await channel.close_buttons(target[1], prompt.message_id, note)
                except Exception as error:  # noqa: BLE001 — 收尾失败不改变已获得的答案。
                    _logger.warning("无法关闭提问（%s）。", type(error).__name__)
