import asyncio
import importlib.util
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from getpass import getpass
from typing import TYPE_CHECKING, Protocol

from pion_agent import selfupdate, service
from pion_agent.apikeys import redact_secrets
from pion_agent.channels.feishu.client import FeishuClient
from pion_agent.channels.feishu.source import _INSTALL_HINT
from pion_agent.channels.pion.client import BotAPIError
from pion_agent.channels.pion.pairing import start_pairing, wait_for_token
from pion_agent.channels.telegram.channel import group_usage, privacy_warning
from pion_agent.channels.telegram.client import TelegramClient
from pion_agent.cli import service_cmd
from pion_agent.cli.doctor_cmd import probe_model
from pion_agent.cli.run_cmd import owner_hint
from pion_agent.config import (
    ApiChannelConfig,
    ModelInfo,
    ProviderConfig,
    ResolvedModel,
    load_config,
    set_secret,
    update_config,
)
from pion_agent.errors import UserFacingError
from pion_agent.llm import LLMError
from pion_agent.media_models import (
    LOCAL_TRANSCRIPTION_PROVIDER,
    MediaError,
    load_local_whisper,
    local_whisper_installed,
)
from pion_agent.paths import Home
from pion_agent.service import ServiceSpec

if TYPE_CHECKING:
    from pion_agent.cli.main import Runtime


ServiceInstaller = Callable[[Home], ServiceSpec]


class SetupIO(Protocol):
    def ask(self, prompt: str, *, default: str | None = None, secret: bool = False) -> str: ...

    def say(self, text: str) -> None: ...


class _TerminalIO:
    def ask(self, prompt: str, *, default: str | None = None, secret: bool = False) -> str:
        if default:
            prompt += " [已设置，回车保留]" if secret else f" [{default}]"
        read = getpass if secret else input
        return read(f"{prompt} ").strip() or default or ""

    def say(self, text: str) -> None:
        print(text, flush=True)


def register(commands) -> None:
    commands.add_parser("setup", help="配置模型并选择渠道")


def _required(io: SetupIO, prompt: str, *, default: str | None = None, secret=False) -> str:
    value = io.ask(prompt, default=default, secret=secret) or default
    if not value:
        raise UserFacingError(f"{prompt}不能为空")
    return value


async def _setup_model(
    runtime: "Runtime", io: SetupIO,
) -> tuple[ResolvedModel, dict] | None:
    config = runtime.config
    current = config.chat
    name = _required(io, "服务商名字", default=current.provider if current else None)
    previous = config.providers.get(name)
    base_url = _required(io, "模型 API 地址（base_url）",
                         default=previous.base_url if previous else None)
    key_name = re.sub(r"[^A-Z0-9]", "_", name.upper()) + "_API_KEY"
    if key_name[0].isdigit():
        key_name = "_" + key_name
    # 保留已有服务商的自定义密钥引用。
    if previous is not None:
        key_name = previous.api_key_env
    api_key = _required(io, "模型密钥", default=runtime.secrets.get(key_name), secret=True)
    model_name = _required(io, "模型名", default=current.model if current else None)
    models = previous.models.copy() if previous else {}
    metadata = models.get(model_name, ModelInfo())
    window = io.ask("上下文窗口", default=str(metadata.context_window))
    try:
        context_window = int(window or metadata.context_window)
        if context_window <= 0:
            raise ValueError
    except ValueError:
        raise UserFacingError("上下文窗口必须是正整数") from None

    info = ModelInfo(context_window, metadata.vision)
    models[model_name] = info
    resolved = ResolvedModel(ProviderConfig(name, base_url, key_name, models), model_name, info, api_key)
    try:
        await probe_model(resolved, "你好")
    except LLMError as error:
        io.say(error.user_message)
        if io.ask("仍然保存？(y/N)").strip().lower() not in ("y", "yes"):
            return None

    providers = config.raw.get("providers", {}).copy()
    provider = providers.get(name, {}).copy()
    model_settings = provider.get("models", {}).copy()
    settings = (model_settings.get(model_name) or {}).copy()
    settings["context_window"] = context_window
    model_settings[model_name] = settings
    provider.update(base_url=base_url, api_key_env=key_name, models=model_settings)
    providers[name] = provider
    return resolved, providers


def _save_model(runtime: "Runtime", model: ResolvedModel, providers: dict) -> None:
    set_secret(runtime.home, model.provider.api_key_env, model.api_key)
    update_config(runtime.home, "providers", providers)
    update_config(runtime.home, "models.chat", {
        "provider": model.provider.name, "model": model.model,
    })


