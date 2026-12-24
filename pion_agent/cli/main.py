import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any, TextIO

import httpx

from pion_agent import __version__
from pion_agent.agent import Agent
from pion_agent.approval import ApprovalManager
from pion_agent.browser import BrowserManager
from pion_agent.channels.base import Channel
from pion_agent.channels.registry import plugin_channel_names, retain_plugin_channels
from pion_agent.cli import (
    apikeys_cmd,
    chat_cmd,
    cron_cmd,
    doctor_cmd,
    kanban_cmd,
    kanban_worker_cmd,
    mcp_cmd,
    model_cmd,
    owner_cmd,
    pairing_cmd,
    plugins_cmd,
    profile_cmd,
    run_cmd,
    service_cmd,
    setup_cmd,
    skill_grants,
    skills_cmd,
    toolsets_cmd,
    update_cmd,
)
from pion_agent.config import (
    Config,
    load_config,
    load_secrets,
    plugin_secret_names,
    profile_language,
    redaction_values,
    resolve_chat_models,
    resolve_model,
)
from pion_agent.console.channel import ConsoleChannel
from pion_agent.console.transport import notify_reload
from pion_agent.cron.jobs import JobStore
from pion_agent.cron.scheduler import Scheduler
from pion_agent.errors import UserFacingError
from pion_agent.gateway import CommandTable, Gateway
from pion_agent.hooks import HookBus
from pion_agent.i18n import Lang, localize_error, resolve_language, t
from pion_agent.identity import Identity
from pion_agent.llm import ChatModel
from pion_agent.lock import gateway_pid
from pion_agent.mcp.config import _VARIABLE
from pion_agent.mcp.manager import McpManager
from pion_agent.memory import MemoryStore
from pion_agent.paths import Home, resolve_home
from pion_agent.prompts_io import Prompter
from pion_agent.skills import SkillLibrary
from pion_agent.store import Store
from pion_agent.tools import build_registry
from pion_agent.tools.registry import ToolRegistry
from pion_agent.tools.terminal import ProcessTable

if TYPE_CHECKING:
    from pion_agent.plugins.loader import LoadResult


