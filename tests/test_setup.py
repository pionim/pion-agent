import re
import socket
import stat
import sys
from types import SimpleNamespace

import pytest
from fakes.feishu_server import FakeFeishu
from fakes.model_server import FakeModelServer, http_error, reply
from fakes.pion_server import FakePionServer
from fakes.telegram_server import FakeTelegram

from pion_agent import model_catalog
from pion_agent.channels.feishu.source import _INSTALL_HINT
from pion_agent.cli import service_cmd, setup_cmd
from pion_agent.cli.main import build_runtime
from pion_agent.cli.prompts import parse_yes_no
from pion_agent.cli.setup_cmd import run_setup
from pion_agent.config import load_config, load_secrets, set_secret, update_config
from pion_agent.errors import UserFacingError


class ScriptedIO:
    lang = "zh"

    def __init__(self, *answers, on_say=None):
        self.answers = iter(answers)
        self.prompts = []
        self.selections = []
        self.output = []
        self.on_say = on_say

    def ask(self, prompt, *, default=None, secret=False):
        self.prompts.append((prompt, default, secret))
        return next(self.answers) or default or ""

    def confirm(self, prompt, *, default):
        self.prompts.append((prompt, default, False))
        answer = parse_yes_no(next(self.answers), default)
        return default if answer is None else answer

    def select(self, prompt, options, *, default=None):
        self.prompts.append((prompt, default, False))
        self.selections.append((prompt, options, default))
        selected = next(self.answers) or default or ""
        assert selected in dict(options)
        return selected

    def say(self, text):
        self.output.append(text)
        if self.on_say:
            self.on_say(text)


async def setup(home, io, **kwargs):
    runtime = build_runtime(home)
    try:
        assert await run_setup(runtime, io, **kwargs) == 0
        assert list(io.answers) == []
    finally:
        if runtime.model is not None:
            await runtime.model.aclose()
        runtime.store.close()


@pytest.fixture(autouse=True)
def without_installed_whisper(monkeypatch):
    # Scripted answers omit the optional prompt unless the test provides a fake SDK.
    monkeypatch.setitem(sys.modules, "faster_whisper", None)


@pytest.fixture
async def model():
    async with FakeModelServer() as model:
        yield model


def answers(model):
    return ("zh", "custom", "test-provider", model.base_url, "test-key-private", "test-model", "4096")


async def test_setup_writes_provider_model_and_secret(home, model):
    model.script(reply("你好"))
    io = ScriptedIO(*answers(model), "skip", "")
    await setup(home, io)
    config = load_config(home)
    assert (config.chat.provider, config.chat.model) == ("test-provider", "test-model")
    provider = config.providers["test-provider"]
    assert provider.base_url == model.base_url
    assert provider.api_key_env == "TEST_PROVIDER_API_KEY"
    assert provider.models["test-model"].context_window == 4096
    assert "TEST_PROVIDER_API_KEY=test-key-private" in home.env_file.read_text()
    assert stat.S_IMODE(home.env_file.stat().st_mode) == 0o600
    assert "test-key-private" not in home.config_file.read_text()
    assert io.prompts[4][2] is True
    assert model.requests[0]["messages"] == [{"role": "user", "content": "你好"}]


async def test_setup_merges_provider_settings_written_during_setup(home, model, monkeypatch):
    model.script(reply("你好"))
    io = ScriptedIO(*answers(model), "skip", "")
    select = io.select

    def select_and_update(prompt, options, *, default=None):
        if "skip" in dict(options):
            update_config(home, "providers.other", {"base_url": "http://localhost", "api_key_env": "OTHER"})
            update_config(home, "providers.test-provider.models.test-model.vision", True)
        return select(prompt, options, default=default)

    monkeypatch.setattr(io, "select", select_and_update)
    await setup(home, io)
    config = load_config(home)
    assert set(config.providers) == {"test-provider", "other"}
    assert config.providers["test-provider"].models["test-model"].vision
    assert config.providers["test-provider"].models["test-model"].context_window == 4096


