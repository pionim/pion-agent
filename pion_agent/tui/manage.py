from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Static, TabbedContent, TabPane

from pion_agent.console import Backend, BackendError
from pion_agent.i18n import Lang, localize_error, t

from .widgets import plain


def _tabs(lang: Lang):
    return (
        ("pairing", t(lang, "manage.pairing")), ("owners", t(lang, "manage.owner")), ("models", t(lang, "manage.models")),
        ("toolsets", t(lang, "manage.toolsets")), ("channels", t(lang, "manage.channels")), ("cron", t(lang, "manage.cron")),
        ("extensions", t(lang, "manage.extensions")),
    )

class _ConfirmScreen(ModalScreen[bool]):
    DEFAULT_CSS = """
    _ConfirmScreen { align: center middle; }
    _ConfirmScreen Vertical { width: 64; max-width: 100%; height: auto; padding: 1; background: $panel; }
    _ConfirmScreen Horizontal { height: auto; }
    """
    BINDINGS = (Binding("escape", "dismiss(False)", show=False),)

    def __init__(self, question: str, lang: Lang):
        super().__init__()
        self._question = question
        self._lang = lang

    def compose(self) -> ComposeResult:
        lang = self._lang
        with Vertical():
            yield Static(plain(self._question), id="confirmation")
            with Horizontal():
                yield Button(t(lang, "manage.cancel"), id="cancel")
                yield Button(t(lang, "manage.confirm"), id="confirm", variant="error")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.dismiss(event.button.id == "confirm")


class _AdminButton(Button):
    def __init__(self, label: str, argv: list[str], *, confirmation: str = ""):
        super().__init__(label)
        self.argv = argv
        self.confirmation = confirmation


def _row(label: str, *buttons: _AdminButton) -> Vertical:
    children = [Static(plain(label))]
    if buttons:
        children.append(Horizontal(*buttons))
    return Vertical(*children, classes="manage-row")


def _subject(item: dict, lang: Lang) -> str:
    kind = t(lang, "manage.group") if item["kind"] == "group" else t(lang, "manage.user")
    name, identifier = item["name"], item["id"]
    target = f"{name}（{identifier}）" if name and name != identifier else identifier
    return f"{item['channel']} {kind} {target}"


def _pairing_rows(status: dict, lang: Lang) -> list:
    rows = [Static(t(lang, "manage.pending"))]
    if not status["pending"]:
        rows.append(Static(t(lang, "manage.no_pending")))
    for item in status["pending"]:
        label = _subject(item, lang)
        argv = ["pairing", "approve", item["channel"], item["code"]]
        buttons = [_AdminButton(t(lang, "manage.approve"), argv)]
        if item["kind"] == "user":
            buttons.append(_AdminButton(
                t(lang, "manage.approve_owner"), [*argv, "--owner"], confirmation=t(lang, "manage.confirm_owner", label=label),
            ))
        rows.append(_row(t(lang, "manage.pair_code", label=label, code=item["code"]), *buttons))
    rows.append(Static(t(lang, "manage.approved")))
    for item in status["approved"]:
        label = _subject(item, lang)
        argv = ["pairing", "revoke", item["channel"], item["id"]]
        if item["kind"] == "group":
            argv.append("--group")
        rows.append(_row(label, _AdminButton(t(lang, "manage.revoke"), argv, confirmation=t(lang, "manage.confirm_revoke", label=label))))
    return rows


def _owner_rows(status: dict, lang: Lang) -> list:
    rows = []
    for is_owner, heading in ((True, t(lang, "manage.current_owners")), (False, t(lang, "manage.eligible_owners"))):
        rows.append(Static(heading))
        users = [item for item in status["approved"]
                 if item["kind"] == "user" and item["owner"] == is_owner]
        if not users:
            rows.append(Static(t(lang, "manage.none")))
        for item in users:
            label = _subject(item, lang)
            args = [item["channel"], item["id"]]
            if is_owner:
                button = _AdminButton(
                    t(lang, "manage.remove_owner"), ["owner", "remove", *args], confirmation=t(lang, "manage.confirm_remove_owner", label=label),
                )
            else:
                button = _AdminButton(t(lang, "manage.make_owner"), ["owner", "add", *args])
            rows.append(_row(label, button))
    return rows