@dataclass
class Runtime:
    home: Home
    config: Config
    secrets: dict[str, str] = field(repr=False)
    store: Store
    identity: Identity
    model: ChatModel | None
    agent: Agent | None
    registry: ToolRegistry
    processes: ProcessTable
    _services: dict[str, Any] = field(repr=False)

    summarizer: ChatModel | None = None
    plugins: list["LoadResult"] = field(default_factory=list)
    mcp: McpManager | None = field(default=None, init=False)
    _mcp_secrets: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    _retiring: set[asyncio.Task[None]] = field(default_factory=set, init=False, repr=False)

    async def start_services(self) -> None:
        if self.mcp is None:
            self._mcp_secrets = self.secrets.copy()
            self.mcp = McpManager(
                self.home, self.registry, secrets=self._mcp_secrets,
                child_env=lambda: mcp_cmd.child_environment(
                    self.home, self.config, self.secrets, self._services,
                ),
            )
            await self.mcp.apply(self.config.mcp_servers)
            self._services["mcp"] = self.mcp

    @property
    def console_secrets(self) -> tuple[str, ...]:
        return tuple(redaction_values(
            self.home, self.config, self.secrets, plugin_env=self._services.get("plugin_env"),
        ))

    async def aclose(self) -> None:
        models = (self.model, self.summarizer)
        try:
            if self.agent is not None:
                self.agent.stop_preparing()
                await self.agent.when_models_idle()
            await asyncio.gather(
                *self._retiring, *(model.aclose() for model in models if model is not None),
                *([self.mcp.close()] if self.mcp is not None else []),
            )
            self.mcp = None
            self._services.pop("mcp", None)
        finally:
            await self._services["browser"].close_all()

    async def _retire_models(
        self, idle: Awaitable[bool], models: tuple[ChatModel | None, ...],
    ) -> None:
        await idle
        results = await asyncio.gather(
            *(model.aclose() for model in models if model is not None), return_exceptions=True,
        )
        if any(isinstance(result, BaseException) for result in results):
            logging.getLogger(__name__).warning("无法关闭旧模型客户端")

    async def reload(self) -> None:
        config = load_config(self.home)
        secrets = load_secrets(self.home)
        resolved = resolve_chat_models(config, secrets)
        auxiliary = (
            resolve_model(config, secrets, config.auxiliary)
            if config.auxiliary is not None else None
        )
        model = None
        try:
            for entry in (*resolved, *([auxiliary] if auxiliary is not None else [])):
                url = httpx.URL(entry.provider.base_url)
                if url.scheme not in {"http", "https"} or not url.host:
                    raise ValueError("模型地址需要 HTTP 或 HTTPS 主机")
            model = ChatModel(resolved)
            summarizer = ChatModel([auxiliary]) if auxiliary is not None else None
        except (ValueError, httpx.InvalidURL):
            if model is not None:
                await asyncio.gather(model.aclose(), return_exceptions=True)
            raise UserFacingError("无法创建模型客户端，请检查服务商地址") from None

        # 发布新配置的过程不让出事件循环，调用方会看到完整的一份配置。
        plugin_env = self._services.get("plugin_env", set()) | plugin_secret_names(self.home, config)
        self._services["hooks"]._configure(
            config.hooks_timeout, redaction_values(self.home, config, secrets, plugin_env=plugin_env),
        )
        self._services.update(
            plugin_env=plugin_env,
            memory=MemoryStore(
                self.home, memory_char_limit=config.memory_char_limit,
                user_char_limit=config.user_char_limit,
            ),
            skills=SkillLibrary(
                self.home.skills_dir, env=os.environ | secrets,
                toolsets=self.registry.toolsets(),
            ),
        )
        if self.agent is None:
            self.agent = Agent(
                self.home, config, self.store, model, registry=self.registry, secrets=secrets,
                services=self._services, summarizer=summarizer,
            )
            self._services["agent"] = self.agent
        else:
            idle = self.agent.when_models_idle()
            self.agent.reconfigure(config, secrets, model, summarizer)
            task = asyncio.create_task(self._retire_models(idle, (self.model, self.summarizer)))
            self._retiring.add(task)
            task.add_done_callback(self._retiring.discard)
        gateway = self._services.get("gateway")
        if gateway is not None:
            gateway.reconfigure(config)
        approvals = self._services.get("approvals")
        if approvals is not None:
            approvals.reconfigure(config)
        retain_plugin_channels(self.config, config)
        self.config, self.secrets = config, secrets
        self.model, self.summarizer = model, summarizer
        if gateway is not None:
            channel = gateway.channel("local")
            if isinstance(channel, ConsoleChannel):
                channel.add_secrets(self.console_secrets)
        if self.mcp is not None:
            servers = config.mcp_servers
            # 引用的密钥变化时只重连受影响的服务器。
            changed = {
                name for name, server in servers.items()
                if any(
                    self._mcp_secrets.get(key) != secrets.get(key)
                    for value in (*server.env.values(), *server.headers.values())
                    for key in _VARIABLE.findall(value)
                )
            }
            self._mcp_secrets.clear()
            self._mcp_secrets.update(secrets)
            if changed:
                await self.mcp.apply({name: server for name, server in servers.items()
                                      if name not in changed})
            await self.mcp.apply(servers)

    def build_gateway(self, channels: Sequence[Channel]) -> Gateway:
        if self.agent is None:
            raise UserFacingError(t(resolve_language(self.config.language), "cli.no_model"))
        gateway = Gateway(
            self.home, self.config, self.store, self.identity, self.agent, channels,
            processes=self.processes, reload=self.reload,
            commands=self._services.get("commands"),
            secrets=lambda: self.secrets,
        )
        gateway._plugin_channels = plugin_channel_names(self.config)
        prompter = Prompter(gateway)
        self._services.update(
            gateway=gateway,
            prompter=prompter,
            approvals=ApprovalManager(self.home, self.config, prompter, gateway),
        )
        return gateway

    def build_kanban_dispatcher(self):
        from pion_agent.kanban.dispatcher import Dispatcher

        return Dispatcher(self.home, lambda: self.config, gateway_socket=self.home.console_socket)

    def build_scheduler(self, gateway) -> Scheduler | None:
        if not self.config.cron_enabled:
            return None
        return Scheduler(self, gateway, self._services["cron_jobs"])


def _build_identity(home: Home, config: Config) -> Identity:
    channels = {"pion": config.pion, "telegram": config.telegram, "feishu": config.feishu}
    return Identity(
        home.pairing_dir,
        allow_users={name: channel.allow_users for name, channel in channels.items()},
        allow_groups={name: channel.allow_groups for name, channel in channels.items()},
    )


