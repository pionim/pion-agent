import asyncio
import importlib.util
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import replace
from getpass import getpass
from typing import TYPE_CHECKING, Protocol

from pion_agent import selfupdate, service
from pion_agent.apikeys import redact_secrets
from pion_agent.channels.feishu.client import FeishuClient
from pion_agent.channels.pion.client import BotAPIError
from pion_agent.channels.pion.pairing import start_pairing, wait_for_token
from pion_agent.channels.telegram.channel import group_usage, privacy_warning
from pion_agent.channels.telegram.client import TelegramClient
from pion_agent.cli import prompts, service_cmd
from pion_agent.cli.doctor_cmd import probe_model
from pion_agent.cli.prompts import Option
from pion_agent.cli.run_cmd import owner_hint
from pion_agent.config import (
    ApiChannelConfig,
    ModelInfo,
    ProviderConfig,
    ResolvedModel,
    load_config,
    modify_config,
    set_secret,
    update_config,
)
from pion_agent.errors import UserFacingError
from pion_agent.i18n import Lang, localize_error, resolve_language, t
from pion_agent.llm import LLMError
from pion_agent.media_models import (
    LOCAL_TRANSCRIPTION_PROVIDER,
    MediaError,
    load_local_whisper,
    local_whisper_installed,
)
from pion_agent.model_catalog import ModelEntry, fetch_models, resolve_context_window
from pion_agent.paths import Home
from pion_agent.providers import get_preset, preset_options
from pion_agent.service import ServiceSpec

if TYPE_CHECKING:
    from pion_agent.cli.main import Runtime


ServiceInstaller = Callable[[Home], ServiceSpec]
_MANUAL_MODEL = "__manual__"


class SetupIO(Protocol):
    lang: Lang

    def ask(self, prompt: str, *, default: str | None = None, secret: bool = False) -> str: ...

    def confirm(self, prompt: str, *, default: bool) -> bool: ...

    def select(self, prompt: str, options: Sequence[Option], *, default: str | None = None) -> str: ...

    def say(self, text: str) -> None: ...


class _TerminalIO:
    lang: Lang = "zh"

    def ask(self, prompt: str, *, default: str | None = None, secret: bool = False) -> str:
        if default:
            prompt += t(self.lang, "setup.secret_default") if secret else f" [{default}]"
        read = getpass if secret else input
        return read(f"{prompt} ").strip() or default or ""

    def confirm(self, prompt: str, *, default: bool) -> bool:
        return prompts.confirm(prompt, default, read=input, say=self.say, lang=self.lang)

    def select(self, prompt: str, options: Sequence[Option], *, default: str | None = None) -> str:
        return prompts.select(prompt, options, default=default, lang=self.lang)

    def say(self, text: str) -> None:
        print(text, flush=True)


def register(commands, *, lang: Lang = "zh") -> None:
    commands.add_parser("setup", help=t(lang, "setup.help"))


def _required(io: SetupIO, prompt: str, *, default: str | None = None, secret=False) -> str:
    value = io.ask(prompt, default=default, secret=secret) or default
    if not value:
        raise UserFacingError(t(io.lang, "setup.required", prompt=prompt))
    return value


def _choose_model(
    io: SetupIO, lang: Lang, entries: list[ModelEntry], default: str | None,
) -> tuple[str, ModelEntry | None]:
    by_id = {entry.id: entry for entry in entries}
    if entries:
        options = [(model_id, model_id) for model_id in by_id if model_id != _MANUAL_MODEL]
        if default and default not in by_id and default != _MANUAL_MODEL:
            options.insert(0, (default, default))
        options.append((_MANUAL_MODEL, t(lang, "setup.model_manual")))
        selection = io.select(t(lang, "setup.model_select"), options, default=default)
        if selection != _MANUAL_MODEL:
            return selection, by_id.get(selection)
    else:
        io.say(t(lang, "setup.model_list_unavailable"))
    name = _required(io, t(lang, "setup.model_name"), default=default)
    return name, by_id.get(name)


def _choose_context_window(
    io: SetupIO, lang: Lang, model_name: str, entry: ModelEntry | None, saved: ModelInfo | None,
) -> int:
    window = resolve_context_window(model_name, entry)
    if window.source != "default":
        source = t(lang, f"setup.window_source_{window.source}")
        io.say(t(lang, "setup.window_resolved", value=window.value, source=source))
        return window.value

    value = saved.context_window if saved is not None else window.value
    source = t(lang, "setup.window_source_saved" if saved is not None else "setup.window_source_default")
    prompt = t(lang, "setup.window_confirm", value=value, source=source, choice=prompts.format_choice(True))
    manual = False
    invalid = 0
    while invalid < 3:
        answer = io.ask(prompt)
        if not manual:
            confirmed = prompts.parse_yes_no(answer, True)
            if confirmed is True:
                return value
            if confirmed is False:
                manual = True
                prompt = t(lang, "setup.context_window")
                continue
        try:
            number = int(answer)
        except ValueError:
            number = 0
        if number > 0:
            return number
        invalid += 1
        if invalid < 3:
            io.say(t(lang, "setup.invalid_window" if manual else "prompts.invalid_yes_no"))
    io.say(t(lang, "setup.window_fallback", value=value))
    return value


