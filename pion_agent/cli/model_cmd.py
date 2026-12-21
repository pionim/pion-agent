import os
import re
import sys

from pion_agent.config import (
    Config,
    ModelRef,
    load_env_file,
    select_model,
    update_config,
)
from pion_agent.errors import UserFacingError
from pion_agent.media_models import (
    LOCAL_INSTALL_HINT,
    LOCAL_TRANSCRIPTION_PROVIDER,
    local_whisper_installed,
)
from pion_agent.paths import Home

_PURPOSES = {
    "auxiliary": ("auxiliary", "辅助"),
    "image": ("image_model", "图像"),
    "transcription": ("transcription_model", "语音转写"),
    "speech": ("speech_model", "语音合成"),
}


def register(commands) -> None:
    parser = commands.add_parser("model", help="查看或配置模型和服务商")
    actions = parser.add_subparsers(dest="action", title="操作")
    select = actions.add_parser("set", help="设置对话模型")
    select.add_argument("provider", metavar="服务商")
    select.add_argument("model", metavar="模型")
    fallback = actions.add_parser("fallback", help="设置或清除候补模型")
    fallback.add_argument("provider", nargs="?", metavar="服务商")
    fallback.add_argument("model", nargs="?", metavar="模型")
    fallback.add_argument("--clear", action="store_true", help="清除候补模型")
    use = actions.add_parser("use", help="设置或清除指定用途的模型")
    use.add_argument("purpose", choices=_PURPOSES, metavar="用途")
    use.add_argument("provider", nargs="?", metavar="服务商")
    use.add_argument("model", nargs="?", metavar="模型")
    use.add_argument("--clear", action="store_true", help="清除该用途的模型")
    add = actions.add_parser("add-provider", help="添加自定义服务商")
    add.add_argument("name", metavar="名字")
    add.add_argument("--base-url", required=True, metavar="地址")
    add.add_argument("--api-key-env", required=True, metavar="变量名")
    add.add_argument("--model", action="append", default=[], metavar="模型名")


def _label(ref: ModelRef | None) -> str:
    return "未配置" if ref is None else f"{ref.provider}/{ref.model}"


def _add_provider(args, home: Home, config: Config, out) -> None:
    if args.name in config.providers:
        raise UserFacingError(f"服务商已存在：{args.name}")
    if not args.name.strip() or not args.base_url.strip():
        raise UserFacingError("服务商名字和地址必须是非空字符串")
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", args.api_key_env) is None:
        raise UserFacingError("密钥的环境变量名必须以字母或下划线开头，且只能包含字母、数字和下划线")
    if any(not model.strip() for model in args.model):
        raise UserFacingError("模型名必须是非空字符串")
    providers = dict(config.raw.get("providers", {}))
    providers[args.name] = {
        "base_url": args.base_url,
        "api_key_env": args.api_key_env,
        "models": dict.fromkeys(args.model, None),
    }
    key_found = os.environ.get(args.api_key_env) or load_env_file(home).get(args.api_key_env)
    update_config(home, "providers", providers)
    if key_found:
        print(f"已找到密钥（变量 {args.api_key_env}）。", file=out)
    else:
        print(f"请把密钥写入 {home.env_file} 的 {args.api_key_env}。", file=out)


def _set_model(args, home: Home, out) -> None:
    if args.action == "use":
        target = args.purpose
        _, label = _PURPOSES[target]
    else:
        target, label = ("chat", "对话") if args.action == "set" else ("fallback", "候补")
    if args.action in ("fallback", "use"):
        if args.clear and args.provider is None and args.model is None:
            update_config(home, f"models.{target}", None)
            print(f"已清除{label}模型。", file=out)
            return
        if args.clear or args.provider is None or args.model is None:
            raise UserFacingError(f"请指定{label}模型的服务商和模型，或单独使用 --clear。")
    if not args.model.strip():
        raise UserFacingError("模型名必须是非空字符串")
    if target == "transcription" and args.provider == LOCAL_TRANSCRIPTION_PROVIDER:
        # 本地转写不经过服务商，首次转写时下载模型。
        update_config(home, "models.transcription",
                      {"provider": args.provider, "model": args.model})
        print(f"{label}模型已改为 {args.provider}/{args.model}，首次转写时下载模型。", file=out)
        if not local_whisper_installed():
            print(f"{LOCAL_INSTALL_HINT}。", file=out)
        return
    select_model(home, target, ModelRef(args.provider, args.model))
    print(f"{label}模型已改为 {args.provider}/{args.model}。", file=out)


def run(args, home: Home, config: Config, out=sys.stdout) -> int:
    if args.action is None:
        print(f"对话模型：{_label(config.chat)}", file=out)
        print(f"候补模型：{_label(config.fallback)}", file=out)
        for field, label in _PURPOSES.values():
            print(f"{label}模型：{_label(getattr(config, field))}", file=out)
        print("已配置的服务商", file=out)
        if not config.providers:
            print("（无）", file=out)
        for name, provider in config.providers.items():
            print(f"{name}：{'、'.join(provider.models) or '未声明模型'}", file=out)
    elif args.action == "add-provider":
        _add_provider(args, home, config, out)
    else:
        _set_model(args, home, out)
    return 0