def build_runtime(home: Home, *, with_model: bool = True) -> Runtime:
    config = load_config(home)
    secrets = load_secrets(home)
    resolved = resolve_chat_models(config, secrets) if with_model and config.chat is not None else []
    auxiliary = (
        resolve_model(config, secrets, config.auxiliary)
        if resolved and config.auxiliary is not None else None
    )
    home.ensure()
    store = Store(home.state_db)
    try:
        identity = _build_identity(home, config)
        registry = build_registry()
        processes = ProcessTable()
        hooks = HookBus(timeout=config.hooks_timeout)
        commands = CommandTable()
        plugins: list[LoadResult] = []
        if with_model and config.plugins_enabled:
            from pion_agent.plugins.loader import _load_plugins

            plugins, plugin_env = _load_plugins(
                home, config, secrets, registry=registry, hooks=hooks, commands=commands,
            )
        else:
            plugin_env = plugin_secret_names(home, config)
        hooks._configure(
            config.hooks_timeout, redaction_values(home, config, secrets, plugin_env=plugin_env),
        )
        services: dict[str, Any] = {
            "hooks": hooks,
            "commands": commands,
            "plugin_env": plugin_env,
            "processes": processes,
            "store": store,
            "cron_jobs": JobStore(home.cron_dir, max_jobs=config.cron_max_jobs),
            "memory": MemoryStore(
                home, memory_char_limit=config.memory_char_limit,
                user_char_limit=config.user_char_limit,
            ),
            "skills": SkillLibrary(
                home.skills_dir, env=os.environ | secrets, toolsets=registry.toolsets(),
            ),
        }
        model = ChatModel(resolved) if resolved else None
        summarizer = ChatModel([auxiliary]) if auxiliary is not None else None
        agent = None
        if model is not None:
            agent = Agent(
                home, config, store, model, registry=registry, secrets=secrets,
                services=services, summarizer=summarizer,
            )
            services["agent"] = agent
        runtime = Runtime(
            home, config, secrets, store, identity, model, agent, registry, processes, services,
            summarizer=summarizer, plugins=plugins,
        )
        services["browser"] = BrowserManager(
            home, lambda: runtime.config,
            env=lambda: mcp_cmd.child_environment(home, runtime.config, runtime.secrets, services),
        )
        return runtime
    except BaseException:
        store.close()
        raise


class _ParserExit(Exception):
    def __init__(self, status: int):
        self.status = status


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args, out: TextIO | None = None, lang: Lang = "zh", **kwargs):
        super().__init__(*args, add_help=False, **kwargs)
        self._out = out
        self.lang = lang
        self._positionals.title = t(self.lang, "cli.positionals")
        self._optionals.title = t(self.lang, "cli.options")
        self.add_argument("-h", "--help", action="help", help=t(self.lang, "cli.help"))

    def add_subparsers(self, **kwargs):
        return super().add_subparsers(parser_class=partial(type(self), out=self._out, lang=self.lang), **kwargs)

    def _print_message(self, message, file=None):
        super()._print_message(message, self._out if self._out is not None else file)

    def exit(self, status=0, message=None):
        if self._out is None:
            super().exit(status, message)
        self._print_message(message)
        raise _ParserExit(status)

    def format_usage(self):
        usage = super().format_usage()
        return "用法：" + usage.removeprefix("usage: ") if self.lang == "zh" else usage

    def format_help(self):
        help_text = super().format_help()
        return "用法：" + help_text.removeprefix("usage: ") if self.lang == "zh" else help_text

    def error(self, message):
        if self.prog.split()[1:2] == ["kanban"]:
            self.exit(1, t(self.lang, "kanban.arguments") + "\n")
        self.print_usage(sys.stderr)
        self.exit(2, t(self.lang, "cli.invalid_arguments"))


def build_parser(*, out: TextIO | None = None, lang: Lang = "zh") -> argparse.ArgumentParser:
    parser = _Parser(prog="pion-agent", description=t(lang, "cli.description"), out=out, lang=lang)
    parser.add_argument("--profile", metavar=t(lang, "cli.profile_name"), help=t(lang, "cli.profile_help"))
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", title=t(lang, "cli.subcommands"))
    for module in (
        chat_cmd, pairing_cmd, owner_cmd, model_cmd, setup_cmd, run_cmd, doctor_cmd,
        skills_cmd, toolsets_cmd, apikeys_cmd, cron_cmd, plugins_cmd, mcp_cmd,
        profile_cmd, service_cmd,
    ):
        module.register(commands, lang=lang)
    kanban_cmd.register(commands, lang=lang)
    update_cmd.register(commands, lang=lang)
    kanban_worker_cmd.register(commands)
    return parser


