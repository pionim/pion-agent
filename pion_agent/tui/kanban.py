from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import HorizontalScroll, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from pion_agent.console import Backend, BackendError

from .widgets import plain

_COLUMNS = ("triage", "todo", "ready", "running", "blocked", "review", "done")


class KanbanScreen(ModalScreen[None]):
    DEFAULT_CSS = """
    KanbanScreen { background: $background; }
    KanbanScreen #kanban-title, KanbanScreen #kanban-message { height: auto; }
    KanbanScreen #kanban-message { color: $error; }
    KanbanScreen #kanban-columns, KanbanScreen #kanban-detail { height: 1fr; }
    KanbanScreen .kanban-column { width: 26; height: 1fr; }
    KanbanScreen .kanban-column Static { height: 1; background: $panel; }
    KanbanScreen OptionList { height: 1fr; }
    KanbanScreen #kanban-detail Static { height: auto; }
    """
    BINDINGS = (
        Binding("left", "column(-1)", "上一列", priority=True),
        Binding("right", "column(1)", "下一列", priority=True),
        Binding("r", "refresh_board", "刷新"),
        Binding("b", "next_board", "切换看板"),
        Binding("escape", "back", "返回", priority=True),
    )
    REFRESH_INTERVAL = 5

    def __init__(self, backend: Backend):
        super().__init__()
        self._backend = backend
        self._board: str | None = None
        self._boards: list[str] = []
        self._columns: dict | None = None
        self._column = 0
        self._task_id: int | None = None

    def compose(self) -> ComposeResult:
        yield Static("正在读取看板…", id="kanban-title")
        with HorizontalScroll(id="kanban-columns"):
            for name in _COLUMNS:
                with Vertical(classes="kanban-column"):
                    yield Static(name, id=f"kanban-head-{name}")
                    yield OptionList(id=f"kanban-list-{name}")
        with VerticalScroll(id="kanban-detail"):
            yield Static(id="kanban-task")
        yield Static(id="kanban-message")
        yield Static("方向键移动 · Enter 查看 · R 刷新 · B 切换看板 · Esc 返回")

    async def on_mount(self) -> None:
        self.query_one("#kanban-detail").display = False
        self._refresh_timer = self.set_interval(self.REFRESH_INTERVAL, self._load)
        await self._load()
        self._focus_column()

    def on_unmount(self) -> None:
        self._refresh_timer.stop()

    def _listing(self, index: int) -> OptionList:
        return self.query_one(f"#kanban-list-{_COLUMNS[index]}", OptionList)

    def _focus_column(self) -> None:
        listing = self._listing(self._column)
        listing.focus()
        listing.parent.scroll_visible(animate=False)

    async def _load(self, board: str | None = None) -> None:
        target = board if board is not None else self._board
        params = {"board": target} if target is not None else {}
        try:
            if self._task_id is None:
                reply = await self._backend.request("kanban", view="board", **params)
                self._render_board(reply)
            else:
                reply = await self._backend.request("kanban", view="task", task_id=self._task_id, **params)
                self._render_task(reply)
        except BackendError as error:
            self.query_one("#kanban-message", Static).update(plain(str(error)))
        else:
            self.query_one("#kanban-message", Static).update("")

    def _render_board(self, reply: dict) -> None:
        self._board = reply["board"]
        self._boards = reply["boards"]
        self.query_one("#kanban-title", Static).update(plain(f"看板 · {self._board}"))
        columns = reply["columns"]
        for index, state in enumerate(_COLUMNS):
            tasks = columns.get(state, [])
            if self._columns is not None and tasks == self._columns.get(state, []):
                continue
            self.query_one(f"#kanban-head-{state}", Static).update(f"{state} ({len(tasks)})")
            listing = self._listing(index)
            selected = listing.highlighted_option
            listing.clear_options()
            listing.add_options(
                Option(plain(
                    f"#{row['id']} {row['title']}\n"
                    f"{row['assignee'] or '未指派'} · 优先级 {row['priority']} · 失败 {row['failures']}"
                ), id=str(row["id"]))
                for row in tasks
            )
            if selected is not None and any(str(row["id"]) == selected.id for row in tasks):
                listing.highlighted = listing.get_option_index(selected.id)
            elif tasks:
                listing.highlighted = 0
        self._columns = columns

    def _render_task(self, reply: dict) -> None:
        task = reply["task"]
        lines = [
            f"#{task['id']} {task['title']} · {task['status']}",
            task["body"], task.get("result") or "", task.get("block_reason") or "",
            "\n评论",
        ]
        lines.extend(f"{row['author']}：{row['body']}" for row in reply["comments"])
        lines.append("\n运行记录")
        lines.extend(
            f"#{row['id']} {row['kind']} · {row['profile']} · {row['status']}\n{row['summary']}"
            for row in reply["runs"]
        )
        lines.append("\n最近事件")
        lines.extend(f"{row['kind']} · {row['actor']}：{row['detail']}" for row in reply["events"])
        self.query_one("#kanban-task", Static).update(plain("\n".join(lines)))

    async def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self._column = _COLUMNS.index(event.option_list.id.removeprefix("kanban-list-"))
        self._task_id = int(event.option_id)
        self.query_one("#kanban-columns").display = False
        detail = self.query_one("#kanban-detail", VerticalScroll)
        detail.display = True
        self.query_one("#kanban-task", Static).update("正在读取任务…")
        detail.scroll_home(animate=False)
        detail.focus()
        await self._load()

    def action_column(self, offset: int) -> None:
        if self._task_id is None:
            if isinstance(self.focused, OptionList):
                self._column = _COLUMNS.index(self.focused.id.removeprefix("kanban-list-"))
            self._column = min(len(_COLUMNS) - 1, max(0, self._column + offset))
            self._focus_column()

    async def action_refresh_board(self) -> None:
        await self._load()

    async def action_next_board(self) -> None:
        if self._task_id is None and len(self._boards) > 1:
            next_board = self._boards[(self._boards.index(self._board) + 1) % len(self._boards)]
            await self._load(next_board)

    async def action_back(self) -> None:
        if self._task_id is None:
            self.dismiss()
            return
        self._task_id = None
        self.query_one("#kanban-detail").display = False
        self.query_one("#kanban-columns").display = True
        self._focus_column()
        await self._load()