@pytest.mark.parametrize(("save", "status", "message"), [("y", 401, "密钥"), ("", 503, "HTTP 503")])
async def test_setup_verifies_model_and_can_save_anyway(home, model, save, status, message):
    model.script(http_error(status))
    io = ScriptedIO(*answers(model), save, "skip", "")
    await setup(home, io)
    assert len(model.requests) == 1
    assert any("仍然保存" in prompt for prompt, _, _ in io.prompts)
    assert message in "\n".join(io.output)
    assert (load_config(home).chat is not None) == (save == "y")
    assert home.env_file.exists() == (save == "y")


async def test_setup_pairs_pion_and_clears_old_progress(home, model):
    model.script(reply("你好"))
    state = home.platform_dir("pion") / "state.json"
    state.write_text('{"cursor": 999}')
    async with FakePionServer() as pion:
        def confirm(text):
            if "ABCD-EFGH" in text:
                pion.confirm_pairing()

        io = ScriptedIO(*answers(model), "", pion.api_root, "", on_say=confirm)
        await setup(home, io)
        assert f"{pion.api_root}/pair/ABCD-EFGH" in "\n".join(io.output)
        assert "pion-agent pairing approve pion <配对码> --owner" in "\n".join(io.output)
        assert pion.calls["pair"][0]["source"] == "pion-agent"
        assert pion.calls["pair/token"] == [{"device_code": "test-device-1"}]
        secrets = load_secrets(home)
        assert secrets["PION_BOT_TOKEN"] == pion.token
        assert secrets["PION_API_ROOT"] == pion.api_root
    assert load_config(home).pion.enabled
    assert io.output[-2] == "下一步运行 pion-agent run。"
    assert not state.exists()


async def test_setup_skips_pion_when_unreachable(home, model):
    model.script(reply("你好"))
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        io = ScriptedIO(*answers(model), "pion", f"http://127.0.0.1:{unused.getsockname()[1]}", "")
        await setup(home, io)
    assert load_config(home).chat.model == "test-model"
    assert not load_config(home).pion.enabled
    assert "连接" in "\n".join(io.output) and "跳过" in "\n".join(io.output)


@pytest.mark.parametrize("listed", [True, False])
async def test_setup_rerun_keeps_existing_values(home, model, listed):
    model.script(reply("你好"), reply("你好"))
    await setup(home, ScriptedIO(*answers(model), "skip", ""))
    before = load_config(home)
    before_env = home.env_file.read_text()
    entries = [{"id": "other"}]
    if listed:
        entries.append({"id": "test-model"})
    model.script_models({"data": entries})
    io = ScriptedIO(*([""] * 7), "skip", "")
    await setup(home, io)
    assert load_config(home) == before
    assert home.env_file.read_text() == before_env
    assert len(model.requests) == 2
    assert [default for _, default, _ in io.prompts[:6]] == list(answers(model)[:6])
    assert "4096" in io.prompts[6][0] and "[Y/n]" in io.prompts[6][0]


async def test_setup_rerun_prefers_api_window_to_saved_window(home, model):
    model.script(reply("你好"), reply("你好"))
    await setup(home, ScriptedIO(*answers(model), "skip", ""))
    model.script_models({"data": [{"id": "test-model", "context_length": 8192}]})
    io = ScriptedIO(*([""] * 6), "skip", "")
    await setup(home, io)
    assert "已自动取得上下文窗口：8192 tokens（来源：模型 API）" in io.output
    assert not any("窗口" in prompt for prompt, _, _ in io.prompts)
    assert load_config(home).providers["test-provider"].models["test-model"].context_window == 8192


async def test_setup_never_mentions_telemetry_or_accounts(home, model):
    model.script(reply("你好"))
    io = ScriptedIO(*answers(model), "skip", "")
    await setup(home, io)
    text = "\n".join(io.output + [prompt for prompt, _, _ in io.prompts])
    assert "要连接哪个渠道？" in text
    for forbidden in ("上报", "遥测", "统计", "注册", "登录", "订阅", "test-key-private"):
        assert forbidden not in text