async def _setup_pion(runtime: "Runtime", io: SetupIO) -> None:
    api_root = _required(io, "Pion IM API 地址", default=runtime.secrets.get("PION_API_ROOT"))
    try:
        start = await start_pairing(api_root, name="pion-agent")
        io.say(f"确认链接：{start.confirm_url}")
        io.say(f"配对码：{start.user_code}")
        token = await wait_for_token(api_root, start)
    except BotAPIError as error:
        # 此处尚未建立可信绑定，只显示经过客户端清理的错误类别或固定说明。
        reason = error.message if error.code == "NETWORK_ERROR" else "Pion IM拒绝或未完成配对"
        io.say(f"已跳过Pion IM连接：{reason}")
        return
    except UserFacingError as error:
        io.say(f"已跳过Pion IM连接：{error}")
        return

    home = runtime.home
    set_secret(home, "PION_API_ROOT", api_root)
    set_secret(home, "PION_BOT_TOKEN", token)
    update_config(home, "channels.pion.enabled", True)
    try:
        (home.platform_dir("pion") / "state.json").unlink(missing_ok=True)
    except OSError:
        raise UserFacingError("无法清除Pion IM旧收件进度，请检查主目录权限") from None
    io.say(owner_hint("pion"))


async def _setup_telegram(runtime: "Runtime", io: SetupIO) -> bool:
    token = _required(io, "Telegram 机器人 Token",
                      default=runtime.secrets.get("TELEGRAM_BOT_TOKEN"), secret=True)
    client = TelegramClient(token, api_base=runtime.config.telegram.api_base)
    try:
        bot = await client.get_me()
        username = bot.get("username") if isinstance(bot, dict) else None
        if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_]+", username):
            raise UserFacingError("Telegram 未返回有效的机器人用户名")
    except UserFacingError as error:
        io.say(f"Telegram 验证失败：{error}")
        return False
    finally:
        await client.aclose()

    set_secret(runtime.home, "TELEGRAM_BOT_TOKEN", token)
    update_config(runtime.home, "channels.telegram.enabled", True)
    io.say(f"在 Telegram 里给 @{username} 发一条消息取得配对码，然后执行 "
           "pion-agent pairing approve telegram <配对码> --owner")
    io.say(group_usage(bot))
    if warning := privacy_warning(bot):
        io.say(warning)
    return True


def _feishu_sdk_installed() -> bool:
    return importlib.util.find_spec("lark_oapi") is not None


def _install_extra(extra: str) -> str | None:
    """在程序检出里安装可选依赖；成功返回 None，否则返回错误文字，不抛异常。"""
    root = selfupdate.install_root()
    if root is None:
        return "当前不是从 Git 检出安装，无法自动安装组件。"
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
        reason = "操作超时"
    except OSError:
        return "安装失败，无法启动 Python 子进程"
    else:
        if result.returncode == 0:
            return None
        output = result.stdout or ""
        reason = f"退出码 {result.returncode}"
    tail = "\n".join(redact_secrets(output, ()).splitlines()[-20:])
    return f"安装失败（{reason}）" + (f"\n{tail}" if tail else "")


async def _offer_feishu_sdk(io: SetupIO) -> None:
    answer = io.ask("飞书长连接需要额外组件，现在安装吗？", default="是")
    if answer.strip().lower() in ("y", "yes", "是"):
        io.say("正在安装飞书长连接组件，可能需要几分钟……")
        error = await asyncio.to_thread(_install_extra, "feishu")
        if error is None:
            io.say("飞书长连接组件已安装。")
            return
        io.say(error)
    io.say(_INSTALL_HINT)


async def _setup_feishu(runtime: "Runtime", io: SetupIO) -> bool:
    config = runtime.config.feishu
    choice = io.ask("域名？1. 飞书 2. Lark", default=config.domain).strip().lower()
    domain = {"1": "feishu", "2": "lark", "feishu": "feishu", "lark": "lark"}.get(choice)
    if domain is None:
        raise UserFacingError("域名请选择飞书（1）或 Lark（2）")
    app_id = _required(io, "App ID", default=runtime.secrets.get("FEISHU_APP_ID"))
    app_secret = _required(io, "App Secret", default=runtime.secrets.get("FEISHU_APP_SECRET"),
                           secret=True)
    client = FeishuClient(app_id, app_secret, base_url=replace(config, domain=domain).base_url)
    try:
        await client.bot_info()
    except UserFacingError as error:
        io.say(f"飞书/Lark 验证失败：{error}")
        return False
    finally:
        await client.aclose()

    set_secret(runtime.home, "FEISHU_APP_ID", app_id)
    set_secret(runtime.home, "FEISHU_APP_SECRET", app_secret)
    update_config(runtime.home, "channels.feishu.domain", domain)
    update_config(runtime.home, "channels.feishu.enabled", True)
    io.say("在开放平台开启机器人，订阅接收消息事件 im.message.receive_v1，"
           "添加卡片回调 card.action.trigger，并发布应用。默认通过长连接接收事件和回调。")
    io.say("开通 im:message.p2p_msg:readonly、im:message.group_at_msg:readonly、"
           "im:message:send_as_bot；收发图片或文件还需 im:resource。")
    if config.mode == "ws" and not _feishu_sdk_installed():
        await _offer_feishu_sdk(io)
    io.say("在飞书/Lark 里给机器人发一条消息取得配对码，然后执行 "
           "pion-agent pairing approve feishu <配对码> --owner")
    return True