def _model_rows(status: dict, lang: Lang) -> list:
    model = status["model"] or t(lang, "manage.unset")
    fallback = status["fallback"] or t(lang, "manage.unset")
    rows = [Static(plain(t(lang, "manage.model_summary", model=model, fallback=fallback)))]
    media = status.get("media", {})
    auto_reply = {"off": t(lang, "manage.disabled"), "on": t(lang, "manage.enabled"), "voice": t(lang, "manage.voice_only")}
    rows.append(Static(plain(
        t(lang, "manage.media",
          image=media.get("image") or t(lang, "manage.unconfigured"),
          transcription=media.get("transcription") or t(lang, "manage.unconfigured"),
          speech=media.get("speech") or t(lang, "manage.unconfigured"),
          auto=auto_reply[media.get("auto_reply", "off")],)
    )))
    for provider in status["providers"]:
        name = provider["name"]
        if not provider["models"]:
            rows.append(Static(plain(t(lang, "manage.no_provider_models", name=name))))
        for model in provider["models"]:
            rows.append(_row(
                f"{name}/{model}",
                _AdminButton(t(lang, "manage.set_chat"), ["model", "set", name, model]),
                _AdminButton(t(lang, "manage.set_fallback"), ["model", "fallback", name, model]),
            ))
    return rows


def _toolset_rows(status: dict, lang: Lang) -> list:
    rows = []
    for item in status["toolsets"]:
        label = item["name"]
        buttons = []
        for field, role in (("owner", t(lang, "manage.owner")), ("restricted", t(lang, "manage.restricted"))):
            enabled = item[field]
            label += t(lang, "manage.role_state", role=role, state=t(lang, "manage.active" if enabled else "manage.off"))
            argv = ["toolsets", "disable" if enabled else "enable", item["name"]]
            if field == "restricted":
                argv.append("--restricted")
            buttons.append(_AdminButton(t(lang, "manage.disable_role" if enabled else "manage.enable_role", role=role), argv))
        rows.append(_row(label, *buttons))
    return rows


def _channel_rows(status: dict, lang: Lang) -> list:
    states = {"ok": t(lang, "manage.ok"), "off": t(lang, "manage.off"), "error": t(lang, "manage.error")}
    return [
        _row(" · ".join(part for part in (
            item["label"], states[item["state"]], item["detail"],
        ) if part))
        for item in status["channels"]
    ]


def _cron_rows(status: dict, lang: Lang) -> list:
    states = {"active": t(lang, "manage.active"), "paused": t(lang, "manage.pause"), "completed": t(lang, "manage.completed")}
    rows = []
    for item in status.get("cron", []):
        job_id = item["id"]
        state = item["state"]
        buttons = []
        if state == "active":
            buttons.append(_AdminButton(t(lang, "manage.pause"), ["cron", "pause", job_id]))
        elif state == "paused":
            buttons.append(_AdminButton(t(lang, "manage.resume"), ["cron", "resume", job_id]))
        if state == "active":
            buttons.append(_AdminButton(t(lang, "manage.run_now"), ["cron", "run", job_id]))
        buttons.append(_AdminButton(
            t(lang, "manage.delete"), ["cron", "remove", job_id],
            confirmation=t(lang, "manage.confirm_delete_job", name=item["name"], job_id=job_id),
        ))
        label = (
            f"{item['name']}（{job_id}） · {states[state]} · {item['schedule']}\n"
            + t(lang, "manage.job_details", next_run=item["next_run_at"] or "—",
              status=item["last_status"] or "—", deliver=item["deliver"])
        )
        rows.append(_row(label, *buttons))
    return rows or [Static(t(lang, "manage.no_cron"))]


