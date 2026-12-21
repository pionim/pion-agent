from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Static, TabbedContent, TabPane

from pion_agent.console import Backend, BackendError

from .widgets import plain

_TABS = (
    ("pairing", "配对"), ("owners", "主人"), ("models", "模型"),
    ("toolsets", "工具集"), ("channels", "渠道"), ("cron", "定时任务"),
    ("extensions", "扩展"),
)
_CHANNEL_STATES = {"ok": "正常", "off": "停用", "error": "异常"}
_CRON_STATES = {"active": "启用", "paused": "暂停", "completed": "已完成"}


class _ConfirmScreen(ModalScreen[bool]):
    DEFAULT_CSS = """
    _ConfirmScreen { align: center middle; }
    _ConfirmScreen Vertical { width: 64; max-width: 100%; height: auto; padding: 1; background: $panel; }
    _ConfirmScreen Horizontal { height: auto; }
    """
    BINDINGS = (Binding("escape", "dismiss(False)", show=False),)

    def __init__(self, question: str):
        super().__init__()
        self._question = question

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(plain(self._question), id="confirmation")
            with Horizontal():
                yield Button("取消", id="cancel")
                yield Button("确认", id="confirm", variant="error")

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


def _subject(item: dict) -> str:
    kind = "群" if item["kind"] == "group" else "用户"
    name, identifier = item["name"], item["id"]
    target = f"{name}（{identifier}）" if name and name != identifier else identifier
    return f"{item['channel']} {kind} {target}"


def _pairing_rows(status: dict) -> list:
    rows = [Static("待批准的配对")]
    if not status["pending"]:
        rows.append(Static("没有待批准的配对"))
    for item in status["pending"]:
        label = _subject(item)
        argv = ["pairing", "approve", item["channel"], item["code"]]
        buttons = [_AdminButton("批准", argv)]
        if item["kind"] == "user":
            buttons.append(_AdminButton(
                "批准为主人", [*argv, "--owner"], confirmation=f"批准 {label} 并指定为主人？",
            ))
        rows.append(_row(f"{label} · 配对码 {item['code']}", *buttons))
    rows.append(Static("已批准的配对"))
    for item in status["approved"]:
        label = _subject(item)
        argv = ["pairing", "revoke", item["channel"], item["id"]]
        if item["kind"] == "group":
            argv.append("--group")
        rows.append(_row(label, _AdminButton("撤销", argv, confirmation=f"撤销 {label} 的配对？")))
    return rows


def _owner_rows(status: dict) -> list:
    rows = []
    for is_owner, heading in ((True, "当前的主人"), (False, "可指定为主人的用户")):
        rows.append(Static(heading))
        users = [item for item in status["approved"]
                 if item["kind"] == "user" and item["owner"] == is_owner]
        if not users:
            rows.append(Static("无"))
        for item in users:
            label = _subject(item)
            args = [item["channel"], item["id"]]
            if is_owner:
                button = _AdminButton(
                    "移除主人", ["owner", "remove", *args], confirmation=f"移除 {label} 的主人身份？",
                )
            else:
                button = _AdminButton("指定为主人", ["owner", "add", *args])
            rows.append(_row(label, button))
    return rows


def _model_rows(status: dict) -> list:
    model = status["model"] or "未设置"
    fallback = status["fallback"] or "未设置"
    rows = [Static(plain(f"对话模型：{model}\n候补模型：{fallback}"))]
    media = status.get("media", {})
    auto_reply = {"off": "关闭", "on": "开启", "voice": "仅回复语音消息"}
    rows.append(Static(plain(
        f"图像生成：{media.get('image') or '未配置'}\n"
        f"语音转文字：{media.get('transcription') or '未配置'}\n"
        f"文字转语音：{media.get('speech') or '未配置'}\n"
        f"自动语音回复：{auto_reply[media.get('auto_reply', 'off')]}"
    )))
    for provider in status["providers"]:
        name = provider["name"]
        if not provider["models"]:
            rows.append(Static(plain(f"{name}：未声明模型")))
        for model in provider["models"]:
            rows.append(_row(
                f"{name}/{model}",
                _AdminButton("设为对话模型", ["model", "set", name, model]),
                _AdminButton("设为候补", ["model", "fallback", name, model]),
            ))
    return rows