async def _setup_model(
    runtime: "Runtime", io: SetupIO, lang: Lang,
) -> ResolvedModel | None:
    config = runtime.config
    current = config.chat
    current_provider = config.providers.get(current.provider) if current else None
    options = preset_options(lang)
    default_preset = "custom"
    if current_provider is not None:
        for preset_id, _ in options:
            preset_url = get_preset(preset_id).base_url
            if preset_url and preset_url.rstrip("/") == current_provider.base_url.rstrip("/"):
                default_preset = preset_id
                break
    preset = get_preset(io.select(t(lang, "setup.provider_select"), options, default=default_preset))
    if preset.id == "custom":
        name = _required(io, t(lang, "setup.provider_name"), default=current.provider if current else None)
    else:
        name = current.provider if current and preset.id == default_preset else preset.default_name or preset.id
    previous = config.providers.get(name)
    base_url = _required(io, t(lang, "setup.base_url"),
                         default=previous.base_url if previous else preset.base_url or None)
    # 保留已有服务商的自定义密钥引用。
    key_name = previous.api_key_env if previous else preset.api_key_env
    if not key_name:
        key_name = re.sub(r"[^A-Z0-9]", "_", name.upper()) + "_API_KEY"
        if key_name[0].isdigit():
            key_name = "_" + key_name
    api_key = _required(io, t(lang, "setup.model_key"), default=runtime.secrets.get(key_name), secret=True)
    entries = []
    if preset.fetch_models:
        io.say(t(lang, "setup.model_list_fetching"))
        entries = await fetch_models(base_url, api_key)
    default_model = current.model if current and current.provider == name else None
    model_name, entry = _choose_model(io, lang, entries, default_model)
    models = previous.models.copy() if previous else {}
    metadata = models.get(model_name)
    context_window = _choose_context_window(io, lang, model_name, entry, metadata)
    info = ModelInfo(context_window, metadata.vision if metadata else False)
    models[model_name] = info
    resolved = ResolvedModel(ProviderConfig(name, base_url, key_name, models), model_name, info, api_key)
    try:
        await probe_model(resolved, t(lang, "setup.probe_message"))
    except LLMError as error:
        io.say(localize_error(lang, error))
        if not io.confirm(t(lang, "setup.save_anyway"), default=False):
            return None

    return resolved


def _save_model(runtime: "Runtime", model: ResolvedModel) -> None:
    name = model.provider.name

    def save_provider(current):
        providers = dict(current or {})
        provider = dict(providers.get(name, {}))
        models = dict(provider.get("models", {}))
        settings = dict(models.get(model.model) or {})
        settings["context_window"] = model.info.context_window
        models[model.model] = settings
        provider.update(base_url=model.provider.base_url, api_key_env=model.provider.api_key_env, models=models)
        providers[name] = provider
        return providers

    set_secret(runtime.home, model.provider.api_key_env, model.api_key)
    modify_config(runtime.home, "providers", save_provider)
    update_config(runtime.home, "models.chat", {
        "provider": model.provider.name, "model": model.model,
    })


async def _setup_pion(runtime: "Runtime", io: SetupIO, lang: Lang) -> None:
    api_root = _required(io, t(lang, "setup.pion_url"), default=runtime.secrets.get("PION_API_ROOT"))
    try:
        start = await start_pairing(api_root, name="pion-agent")
        io.say(t(lang, "setup.pion_confirm_url", url=start.confirm_url))
        io.say(t(lang, "setup.pion_pair_code", code=start.user_code))
        token = await wait_for_token(api_root, start)
    except BotAPIError as error:
        # 此处尚未建立可信绑定，只显示经过客户端清理的错误类别或固定说明。
        reason = (localize_error(lang, error.message) if error.code == "NETWORK_ERROR"
                  else t(lang, "setup.pion_pair_failed"))
        io.say(t(lang, "setup.pion_skipped", reason=reason))
        return
    except UserFacingError as error:
        io.say(t(lang, "setup.pion_skipped", reason=localize_error(lang, error)))
        return

    home = runtime.home
    set_secret(home, "PION_API_ROOT", api_root)
    set_secret(home, "PION_BOT_TOKEN", token)
    update_config(home, "channels.pion.enabled", True)
    try:
        (home.platform_dir("pion") / "state.json").unlink(missing_ok=True)
    except OSError:
        raise UserFacingError(t(lang, "setup.pion_clear_failed")) from None
    io.say(owner_hint("pion", lang=lang))