async def test_setup_telegram_writes_token_and_enables(home, model):
    model.script(reply("你好"))
    async with FakeTelegram() as telegram:
        update_config(home, "channels.telegram.api_base", telegram.api_base)
        update_config(home, "channels.pion.enabled", True)
        io = ScriptedIO(*answers(model), "telegram", telegram.token, "")
        await setup(home, io)
        assert telegram.calls["getMe"] == [{}]
    config = load_config(home)
    assert config.telegram.enabled and config.pion.enabled
    assert load_secrets(home)["TELEGRAM_BOT_TOKEN"] == telegram.token
    assert io.prompts[-2][2]
    text = "\n".join(io.output)
    assert "@pion_test_bot" in text and "BotFather" in text
    assert "pion-agent pairing approve telegram <配对码> --owner" in text
    assert telegram.token not in text + home.config_file.read_text()


async def test_setup_telegram_bad_token_writes_nothing(home, model):
    model.script(reply("你好"))
    async with FakeTelegram() as telegram:
        update_config(home, "channels.telegram.api_base", telegram.api_base)
        before = load_config(home).raw
        io = ScriptedIO(*answers(model), "telegram", "123456:wrong_secret")
        await setup(home, io)
    assert load_config(home).raw == {**before, "language": "zh"}
    assert not home.env_file.exists()
    assert "Token 无效" in "\n".join(io.output)
    assert "wrong_secret" not in "\n".join(io.output)


async def test_setup_feishu_writes_credentials_and_domain(home, model, monkeypatch):
    monkeypatch.setattr(setup_cmd, "_feishu_sdk_installed", lambda: True)
    model.script(reply("你好"))
    async with FakeFeishu() as feishu:
        update_config(home, "channels.feishu.api_base", feishu.base_url)
        io = ScriptedIO(*answers(model), "feishu", "lark", feishu.app_id, feishu.app_secret, "")
        await setup(home, io)
        assert feishu.calls["token"] == [{"app_id": feishu.app_id, "app_secret": feishu.app_secret}]
        assert feishu.calls["bot_info"] == [None]
    config = load_config(home)
    assert config.feishu.enabled and config.feishu.domain == "lark"
    secrets = load_secrets(home)
    assert secrets["FEISHU_APP_ID"] == feishu.app_id
    assert secrets["FEISHU_APP_SECRET"] == feishu.app_secret
    assert io.prompts[-2][2]
    text = "\n".join(io.output)
    for expected in ("im.message.receive_v1", "card.action.trigger", "默认通过长连接接收事件和回调", "im:message:send_as_bot",
                     "pion-agent pairing approve feishu <配对码> --owner"):
        assert expected in text
    assert feishu.app_secret not in text + home.config_file.read_text()


@pytest.mark.parametrize(("language", "prompt", "label"), [
    ("en", "Which domain?", "Feishu"),
    ("zh", "选择域名", "飞书"),
])
async def test_setup_feishu_defaults_to_saved_choices(home, model, monkeypatch, language, prompt, label):
    monkeypatch.setattr(setup_cmd, "_feishu_sdk_installed", lambda: True)
    model.script(reply("hello"))
    async with FakeFeishu() as feishu:
        update_config(home, "channels.feishu.api_base", feishu.base_url)
        update_config(home, "channels.feishu.domain", "lark")
        update_config(home, "channels.feishu.enabled", True)
        io = ScriptedIO(language, *answers(model)[1:], "", "", feishu.app_id, feishu.app_secret, "")
        await setup(home, io)

    assert io.selections[-2][2] == "feishu"
    assert io.selections[-1] == (prompt, [("feishu", label), ("lark", "Lark")], "lark")
    assert load_config(home).feishu.domain == "lark"