async def _setup_transcription(runtime: "Runtime", io: SetupIO) -> None:
    """装了 faster-whisper 且还没配转写时，提供本地转写并提前下载模型。"""
    if runtime.config.transcription_model is not None or not local_whisper_installed():
        return
    answer = io.ask("启用本地语音转写（faster-whisper small，首次约下载 500 MB）？", default="是")
    if answer.strip().lower() not in ("y", "yes", "是"):
        return
    io.say("正在下载并加载本地转写模型……")
    try:
        await asyncio.to_thread(load_local_whisper, runtime.home, "small")
    except MediaError as error:
        io.say(f"本地转写没有启用：{error}")
        return
    update_config(runtime.home, "models.transcription",
                  {"provider": LOCAL_TRANSCRIPTION_PROVIDER, "model": "small"})
    io.say("已启用本地语音转写。")


def _setup_api(runtime: "Runtime", io: SetupIO) -> None:
    if io.ask("是否启用 OpenAI 兼容入口", default="否").strip().lower() not in ("y", "yes", "是"):
        return
    port_text = _required(io, "OpenAI 兼容入口端口", default=str(runtime.config.api.port))
    try:
        port = int(port_text)
        if not 0 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise UserFacingError("OpenAI 兼容入口端口必须是 0 至 65535 之间的整数") from None

    settings = runtime.config.raw.get("channels", {}).get("api") or {}
    update_config(runtime.home, "channels.api", {
        **settings, "enabled": True, "host": ApiChannelConfig().host, "port": port,
    })
    io.say("请运行 pion-agent api-keys create <名字> 创建访问密钥。")


def _offer_service(runtime: "Runtime", io: SetupIO, install_service: ServiceInstaller | None) -> bool:
    if install_service is None:
        return False
    answer = io.ask("要安装为后台服务、开机自动运行吗？", default="是").strip().lower()
    if answer not in ("y", "yes", "是"):
        return False
    try:
        spec = install_service(runtime.home)
    except UserFacingError as error:
        io.say(f"后台服务没有安装：{error}")
        return False
    io.say("后台服务已启动，现在可以去Pion IM或已连接的渠道里给机器人发消息。")
    for line in service_cmd.install_notes(runtime.home, spec):
        io.say(line)
    return True


async def run_setup(
    runtime: "Runtime", io: SetupIO, *, install_service: ServiceInstaller | None = None,
) -> int:
    model = await _setup_model(runtime, io)
    choice = io.ask(
        "要连接哪个渠道？1. Pion IM（缺省） 2. Telegram 3. 飞书/Lark 4. 先不连接", default="1",
    ).strip().lower()
    if choice in ("2", "3"):
        connect = _setup_telegram if choice == "2" else _setup_feishu
        if not await connect(runtime, io):
            return 0
    elif choice not in ("1", "4", "y", "yes", "n", "no"):
        raise UserFacingError("请选择 1、2、3 或 4")

    if model is not None:
        _save_model(runtime, *model)
    if choice in ("1", "y", "yes"):
        await _setup_pion(runtime, io)
    await _setup_transcription(runtime, io)
    _setup_api(runtime, io)
    config = load_config(runtime.home)
    if any(channel.enabled for channel in (config.pion, config.telegram, config.feishu, config.api)):
        if not _offer_service(runtime, io, install_service):
            io.say("下一步运行 pion-agent run。")
    else:
        io.say("下一步运行 pion-agent chat 在本机对话。以后可再次运行 pion-agent setup 连接渠道。")
    io.say("配置图像与语音模型可用 pion-agent model use，没有转写服务时可用本地转写，参见 docs/media.md。")
    return 0


async def run(runtime: "Runtime") -> int:
    try:
        installer = None
        if service_cmd.platform in ("darwin", "linux"):
            installer = lambda home: service.install(
                home, runner=service_cmd._run_command, platform=service_cmd.platform)
        return await run_setup(runtime, _TerminalIO(), install_service=installer)
    except (EOFError, KeyboardInterrupt):
        raise UserFacingError("设置已结束") from None