def _extension_rows(status: dict, lang: Lang) -> list:
    plugin_states = {"loaded": t(lang, "manage.loaded"), "failed": t(lang, "manage.load_failed"), "disabled": t(lang, "manage.not_enabled"), "missing": t(lang, "manage.missing")}
    sources = {"directory": t(lang, "manage.directory"), "package": t(lang, "manage.package")}
    server_states = {
        "connected": t(lang, "manage.connected"), "connecting": t(lang, "manage.connecting"), "failed": t(lang, "manage.failed"), "disabled": t(lang, "manage.server_disabled"),
    }
    rows = [Static(plain(t(lang, "manage.plugins")))]
    for item in status.get("plugins", []):
        fields = (item["name"], item["version"], sources.get(item["source"], ""),
                  plugin_states[item["state"]], item["detail"])
        rows.append(_row(" · ".join(filter(None, fields))))
    if not status.get("plugins"):
        rows.append(_row(t(lang, "manage.no_plugins")))
    rows.append(Static(plain(t(lang, "manage.mcp_servers"))))
    for item in status.get("mcp", []):
        state = server_states[item["state"]]
        fields = (item["name"], state, t(lang, "manage.mcp_tool_count", count=item["tools"]),
                  item["detail"] if item["detail"] != state else "")
        rows.append(_row(" · ".join(filter(None, fields))))
    if not status.get("mcp"):
        rows.append(_row(t(lang, "manage.no_mcp")))
    browser = status.get("browser", {})
    state = t(lang, "manage.not_installed")
    if browser.get("installed"):
        state = t(lang, "manage.running") if browser["running"] else t(lang, "manage.not_running")
    login = t(lang, "manage.persistent_login") if browser.get("persist_login") else t(lang, "manage.ephemeral_login")
    rows.append(_row(t(lang, "manage.browser", state=state, count=browser.get("contexts", 0), login=login)))
    return rows


class ManageScreen(ModalScreen[None]):
    DEFAULT_CSS = """
    ManageScreen { background: $background; }
    #manage-tabs { height: 1fr; }
    #manage-tabs ContentSwitcher, #manage-tabs TabPane, #manage-tabs VerticalScroll { height: 1fr; }
    .manage-row { height: auto; margin-bottom: 1; }
    .manage-row Horizontal { height: auto; }
    .manage-row Button { width: auto; max-width: 50%; min-width: 0; }
    #manage-output { height: 1; text-wrap: nowrap; text-overflow: ellipsis; background: $panel; }
    #manage-output.error { color: $error; }
    """
    BINDINGS = (Binding("escape", "back", show=False),)

    def __init__(self, backend: Backend, *, lang: Lang = "zh"):
        super().__init__()
        self._backend = backend
        self._lang = lang
        self._working = False

    def compose(self) -> ComposeResult:
        lang = self._lang
        with TabbedContent(id="manage-tabs"):
            for identifier, title in _tabs(lang):
                with TabPane(title, id=identifier):
                    yield VerticalScroll(id=f"{identifier}-rows")
        yield Static(t(lang, "manage.loading"), id="manage-output")

    async def on_mount(self) -> None:
        try:
            await self._refresh()
        except BackendError as error:
            self._output(localize_error(self._lang, error), error=True)
        else:
            self._output("")

    async def _refresh(self, *, render: bool = True) -> None:
        snapshot = await self._backend.request("status")
        if not render:
            return
        builders = (
            _pairing_rows, _owner_rows, _model_rows, _toolset_rows, _channel_rows, _cron_rows,
            _extension_rows,
        )
        for (identifier, _), build in zip(_tabs(self._lang), builders, strict=True):
            pane = next(self.query(f"#{identifier}-rows").results(VerticalScroll), None)
            if pane is None:
                return
            await pane.remove_children()
            if not pane.is_attached:
                return
            await pane.mount(*(build(snapshot, self._lang) or [Static(t(self._lang, "manage.none"))]))

    def _output(self, text: str, *, error: bool = False) -> None:
        # 管理请求返回时，界面可能已卸载面板的子控件。
        line = next(self.query("#manage-output").results(Static), None)
        if line is None:
            return
        line.update(plain(text.rstrip("\n").replace("\n", " · ")))
        line.tooltip = plain(text) if text else None
        line.set_class(error, "error")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button = event.button
        if isinstance(button, _AdminButton) and button.is_attached and not self._working:
            self._working = True
            self.run_worker(self._execute(button))

    async def _execute(self, button: _AdminButton) -> None:
        try:
            if button.confirmation and not await self.app.push_screen_wait(
                _ConfirmScreen(button.confirmation, self._lang),
            ):
                return
            try:
                result = await self._backend.request("admin", argv=button.argv)
            except BackendError as error:
                self._output(localize_error(self._lang, error), error=True)
                return
            failed = result["code"] != 0
            output = result["output"]
            try:
                await self._refresh(render=not failed)
            except BackendError as error:
                output = f"{output.rstrip()}\n{localize_error(self._lang, error)}"
                failed = True
            self._output(output, error=failed)
        finally:
            self._working = False

    def action_back(self) -> None:
        if not self._working:
            self.dismiss()