async def _setup_telegram(runtime: "Runtime", io: SetupIO, lang: Lang) -> bool:
    token = _required(io, t(lang, "setup.telegram_token"),
                      default=runtime.secrets.get("TELEGRAM_BOT_TOKEN"), secret=True)
    client = TelegramClient(token, api_base=runtime.config.telegram.api_base)
    try:
        bot = await client.get_me()
        username = bot.get("username") if isinstance(bot, dict) else None
        if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_]+", username):
            raise UserFacingError(t(lang, "setup.telegram_invalid_name"))
    except UserFacingError as error:
        io.say(t(lang, "setup.telegram_failed", reason=localize_error(lang, error)))
        return False
    finally:
        await client.aclose()

    set_secret(runtime.home, "TELEGRAM_BOT_TOKEN", token)
    update_config(runtime.home, "channels.telegram.enabled", True)
    io.say(t(lang, "setup.telegram_pair", name=username))
    io.say(group_usage(bot, lang=lang))
    if warning := privacy_warning(bot, lang=lang):
        io.say(warning)
    return True


def _feishu_sdk_installed() -> bool:
    return importlib.util.find_spec("lark_oapi") is not None


def _install_extra(extra: str, *, lang: Lang = "zh") -> str | None:
    """在程序检出里安装可选依赖；成功返回 None，否则返回错误文字，不抛异常。"""
    root = selfupdate.install_root()
    if root is None:
        return t(lang, "setup.install_no_checkout")
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-e", f"{root}[{extra}]"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", errors="replace", timeout=600, check=False,
        )
    except subprocess.TimeoutExpired as error:
        output = error.output or ""
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        reason = t(lang, "setup.install_timeout")
    except OSError:
        return t(lang, "setup.install_spawn_failed")
    else:
        if result.returncode == 0:
            return None
        output = result.stdout or ""
        reason = t(lang, "setup.install_exit_code", code=result.returncode)
    tail = "\n".join(redact_secrets(output, ()).splitlines()[-20:])
    return t(lang, "setup.install_failed", reason=reason) + (f"\n{tail}" if tail else "")


async def _offer_feishu_sdk(io: SetupIO, lang: Lang) -> None:
    if io.confirm(t(lang, "setup.feishu_install_confirm"), default=True):
        io.say(t(lang, "setup.feishu_installing"))
        error = await asyncio.to_thread(_install_extra, "feishu", lang=lang)
        if error is None:
            io.say(t(lang, "setup.feishu_installed"))
            return
        io.say(error)
    io.say(t(lang, "setup.feishu_install_hint"))


async def _setup_feishu(runtime: "Runtime", io: SetupIO, lang: Lang) -> bool:
    config = runtime.config.feishu
    domain = io.select(
        t(lang, "setup.feishu_domain"),
        [("feishu", t(lang, "setup.feishu_domain_feishu")), ("lark", "Lark")],
        default=config.domain,
    )
    app_id = _required(io, t(lang, "setup.app_id"), default=runtime.secrets.get("FEISHU_APP_ID"))
    app_secret = _required(io, t(lang, "setup.app_secret"), default=runtime.secrets.get("FEISHU_APP_SECRET"),
                           secret=True)
    client = FeishuClient(app_id, app_secret, base_url=replace(config, domain=domain).base_url)
    try:
        await client.bot_info()
    except UserFacingError as error:
        io.say(t(lang, "setup.feishu_failed", reason=localize_error(lang, error)))
        return False
    finally:
        await client.aclose()

    set_secret(runtime.home, "FEISHU_APP_ID", app_id)
    set_secret(runtime.home, "FEISHU_APP_SECRET", app_secret)
    update_config(runtime.home, "channels.feishu.domain", domain)
    update_config(runtime.home, "channels.feishu.enabled", True)
    io.say(t(lang, "setup.feishu_events"))
    io.say(t(lang, "setup.feishu_scopes"))
    if config.mode == "ws" and not _feishu_sdk_installed():
        await _offer_feishu_sdk(io, lang)
    io.say(t(lang, "setup.feishu_pair"))
    return True