async def _feishu_install_flow(home, model, monkeypatch, answer, result):
    monkeypatch.setattr(setup_cmd, "_feishu_sdk_installed", lambda: False)
    calls = []
    monkeypatch.setattr(setup_cmd, "_install_extra", lambda extra, **kwargs: calls.append(extra) or result)
    model.script(reply("你好"))
    async with FakeFeishu() as feishu:
        update_config(home, "channels.feishu.api_base", feishu.base_url)
        io = ScriptedIO(*answers(model), "feishu", "lark", feishu.app_id, feishu.app_secret, answer, "")
        await setup(home, io)
    return io, calls


async def test_setup_feishu_installs_sdk_on_request(home, model, monkeypatch):
    io, calls = await _feishu_install_flow(home, model, monkeypatch, "y", None)
    assert calls == ["feishu"]
    text = "\n".join(io.output)
    assert "飞书长连接组件已安装。" in text
    assert _INSTALL_HINT not in text


async def test_setup_feishu_declined_shows_hint(home, model, monkeypatch):
    io, calls = await _feishu_install_flow(home, model, monkeypatch, "n", None)
    assert calls == []
    assert "pip install 'pion-agent[feishu]'" in "\n".join(io.output)


async def test_setup_feishu_install_failure_shows_error_and_hint(home, model, monkeypatch):
    io, calls = await _feishu_install_flow(home, model, monkeypatch, "y", "安装失败（退出码 1）")
    assert calls == ["feishu"]
    text = "\n".join(io.output)
    assert "安装失败（退出码 1）" in text and _INSTALL_HINT in text
    assert load_config(home).feishu.enabled


async def test_setup_feishu_no_checkout_hint_shown_once(home, model, monkeypatch):
    monkeypatch.setattr(setup_cmd.selfupdate, "install_root", lambda: None)
    monkeypatch.setattr(setup_cmd, "_feishu_sdk_installed", lambda: False)
    model.script(reply("你好"))
    async with FakeFeishu() as feishu:
        update_config(home, "channels.feishu.api_base", feishu.base_url)
        io = ScriptedIO(*answers(model), "feishu", "lark", feishu.app_id, feishu.app_secret, "y", "")
        await setup(home, io)
    text = "\n".join(io.output)
    assert "当前不是从 Git 检出安装" in text
    assert text.count(_INSTALL_HINT) == 1


async def test_setup_feishu_sdk_present_no_prompt(home, model, monkeypatch):
    monkeypatch.setattr(setup_cmd, "_feishu_sdk_installed", lambda: True)
    monkeypatch.setattr(setup_cmd, "_install_extra", lambda extra, **kwargs: pytest.fail("不应安装"))
    model.script(reply("你好"))
    async with FakeFeishu() as feishu:
        update_config(home, "channels.feishu.api_base", feishu.base_url)
        io = ScriptedIO(*answers(model), "feishu", "lark", feishu.app_id, feishu.app_secret, "")
        await setup(home, io)
    assert not any("飞书长连接需要额外组件" in prompt for prompt, *_ in io.prompts)
    assert _INSTALL_HINT not in "\n".join(io.output)


def test_install_extra_without_checkout_returns_hint(monkeypatch):
    monkeypatch.setattr(setup_cmd.selfupdate, "install_root", lambda: None)
    assert setup_cmd._install_extra("feishu") == "当前不是从 Git 检出安装，无法自动安装组件。"


@pytest.mark.parametrize("outcome", ["ok", "fail", "timeout", "oserror"])
def test_install_extra_outcomes(monkeypatch, tmp_path, outcome):
    import subprocess
    monkeypatch.setattr(setup_cmd.selfupdate, "install_root", lambda: tmp_path)
    seen = []

    def fake_run(args, **kwargs):
        seen.append((args, kwargs))
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(args, 600)
        if outcome == "oserror":
            raise OSError("boom")
        return SimpleNamespace(returncode=0 if outcome == "ok" else 1, stdout="a\nb\nlast line")

    monkeypatch.setattr(setup_cmd.subprocess, "run", fake_run)
    result = setup_cmd._install_extra("feishu")
    args, kwargs = seen[0]
    assert args[1:] == ["-m", "pip", "install", "-e", f"{tmp_path}[feishu]"]
    assert kwargs["timeout"] == 600
    if outcome == "ok":
        assert result is None
    else:
        assert isinstance(result, str) and result
    if outcome == "fail":
        assert "退出码 1" in result and "last line" in result
    if outcome == "timeout":
        assert "超时" in result


