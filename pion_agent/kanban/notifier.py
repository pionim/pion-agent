from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import sqlite3
import tempfile
from collections.abc import Callable
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from pion_agent.i18n import Lang, resolve_language, t
from pion_agent.identity import PairingError

from .boards import board_dir, list_boards, open_board
from .db import Board, Event, KanbanError, Subscription

if TYPE_CHECKING:
    from pion_agent.config import Config
    from pion_agent.gateway import Gateway
    from pion_agent.identity import Identity
    from pion_agent.paths import Home

_logger = logging.getLogger(__name__)
_failures = {"crashed", "timed_out", "violation", "spawn_failed"}
_reset_failures = {"assigned", "completed", "approved", "unblocked"}


def _event_text(board: Board, event: Event, lang: Lang = "zh") -> str:
    task = board.get(event.task_id)
    if event.kind == "gave_up":
        count = 0
        after = 0
        while after < event.id:
            for entry in board.events(task_id=task.id, after=after):
                after = entry.id
                if entry.id >= event.id:
                    break
                if entry.kind in _reset_failures:
                    count = 0
                elif entry.kind in _failures or entry.kind == "gave_up":
                    count += 1
        label = t(lang, 'kanban_notice.abandoned', count=count + 1)
    else:
        label = t(lang, f"kanban_notice.{event.kind}")
    text = t(lang, 'kanban_notice.event', id=task.id, title=task.title, state=label, detail=event.detail)
    if event.kind == "completed" and task.artifacts:
        text += "\n" + "\n".join(task.artifacts)
    return text


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _write(path: Path, value) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False,
        ) as file:
            temporary = Path(file.name)
            json.dump(value, file)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _fallback_cursor(directory: Path) -> int:
    # 调度锁换到另一个 profile 时，从所有调度网关已处理的位置继续。
    return max((_read(path, 0) for path in directory.glob(".notifier-cursor-*.json")), default=0)


@contextmanager
def _delivery_lock(directory: Path):
    # 游标在批量认领时即推进。投递和回退期间，其他网关不能处理这一批。
    fd = os.open(directory / ".notifier.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


class Notifier:
    def __init__(self, home: Home, config: Callable[[], Config], gateway: Gateway, identity: Identity, *,
                 is_dispatcher: Callable[[], bool]):
        self._home = home
        self._config = config
        self._gateway = gateway
        self._is_dispatcher = is_dispatcher
        self._stop = asyncio.Event()
        self._loop: asyncio.Task[None] | None = None
        self._tick_lock = asyncio.Lock()
        self._failures: dict[tuple[str, int, int], int] = {}

    async def start(self) -> None:
        if self._loop is None:
            self._stop.clear()
            self._loop = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stop.set()
        if self._loop is not None:
            await self._loop
            self._loop = None
        async with self._tick_lock:
            pass

    async def _run(self) -> None:
        while not self._stop.is_set():
            await self.tick()
            try:
                await asyncio.wait_for(self._stop.wait(), self._config().kanban_notify_interval)
            except TimeoutError:
                pass

    async def tick(self) -> int:
        async with self._tick_lock:
            delivered = 0
            try:
                slugs = list_boards(self._home)
            except (KanbanError, OSError) as error:
                _logger.warning("无法读取待通知的看板（%s）。", type(error).__name__)
                return 0
            for slug in slugs:
                directory = board_dir(self._home, slug)
                if not (directory / "board.db").is_file():
                    continue
                try:
                    with closing(open_board(self._home, slug)) as board:
                        if board.subscriptions(profile=self._home.profile) or (
                            self._is_dispatcher() and board.unsubscribed_events(_fallback_cursor(directory))
                        ):
                            with _delivery_lock(directory) as acquired:
                                if acquired:
                                    delivered += await self._deliver(board, directory)
                except (KanbanError, OSError, PairingError, sqlite3.Error, ValueError) as error:
                    _logger.warning("无法处理看板 %s 的通知（%s）。", slug, type(error).__name__)
            return delivered

    async def _deliver(self, board: Board, directory: Path) -> int:
        retired_path = directory / ".notifier-retired.json"
        retired = _read(retired_path, {})
        count = 0
        for subscription in board.subscriptions(profile=self._home.profile):
            count += await self._deliver_subscription(board, subscription, retired_path, retired)
        if self._is_dispatcher():
            cursor = directory / f".notifier-cursor-{self._home.profile}.json"
            for event in board.unsubscribed_events(_fallback_cursor(directory)):
                if not self._is_dispatcher():
                    break
                text = (
                    _event_text(board, event, resolve_language(self._config().language))
                    if event.id > retired.get(str(event.task_id), 0)
                    else None
                )
                _write(cursor, event.id)
                if text is not None:
                    count += await self._send_home(text)
        return count

    async def _deliver_subscription(
        self, board: Board, subscription: Subscription, retired_path: Path, retired: dict[str, int],
    ) -> int:
        previous = subscription.last_event_id
        task = board.get(subscription.task_id)
        terminal = task.status in {"done", "archived"}
        # 只有当前扫描时已经终结的任务才参与清理。
        latest = self._latest_event(board, task.id, previous) if terminal else previous
        count = 0
        for event in board.claim_events(subscription.id):
            key = (board.slug, subscription.id, event.id)
            text = _event_text(board, event, resolve_language(self._config().language))
            try:
                count += await self._send_subscription(subscription, event, text)
            except Exception as error:  # noqa: BLE001 — 渠道失败按事件重试。
                failures = self._failures.get(key, 0) + 1
                _logger.warning("看板 %s 的通知投递失败（%s）。", board.slug, type(error).__name__)
                if failures < 5:
                    self._failures[key] = failures
                    board.rewind(subscription.id, previous)
                    return count
                count += await self._send_home(text)
            self._failures.pop(key, None)
            previous = event.id
        if terminal and board.get(task.id).status in {"done", "archived"} and (
            self._latest_event(board, task.id, latest) == latest
        ):
            # 保留已处理的事件范围，避免删掉最后一条订阅后再投到主对话。
            retired[str(task.id)] = latest
            _write(retired_path, retired)
            board.unsubscribe(task.id, subscription.profile, subscription.channel, subscription.chat_id)
        return count

    @staticmethod
    def _latest_event(board: Board, task_id: int, after: int) -> int:
        while events := board.events(task_id=task_id, after=after):
            after = events[-1].id
        return after

    async def _send_subscription(self, subscription: Subscription, event: Event, text: str) -> bool:
        lang = resolve_language(self._config().language)
        target = (subscription.channel, subscription.chat_id)
        if not self._gateway.is_owner_chat(*target):
            return await self._send_home(text)
        mode = "notify" if event.kind == "review_requested" else subscription.mode
        sent = False
        if mode in {"notify", "both"}:
            sent = await self._gateway.send_text(*target, text)
        if mode in {"wake", "both"}:
            woke = await self._gateway.wake(*target, text + t(lang, 'kanban_notice.wake'))
            if not woke and not sent:
                return await self._send_home(text)
            return sent or woke
        return sent

    async def _send_home(self, text: str) -> bool:
        target = self._gateway.home_chat()
        if target is not None and self._gateway.is_owner_chat(*target):
            try:
                return await self._gateway.send_text(*target, text)
            except Exception as error:  # noqa: BLE001 — 备用投递只尝试一次。
                _logger.warning("看板通知未能送到主对话（%s）。", type(error).__name__)
                return False
        _logger.warning("没有可用的主对话，已丢弃看板通知。")
        return False