def _toolset_rows(status: dict) -> list:
    rows = []
    for item in status["toolsets"]:
        label = item["name"]
        buttons = []
        for field, role in (("owner", "主人"), ("restricted", "受限用户")):
            enabled = item[field]
            label += f" · {role}：{'启用' if enabled else '停用'}"
            argv = ["toolsets", "disable" if enabled else "enable", item["name"]]
            if field == "restricted":
                argv.append("--restricted")
            buttons.append(_AdminButton(f"{'停用' if enabled else '启用'}（{role}）", argv))
        rows.append(_row(label, *buttons))
    return rows


def _channel_rows(status: dict) -> list:
    return [
        _row(" · ".join(part for part in (
            item["label"], _CHANNEL_STATES[item["state"]], item["detail"],
        ) if part))
        for item in status["channels"]
    ]


def _cron_rows(status: dict) -> list:
    rows = []
    for item in status.get("cron", []):
        job_id = item["id"]
        state = item["state"]
        buttons = []
        if state == "active":
            buttons.append(_AdminButton("暂停", ["cron", "pause", job_id]))
        elif state == "paused":
            buttons.append(_AdminButton("恢复", ["cron", "resume", job_id]))
        if state == "active":
            buttons.append(_AdminButton("立即运行", ["cron", "run", job_id]))
        buttons.append(_AdminButton(
            "删除", ["cron", "remove", job_id],
            confirmation=f"删除定时任务 {item['name']}（{job_id}）？",
        ))
        label = (
            f"{item['name']}（{job_id}） · {_CRON_STATES[state]} · {item['schedule']}\n"
            f"下次：{item['next_run_at'] or '—'} · 上次状态：{item['last_status'] or '—'}"
            f" · 投递：{item['deliver']}"
        )
        rows.append(_row(label, *buttons))
    return rows or [Static("还没有定时任务")]


def _extension_rows(status: dict) -> list:
    plugin_states = {"loaded": "已加载", "failed": "加载失败", "disabled": "未启用", "missing": "未找到"}
    sources = {"directory": "目录", "package": "已安装的包"}
    server_states = {
        "connected": "已连接", "connecting": "连接中", "failed": "失败", "disabled": "已停用",
    }
    rows = [Static(plain("插件"))]
    for item in status.get("plugins", []):
        fields = (item["name"], item["version"], sources.get(item["source"], ""),
                  plugin_states[item["state"]], item["detail"])
        rows.append(_row(" · ".join(filter(None, fields))))
    if not status.get("plugins"):
        rows.append(_row("没有发现插件"))
    rows.append(Static(plain("MCP 服务器")))
    for item in status.get("mcp", []):
        state = server_states[item["state"]]
        fields = (item["name"], state, f'{item["tools"]} 个工具',
                  item["detail"] if item["detail"] != state else "")
        rows.append(_row(" · ".join(filter(None, fields))))
    if not status.get("mcp"):
        rows.append(_row("没有配置 MCP 服务器"))
    browser = status.get("browser", {})
    state = "未安装"
    if browser.get("installed"):
        state = "运行中" if browser["running"] else "未运行"
    login = "保存登录状态" if browser.get("persist_login") else "不保存登录状态"
    rows.append(_row(f"浏览器：{state} · {browser.get('contexts', 0)} 个上下文 · {login}"))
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

    def __init__(self, backend: Backend):
        super().__init__()
        self._backend = backend
        self._working = False

    def compose(self) -> ComposeResult:
        with TabbedContent(id="manage-tabs"):
            for identifier, title in _TABS:
                with TabPane(title, id=identifier):
                    yield VerticalScroll(id=f"{identifier}-rows")
        yield Static("正在读取状态…", id="manage-output")

    async def on_mount(self) -> None:
        try:
            await self._refresh()
        except BackendError as error:
            self._output(str(error), error=True)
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
        for (identifier, _), build in zip(_TABS, builders, strict=True):
            pane = next(self.query(f"#{identifier}-rows").results(VerticalScroll), None)
            if pane is None:
                return
            await pane.remove_children()
            if not pane.is_attached:
                return
            await pane.mount(*(build(snapshot) or [Static("无")]))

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
                _ConfirmScreen(button.confirmation),
            ):
                return
            try:
                result = await self._backend.request("admin", argv=button.argv)
            except BackendError as error:
                self._output(str(error), error=True)
                return
            failed = result["code"] != 0
            output = result["output"]
            try:
                await self._refresh(render=not failed)
            except BackendError as error:
                output = f"{output.rstrip()}\n{error}"
                failed = True
            self._output(output, error=failed)
        finally:
            self._working = False

    def action_back(self) -> None:
        if not self._working:
            self.dismiss()