async def test_setup_feishu_bad_secret_writes_nothing(home, model):
    model.script(reply("你好"))
    async with FakeFeishu() as feishu:
        update_config(home, "channels.feishu.api_base", feishu.base_url)
        set_secret(home, "FEISHU_APP_SECRET", "previous-secret")
        before, before_env = load_config(home).raw, home.env_file.read_bytes()
        io = ScriptedIO(*answers(model), "feishu", "", feishu.app_id, "bad-secret")
        await setup(home, io)
        assert feishu.calls["token"] == [{"app_id": feishu.app_id, "app_secret": "bad-secret"}]
        assert not feishu.calls["bot_info"]
    assert load_config(home).raw == {**before, "language": "zh"}
    assert home.env_file.read_bytes() == before_env
    assert "App ID" in "\n".join(io.output)
    assert "bad-secret" not in "\n".join(io.output)


async def test_setup_skip_channel(home, model):
    model.script(reply("你好"))
    io = ScriptedIO(*answers(model), "skip", "")
    await setup(home, io)
    assert io.selections[-1] == (
        "要连接哪个渠道？",
        [("pion", "Pion IM"), ("telegram", "Telegram"), ("feishu", "飞书/Lark"), ("skip", "先不连接")],
        "pion",
    )
    config = load_config(home)
    assert config.chat.model == "test-model"
    assert not any(channel.enabled for channel in (config.pion, config.telegram, config.feishu))
    assert not config.api.enabled
    assert "pion-agent chat" in io.output[-2]
    assert "pion-agent setup" in io.output[-2]
    assert "pion-agent run" not in "\n".join(io.output)
    assert home.env_file.read_text().splitlines() == ["TEST_PROVIDER_API_KEY=test-key-private"]
    assert "pairing approve" not in "\n".join(io.output)


class FakeInstaller:
    def __init__(self, error=None):
        self.error = error
        self.homes = []

    def __call__(self, home):
        self.homes.append(home)
        if self.error:
            raise self.error
        return SimpleNamespace(kind="launchd")


@pytest.fixture(autouse=True)
def fake_install_notes(monkeypatch):
    monkeypatch.setattr(service_cmd, "install_notes", lambda home, spec, **kwargs: ["日志：fake", "查看状态请运行 fake status"])


async def test_setup_offers_service_and_installs(home, model):
    model.script(reply("好"))
    installer = FakeInstaller()
    io = ScriptedIO(*answers(model), "skip", "y", "18765", "")
    await setup(home, io, install_service=installer)
    assert [h.profile for h in installer.homes] == [home.profile]
    assert ("要安装为后台服务、开机自动运行吗？", True, False) in io.prompts
    output = "\n".join(io.output)
    assert "后台服务已启动，现在可以去Pion IM或已连接的渠道里给机器人发消息。" in output
    assert "日志：fake" in output
    assert "下一步运行 pion-agent run" not in output


async def test_setup_service_declined_hints_run(home, model):
    model.script(reply("好"))
    installer = FakeInstaller()
    io = ScriptedIO(*answers(model), "skip", "y", "18765", "n")
    await setup(home, io, install_service=installer)
    assert installer.homes == []
    assert "下一步运行 pion-agent run。" in io.output


async def test_setup_service_failure_falls_back(home, model):
    model.script(reply("好"))
    installer = FakeInstaller(UserFacingError("请先停止前台运行的网关，再安装后台服务"))
    io = ScriptedIO(*answers(model), "skip", "y", "18765", "")
    await setup(home, io, install_service=installer)
    assert "后台服务没有安装：请先停止前台运行的网关，再安装后台服务" in io.output
    assert "下一步运行 pion-agent run。" in io.output