async def _setup_transcription(runtime: "Runtime", io: SetupIO, lang: Lang) -> None:
    """装了 faster-whisper 且还没配转写时，提供本地转写并提前下载模型。"""
    if runtime.config.transcription_model is not None or not local_whisper_installed():
        return
    if not io.confirm(t(lang, "setup.transcribe_confirm"), default=True):
        return
    io.say(t(lang, "setup.transcribe_downloading"))
    try:
        await asyncio.to_thread(load_local_whisper, runtime.home, "small")
    except MediaError as error:
        io.say(t(lang, "setup.transcribe_failed", reason=localize_error(lang, error)))
        return
    default = {"provider": LOCAL_TRANSCRIPTION_PROVIDER, "model": "small"}
    saved = modify_config(
        runtime.home, "models.transcription", lambda current: default if current is None else current,
    )
    if saved is default:
        io.say(t(lang, "setup.transcribe_enabled"))


def _setup_api(runtime: "Runtime", io: SetupIO, lang: Lang) -> None:
    if not io.confirm(t(lang, "setup.api_confirm"), default=False):
        return
    port_text = _required(io, t(lang, "setup.api_port"), default=str(runtime.config.api.port))
    try:
        port = int(port_text)
        if not 0 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise UserFacingError(t(lang, "setup.api_invalid_port")) from None

    modify_config(runtime.home, "channels.api", lambda settings: {
        **(settings or {}), "enabled": True, "host": ApiChannelConfig().host, "port": port,
    })
    io.say(t(lang, "setup.api_key_hint"))


def _offer_service(runtime: "Runtime", io: SetupIO, lang: Lang, install_service: ServiceInstaller | None) -> bool:
    if install_service is None:
        return False
    if not io.confirm(t(lang, "setup.service_confirm"), default=True):
        return False
    try:
        spec = install_service(runtime.home)
    except UserFacingError as error:
        io.say(t(lang, "setup.service_failed", reason=localize_error(lang, error)))
        return False
    io.say(t(lang, "setup.service_started"))
    for line in service_cmd.install_notes(runtime.home, spec, lang=lang):
        io.say(line)
    return True


async def _setup_language(runtime: "Runtime", io: SetupIO) -> Lang:
    default = resolve_language(runtime.config.language)
    previous = io.lang
    io.lang = default
    try:
        choice = io.select(t(default, "setup.language"), [("en", "English"), ("zh", "中文")], default=default)
    finally:
        io.lang = previous
    if choice not in ("en", "zh"):
        raise UserFacingError(t(default, "setup.language_invalid"))
    lang: Lang = "en" if choice == "en" else "zh"
    io.lang = lang
    update_config(runtime.home, "language", lang)
    return lang


async def run_setup(
    runtime: "Runtime", io: SetupIO, *, install_service: ServiceInstaller | None = None,
) -> int:
    lang = await _setup_language(runtime, io)
    model = await _setup_model(runtime, io, lang)
    configured_channels = (
        ("pion", runtime.config.pion),
        ("telegram", runtime.config.telegram),
        ("feishu", runtime.config.feishu),
    )
    default_channel = next((name for name, config in configured_channels if config.enabled), "pion")
    choice = io.select(
        t(lang, "setup.channel"),
        [("pion", "Pion IM"), ("telegram", "Telegram"),
         ("feishu", t(lang, "setup.channel_feishu")), ("skip", t(lang, "setup.channel_skip"))],
        default=default_channel,
    )
    if choice in ("telegram", "feishu"):
        connect = _setup_telegram if choice == "telegram" else _setup_feishu
        if not await connect(runtime, io, lang):
            return 0

    if model is not None:
        _save_model(runtime, model)
    if choice == "pion":
        await _setup_pion(runtime, io, lang)
    await _setup_transcription(runtime, io, lang)
    _setup_api(runtime, io, lang)
    config = load_config(runtime.home)
    if any(channel.enabled for channel in (config.pion, config.telegram, config.feishu, config.api)):
        if not _offer_service(runtime, io, lang, install_service):
            io.say(t(lang, "setup.next_run"))
    else:
        io.say(t(lang, "setup.next_chat"))
    io.say(t(lang, "setup.media_hint"))
    return 0


async def run(runtime: "Runtime") -> int:
    io = _TerminalIO()
    io.lang = resolve_language(runtime.config.language)
    try:
        installer = None
        if service_cmd.platform in ("darwin", "linux"):
            installer = lambda home: service.install(
                home, runner=service_cmd._run_command, platform=service_cmd.platform)
        return await run_setup(runtime, io, install_service=installer)
    except (EOFError, KeyboardInterrupt):
        raise UserFacingError(t(io.lang, "setup.finished")) from None
    except UserFacingError as error:
        message = localize_error(io.lang, error)
        if message != str(error):
            raise UserFacingError(message) from None
        raise