def _run(args, home: Home, lang: Lang | None = None) -> int:
    if lang is None:
        lang = profile_language(home)
    if args.command == "kanban-worker":
        return kanban_worker_cmd.run(args, home)
    if args.command == "kanban":
        return kanban_cmd.run(args, home, sys.stdout)
    if args.command == "update":
        return update_cmd.run(args, home)
    if args.command == "selfcheck":
        return update_cmd.selfcheck(home)
    if args.command == "service":
        return service_cmd.run(args, home)
    if args.command == "api-keys":
        return apikeys_cmd.run(args, home)
    if args.command == "skills":
        code = skills_cmd.run(args, home)
        if code == 0 and args.skills_command == "grant" and args.grant_action in skill_grants.WRITE_ACTIONS:
            try:
                reloaded = asyncio.run(notify_reload(home))
            except UserFacingError as error:
                print(localize_error(lang, error))
                reloaded = False
            if reloaded:
                print(t(lang, "cli.gateway_notified"))
            elif gateway_pid(home.lock_file) is not None:
                print(t(lang, "cli.gateway_restart_required"))
        return code
    if args.command == "doctor":
        return asyncio.run(doctor_cmd.run(
            home, check_update=args.check_update, rebuild_search_index=args.rebuild_search_index,
        ))
    if args.command == "chat" and chat_cmd.use_tui(args):
        return chat_cmd.run_fullscreen(build_runtime, home)
    if args.command in ("chat", "run", "setup"):
        runtime = build_runtime(home, with_model=args.command != "setup")
        try:
            if args.command == "chat":
                return asyncio.run(chat_cmd.run(args, runtime))
            command = run_cmd if args.command == "run" else setup_cmd
            return asyncio.run(command.run(runtime))
        finally:
            runtime.store.close()

    code = _run_admin_command(args, home, sys.stdout)
    # 界面的 run_admin 直接调用 _run_admin_command，由控制台服务负责热加载。
    if (
        code == 0
        and (
            (args.command in {"model", "toolsets"} and args.action not in {None, "list"})
            or (args.command == "mcp" and args.action in mcp_cmd.WRITE_ACTIONS)
        )
        and asyncio.run(notify_reload(home))
    ):
        print(t(lang, "cli.gateway_notified"))
    return code


def _run_admin_command(args, home: Home, out: TextIO) -> int:
    config = load_config(home)
    if args.command == "mcp":
        return mcp_cmd.run(args, home, config, load_secrets(home), out=out)
    if args.command == "plugins":
        return plugins_cmd.run(args, home, config, out=out)
    if args.command == "model":
        return model_cmd.run(args, home, config, out=out)
    if args.command == "toolsets":
        return toolsets_cmd.run(args, home, config, build_registry(), out=out)
    identity = _build_identity(home, config)
    if args.command == "cron":
        return cron_cmd.run(args, home, config, identity, out=out)
    if args.command == "pairing":
        return pairing_cmd.run(args, identity, out=out, config=config)
    return owner_cmd.run(args, identity, out=out, lang=resolve_language(config.language))


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv == ["--version"]:
        print(f"pion-agent {__version__}")
        return 0
    profile_parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    profile_parser.add_argument("--profile")
    lang = resolve_language()
    # Read the selected profile before formatting help, even when runtime startup fails.
    try:
        options, _ = profile_parser.parse_known_args(argv)
        lang = profile_language(resolve_home(options.profile))
    except (UserFacingError, argparse.ArgumentError):
        pass
    parser = build_parser(lang=lang)
    try:
        args, extras = parser.parse_known_args(argv)
        if extras:
            if args.command == "kanban":
                print(t(lang, "kanban.arguments"), file=sys.stderr)
                return 1
            parser.error("unknown arguments")
    except SystemExit as error:
        return error.code
    if args.command is None:
        parser.print_help()
        return 2
    try:
        if args.command == "profile":
            return profile_cmd.run(args, lang=lang)
        return _run(args, resolve_home(args.profile), lang)
    except UserFacingError as error:
        print(" ".join(localize_error(lang, error).splitlines()), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