async def test_setup_no_channel_does_not_offer_service(home, model):
    model.script(reply("好"))
    installer = FakeInstaller()
    io = ScriptedIO(*answers(model), "skip", "")
    await setup(home, io, install_service=installer)
    assert installer.homes == []
    assert not any("要安装为后台服务" in prompt for prompt, _, _ in io.prompts)


@pytest.mark.parametrize("enable", [False, True])
async def test_setup_can_enable_api_entry(home, model, enable):
    model.script(reply("好"))
    choices = ("y", "18765") if enable else ("",)
    io = ScriptedIO(*answers(model), "skip", *choices)
    await setup(home, io)
    api = load_config(home).api
    assert ("是否启用 OpenAI 兼容入口", False, False) in io.prompts
    assert api.enabled is enable
    assert api.host == "127.0.0.1"
    assert api.port == (18765 if enable else 8642)
    if enable:
        assert io.output[-2] == "下一步运行 pion-agent run。"
    assert not any("监听地址" in prompt for prompt, _, _ in io.prompts)
    assert ("api-keys create" in "\n".join(io.output)) is enable
    assert ("channels.api.host" in "\n".join(io.output)) is enable
    assert not home.api_keys_file.exists()


@pytest.mark.parametrize(("answer", "enabled"), [("", True), ("n", False)])
async def test_setup_offers_local_transcription_when_installed(home, model, monkeypatch, answer, enabled):
    """装了 faster-whisper 时，向导提供本地转写并提前下载模型。"""
    from test_local_transcription import FakeWhisper

    from pion_agent import media_models
    from pion_agent.config import ModelRef

    module = type(sys)("faster_whisper")
    module.WhisperModel = FakeWhisper
    monkeypatch.setitem(sys.modules, "faster_whisper", module)
    monkeypatch.setattr(media_models, "_LOCAL_MODELS", {})
    FakeWhisper.created = []
    model.script(reply("你好"))
    io = ScriptedIO(*answers(model), "skip", answer, "")
    await setup(home, io)
    assert any("本地语音转写" in prompt for prompt, _, _ in io.prompts)
    expected = ModelRef(media_models.LOCAL_TRANSCRIPTION_PROVIDER, "small") if enabled else None
    assert load_config(home).transcription_model == expected
    assert len(FakeWhisper.created) == (1 if enabled else 0)


@pytest.mark.parametrize("can_read", [False, True])
async def test_setup_telegram_explains_group_privacy_mode(home, model, can_read):
    """向导按机器人实际的隐私模式说明群里怎么用。"""
    model.script(reply("你好"))
    async with FakeTelegram() as telegram:
        telegram.bot["can_read_all_group_messages"] = can_read
        update_config(home, "channels.telegram.api_base", telegram.api_base)
        io = ScriptedIO(*answers(model), "telegram", telegram.token, "")
        await setup(home, io)
    text = "\n".join(io.output)
    assert "/help@pion_test_bot" in text
    assert ("隐私模式" in text and "/setprivacy" in text) is not can_read


async def test_setup_language_persisted_and_preselected(home, model, monkeypatch):
    monkeypatch.setenv("PION_AGENT_LANG", "zh")
    model.script(reply("OK"), reply("OK"))
    await setup(home, ScriptedIO("en", *answers(model)[1:], "skip", ""))
    assert load_config(home).language == "en"
    io = ScriptedIO("", *answers(model)[1:], "skip", "")
    await setup(home, io)
    assert io.prompts[0][1] == "en"


