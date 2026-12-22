from datetime import datetime

from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from pion_agent.console import Backend, BackendError
from pion_agent.i18n import Lang, localize_error, t

from .widgets import plain


class SessionsScreen(ModalScreen[bool]):
    DEFAULT_CSS = """
    SessionsScreen { background: $background; }
    SessionsScreen OptionList { height: 1fr; }
    #sessions-message { height: auto; }
    #sessions-message.error { color: $error; }
    """
    BINDINGS = (Binding("escape", "dismiss(False)", show=False),)

    def __init__(self, backend: Backend, query: str = "", *, lang: Lang = "zh"):
        super().__init__()
        self._backend = backend
        self._lang = lang
        self._query = plain(query).plain.replace("\n", " ")

    def compose(self) -> ComposeResult:
        yield Input(self._query, placeholder=t(self._lang, 'tui.sessions.search'))
        yield OptionList()
        yield Static(t(self._lang, 'tui.sessions.loading'), id="sessions-message")

    async def on_mount(self) -> None:
        await self._load(self._query)

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        await self._load(event.value.strip())

    async def _load(self, query: str) -> None:
        listing = self.query_one(OptionList)
        listing.clear_options()
        try:
            result = await self._backend.request("sessions", **({"query": query} if query else {}))
        except BackendError as error:
            self._message(localize_error(self._lang, error), error=True)
            return
        rows = result["sessions"]
        for row in rows:
            timestamp = datetime.fromtimestamp(row["created_at"]).strftime("%Y-%m-%d %H:%M")
            preview = row["snippet"] if query else row["preview"]
            current = t(self._lang, 'tui.sessions.current') if row["current"] else ""
            label = t(self._lang, 'tui.sessions.row', id=row['id'], timestamp=timestamp, count=row['count'], current=current)
            listing.add_option(Option(plain(f"{label}\n{preview}" if preview else label), id=str(row["id"])))
        self._message("" if rows else t(self._lang, 'tui.sessions.no_matches') if query else t(self._lang, 'tui.sessions.no_history'))

    def _message(self, text: str, *, error: bool = False) -> None:
        status = self.query_one("#sessions-message", Static)
        status.update(plain(text))
        status.set_class(error, "error")

    async def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        try:
            await self._backend.request("switch", session_id=int(event.option_id))
        except BackendError as error:
            self._message(localize_error(self._lang, error), error=True)
        else:
            self.dismiss(True)
