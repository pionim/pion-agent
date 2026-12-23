import os
import re
import sys

from pion_agent.config import (
    Config,
    ModelRef,
    load_env_file,
    modify_config,
    select_model,
    update_config,
)
from pion_agent.errors import UserFacingError
from pion_agent.i18n import Lang, resolve_language, t
from pion_agent.media_models import (
    LOCAL_INSTALL_HINT,
    LOCAL_TRANSCRIPTION_PROVIDER,
    local_whisper_installed,
)
from pion_agent.paths import Home

_PURPOSES = {
    "auxiliary": ("auxiliary", "model.purpose_auxiliary"),
    "image": ("image_model", "model.purpose_image"),
    "transcription": ("transcription_model", "model.purpose_transcription"),
    "speech": ("speech_model", "model.purpose_speech"),
}


def register(commands, *, lang: Lang = "zh") -> None:
    parser = commands.add_parser("model", help=t(lang, "cli.model"))
    actions = parser.add_subparsers(dest="action", title=t(lang, 'model.actions'))
    select = actions.add_parser("set", help=t(lang, 'model.set'))
    select.add_argument("provider", metavar=t(lang, 'model.provider'))
    select.add_argument("model", metavar=t(lang, 'model.model'))
    fallback = actions.add_parser("fallback", help=t(lang, 'model.fallback'))
    fallback.add_argument("provider", nargs="?", metavar=t(lang, 'model.provider'))
    fallback.add_argument("model", nargs="?", metavar=t(lang, 'model.model'))
    fallback.add_argument("--clear", action="store_true", help=t(lang, 'model.clear_fallback'))
    use = actions.add_parser("use", help=t(lang, 'model.use'))
    use.add_argument("purpose", choices=_PURPOSES, metavar=t(lang, 'model.purpose'))
    use.add_argument("provider", nargs="?", metavar=t(lang, 'model.provider'))
    use.add_argument("model", nargs="?", metavar=t(lang, 'model.model'))
    use.add_argument("--clear", action="store_true", help=t(lang, 'model.clear_purpose'))
    add = actions.add_parser("add-provider", help=t(lang, 'model.add_provider'))
    add.add_argument("name", metavar=t(lang, 'model.name'))
    add.add_argument("--base-url", required=True, metavar=t(lang, 'model.url'))
    add.add_argument("--api-key-env", required=True, metavar=t(lang, 'model.variable'))
    add.add_argument("--model", action="append", default=[], metavar=t(lang, 'model.model_name'))


def _label(ref: ModelRef | None, lang: Lang) -> str:
    return t(lang, 'model.unconfigured') if ref is None else f"{ref.provider}/{ref.model}"


def _add_provider(args, home: Home, config: Config, out) -> None:
    lang = resolve_language(config.language)
    if not args.name.strip() or not args.base_url.strip():
        raise UserFacingError(t(lang, 'model.provider_required'))
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", args.api_key_env) is None:
        raise UserFacingError(t(lang, 'model.key_var_invalid'))
    if any(not model.strip() for model in args.model):
        raise UserFacingError(t(lang, 'model.model_required'))
    provider = {
        "base_url": args.base_url,
        "api_key_env": args.api_key_env,
        "models": dict.fromkeys(args.model, None),
    }
    key_found = os.environ.get(args.api_key_env) or load_env_file(home).get(args.api_key_env)
    def add_provider(current):
        providers = current or {}
        if args.name in providers:
            raise UserFacingError(t(lang, "model.exists", name=args.name))
        return {**providers, args.name: provider}

    modify_config(home, "providers", add_provider)
    if key_found:
        print(t(lang, 'model.key_found', variable=args.api_key_env), file=out)
    else:
        print(t(lang, 'model.key_hint', file=home.env_file, variable=args.api_key_env), file=out)


def _set_model(args, home: Home, out, lang: Lang) -> None:
    if args.action == "use":
        target = args.purpose
        _, label_key = _PURPOSES[target]
        label = t(lang, label_key)
    else:
        target, label = ("chat", t(lang, 'model.chat')) if args.action == "set" else ("fallback", t(lang, 'model.fallback_label'))
    if args.action in ("fallback", "use"):
        if args.clear and args.provider is None and args.model is None:
            update_config(home, f"models.{target}", None)
            print(t(lang, 'model.cleared', purpose=label), file=out)
            return
        if args.clear or args.provider is None or args.model is None:
            raise UserFacingError(t(lang, 'model.incomplete', purpose=label))
    if not args.model.strip():
        raise UserFacingError(t(lang, 'model.model_required'))
    if target == "transcription" and args.provider == LOCAL_TRANSCRIPTION_PROVIDER:
        # 本地转写不经过服务商，首次转写时下载模型。
        update_config(home, "models.transcription",
                      {"provider": args.provider, "model": args.model})
        print(t(lang, 'model.local_changed', purpose=label, provider=args.provider, model=args.model), file=out)
        if not local_whisper_installed():
            print(f"{LOCAL_INSTALL_HINT}。", file=out)
        return
    select_model(home, target, ModelRef(args.provider, args.model))
    print(t(lang, 'model.changed', purpose=label, provider=args.provider, model=args.model), file=out)


def run(args, home: Home, config: Config, out=sys.stdout) -> int:
    lang = resolve_language(config.language)
    if args.action is None:
        print(t(lang, 'model.chat_model', model=_label(config.chat, lang)), file=out)
        print(t(lang, 'model.fallback_model', model=_label(config.fallback, lang)), file=out)
        for field, label in _PURPOSES.values():
            print(t(lang, 'model.purpose_model', purpose=t(lang, label), model=_label(getattr(config, field), lang)), file=out)
        print(t(lang, 'model.providers'), file=out)
        if not config.providers:
            print(t(lang, 'model.none'), file=out)
        for name, provider in config.providers.items():
            print(f"{name}：{'、'.join(provider.models) or t(lang, 'model.no_provider_models')}", file=out)
    elif args.action == "add-provider":
        _add_provider(args, home, config, out)
    else:
        _set_model(args, home, out, lang)
    return 0