@pytest.mark.parametrize(("env", "locale", "expected"), [
    ("en", "zh_CN.UTF-8", "en"),
    ("xx", "zh_CN.UTF-8", "zh"),
    (None, None, "en"),
])
async def test_setup_language_default_from_env(home, model, monkeypatch, env, locale, expected):
    for name in ("PION_AGENT_LANG", "LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(name, raising=False)
    if env is not None:
        monkeypatch.setenv("PION_AGENT_LANG", env)
    if locale is not None:
        monkeypatch.setenv("LANG", locale)
    model.script(reply("OK"))
    io = ScriptedIO("", *answers(model)[1:], "skip", "")
    await setup(home, io)
    assert io.prompts[0][1] == expected
    assert load_config(home).language == expected


async def test_setup_english_prompts(home, model, monkeypatch):
    monkeypatch.setenv("PION_AGENT_LANG", "en")
    model.script(http_error(401))
    io = ScriptedIO("en", *answers(model)[1:], "y", "skip", "")
    await setup(home, io)
    text = "\n".join([prompt for prompt, _, _ in io.prompts] + io.output)
    assert not re.search(r"[\u4e00-\u9fff]", text)
    assert "Save anyway?" in text
    assert "rejected the API key" in text
    assert load_config(home).language == "en"


async def test_setup_chinese_prompts_unchanged(home, model):
    model.script(reply("你好"))
    io = ScriptedIO(*answers(model), "skip", "")
    await setup(home, io)
    assert {"服务商名字", "模型密钥", "是否启用 OpenAI 兼容入口"} <= {
        prompt for prompt, _, _ in io.prompts
    }
    assert any("上下文窗口" in prompt for prompt, _, _ in io.prompts)


@pytest.mark.parametrize(("language", "message"), [("zh", "设置已结束"), ("en", "Setup finished")])
async def test_setup_language_survives_interrupt(home, monkeypatch, language, message):
    selections = iter([language, "custom"])
    monkeypatch.setattr(setup_cmd.prompts, "select", lambda *args, **kwargs: next(selections))

    def end_input(prompt):
        raise EOFError

    monkeypatch.setattr("builtins.input", end_input)
    runtime = build_runtime(home)
    try:
        with pytest.raises(UserFacingError, match=message):
            await setup_cmd.run(runtime)
    finally:
        runtime.store.close()
    assert load_config(home).language == language
    assert not home.env_file.exists()


async def test_setup_language_picker_uses_preselected_language(home, monkeypatch, capsys):
    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.setenv("PION_AGENT_LANG", "zh")
    monkeypatch.setattr(setup_cmd.prompts, "use_arrow_keys", lambda *args: False)

    def end_input(prompt):
        assert prompt == "请选择："
        raise EOFError

    monkeypatch.setattr("builtins.input", end_input)
    runtime = build_runtime(home)
    try:
        with pytest.raises(UserFacingError, match="设置已结束"):
            await setup_cmd.run(runtime)
    finally:
        runtime.store.close()
    assert load_config(home).language is None
    assert "选择语言" in capsys.readouterr().out


async def test_setup_picks_model_from_list(home, model):
    model.script_models({"data": [{"id": "first"}, {"id": "second"}]})
    model.script(reply("你好"))
    io = ScriptedIO(*answers(model)[:5], "second", "", "skip", "")
    await setup(home, io)
    assert load_config(home).chat.model == "second"
    assert model.requests[0]["model"] == "second"
    assert io.selections[2][1][:2] == [("first", "first"), ("second", "second")]


@pytest.mark.parametrize(("language", "expected"), [
    ("zh", "已自动取得上下文窗口：4096 tokens（来源：模型 API）"),
    ("en", "Context window: 4096 tokens (source: model API)"),
])
async def test_setup_window_from_api_shows_source_no_confirm(home, model, monkeypatch, language, expected):
    monkeypatch.setenv("PION_AGENT_LANG", language)
    model.script_models({"data": [{"id": "test-model", "context_length": 4096}]})
    model.script(reply("OK"))
    io = ScriptedIO(language, *answers(model)[1:6], "skip", "")
    await setup(home, io)
    assert expected in io.output
    assert not any("window" in prompt.lower() or "窗口" in prompt for prompt, _, _ in io.prompts)
    assert load_config(home).providers["test-provider"].models["test-model"].context_window == 4096


async def test_setup_window_from_table(home, model, monkeypatch):
    monkeypatch.setattr(model_catalog, "KNOWN_WINDOWS", {"test-model": 8192})
    model.script_models({"data": [{"id": "test-model"}]})
    model.script(reply("你好"))
    io = ScriptedIO(*answers(model)[:6], "skip", "")
    await setup(home, io)
    assert "已自动取得上下文窗口：8192 tokens（来源：内置表）" in io.output
    assert not any("窗口" in prompt for prompt, _, _ in io.prompts)
    assert load_config(home).providers["test-provider"].models["test-model"].context_window == 8192


@pytest.mark.parametrize(("responses", "expected", "yes_no_errors", "manual_errors", "falls_back"), [
    (("",), 128000, 0, 0, False),
    (("yes",), 128000, 0, 0, False),
    (("2048",), 2048, 0, 0, False),
    (("n", "3072"), 3072, 0, 0, False),
    (("abc", "0", "2048"), 2048, 2, 0, False),
    (("n", "abc", "0", "3072"), 3072, 0, 2, False),
    (("abc", "0", "-2"), 128000, 2, 0, True),
    (("abc", "n", "0", "-2"), 128000, 1, 1, True),
])
async def test_setup_window_default_requires_confirmation(
    home, model, responses, expected, yes_no_errors, manual_errors, falls_back,
):
    model.script_models({"data": [{"id": "test-model"}]})
    model.script(reply("你好"))
    io = ScriptedIO(*answers(model)[:6], *responses, "skip", "")
    await setup(home, io)
    assert load_config(home).providers["test-provider"].models["test-model"].context_window == expected
    assert io.output.count("上下文窗口必须是正整数") == manual_errors
    assert io.output.count("请输入 Y 或 N。") == yes_no_errors
    assert ("输入无效，保留上下文窗口 128000 tokens。" in io.output) is falls_back
    assert any("128000" in prompt and "[Y/n]" in prompt for prompt, _, _ in io.prompts)


@pytest.mark.parametrize(("language", "notice"), [
    ("zh", "正在获取模型列表……"),
    ("en", "Fetching model list…"),
])
async def test_setup_shows_localized_notice_before_fetching_models(home, model, monkeypatch, language, notice):
    model.script(reply("OK"))
    io = ScriptedIO(language, *answers(model)[1:6], "skip", "")

    async def fetch(base_url, api_key):
        assert io.output == [notice]
        return [model_catalog.ModelEntry("test-model", {"context_length": 4096})]

    monkeypatch.setattr(setup_cmd, "fetch_models", fetch)
    await setup(home, io)
    assert len(io.output) == 4
    assert io.output[0] == notice
    assert "4096" in io.output[1]


@pytest.mark.parametrize(("body", "status"), [(b"private", 401), ({"data": []}, 200), (b"private", 200)])
async def test_setup_model_list_failure_falls_back_to_manual(home, model, body, status):
    model.script_models(body, status=status)
    model.script(reply("你好"))
    io = ScriptedIO(*answers(model), "skip", "")
    await setup(home, io)
    assert ("模型名", None, False) in io.prompts
    assert len(io.selections) == 3
    assert "未能取得模型列表，请手动输入模型名。" in io.output
    assert "private" not in "\n".join(io.output)
    assert load_config(home).chat.model == "test-model"


async def test_setup_manual_entry_option_in_list(home, model):
    model.script_models({"data": [{"id": "listed"}]})
    model.script(reply("你好"))
    io = ScriptedIO(*answers(model)[:5], "__manual__", "unlisted", "", "skip", "")
    await setup(home, io)
    assert io.selections[2][1][-1] == ("__manual__", "手动输入模型名")
    assert ("模型名", None, False) in io.prompts
    assert load_config(home).chat.model == "unlisted"


async def test_setup_provider_step_shown_with_single_preset(home, model):
    model.script(reply("你好"))
    io = ScriptedIO(*answers(model), "skip", "")
    await setup(home, io)
    assert io.selections[1] == ("选择服务商", [("custom", "自定义（OpenAI 兼容）")], "custom")
