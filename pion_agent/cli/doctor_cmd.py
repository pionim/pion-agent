import asyncio
import os
import re
import sqlite3
import subprocess
import sys
from contextlib import closing
from importlib.util import find_spec
from ipaddress import ip_address
from pathlib import Path
from tempfile import TemporaryFile
from typing import TYPE_CHECKING

import httpx

from pion_agent import __version__, selfupdate, service
from pion_agent.agent import TurnContext
from pion_agent.apikeys import ApiKeyStore
from pion_agent.browser import BrowserManager
from pion_agent.browser.manager import INSTALL_CHROMIUM_DEPS, chromium_installation
from pion_agent.channels import feishu, pion, telegram
from pion_agent.channels.pion.client import BotAPIError
from pion_agent.cli import service_cmd
from pion_agent.cli.mcp_cmd import child_environment
from pion_agent.cli.skill_grants import _role_for_dm, toolset_enable_hint
from pion_agent.cli.skills_cmd import offline_owner_toolsets
from pion_agent.cli.update_cmd import doctor_line
from pion_agent.config import (
    Config,
    ResolvedModel,
    chat_context_window,
    group_toolsets_for,
    load_config,
    load_env_file,
    load_secrets,
    profile_language,
    redaction_values,
    resolve_chat_models,
    unknown_config_warnings,
)
from pion_agent.console import BackendError
from pion_agent.console.transport import SocketBackend, gateway_running
from pion_agent.cron.jobs import JobStore
from pion_agent.errors import UserFacingError
from pion_agent.gateway import CommandTable
from pion_agent.grants import (
    chat_grant,
    groups_losing_skills,
    known_group_keys,
    unenforceable,
)
from pion_agent.hooks import HookBus
from pion_agent.i18n import Lang, localize_error, resolve_language, t
from pion_agent.identity import Identity, Role
from pion_agent.kanban import boards
from pion_agent.llm import ChatModel, LLMError
from pion_agent.lock import gateway_pid
from pion_agent.mcp.manager import probe
from pion_agent.media_models import (
    LOCAL_INSTALL_HINT,
    LOCAL_TRANSCRIPTION_PROVIDER,
    local_whisper_installed,
)
from pion_agent.memory import MemoryError_, MemoryStore
from pion_agent.paths import Home
from pion_agent.plugins.discovery import discover
from pion_agent.profiles import list_profiles
from pion_agent.skillhub import Records
from pion_agent.skills import SkillLibrary
from pion_agent.store import maintain_search_index
from pion_agent.tools import build_registry
from pion_agent.tools.registry import (
    MODE_EXCLUDED,
    ToolContext,
    ToolRegistry,
    configured_mcp_toolsets,
    toolsets_for,
)

if TYPE_CHECKING:
    from pion_agent.cli.main import Runtime


def register(commands, *, lang: Lang = "zh") -> None:
    parser = commands.add_parser("doctor", help=t(lang, "cli.doctor"))
    parser.add_argument(
        "--rebuild-search-index", action="store_true", help=t(lang, "doctor.search_rebuild_help"),
    )
    parser.add_argument("--check-update", action="store_true", help=t(lang, "doctor.update_help"))


async def probe_model(resolved: ResolvedModel, prompt: str) -> None:
    try:
        model = ChatModel([resolved])
    except (httpx.InvalidURL, ValueError):
        raise LLMError(False, "模型服务地址无效，请检查 base_url") from None
    try:
        async with asyncio.timeout(15):
            async for _ in model.stream([{"role": "user", "content": prompt}], retry=False):
                pass
    except TimeoutError:
        raise LLMError(False, "模型请求超时") from None
    finally:
        await model.aclose()


def _tool_diagnostics(
    home: Home, config: Config, secrets: dict[str, str], registry: ToolRegistry,
    browser_reason: str | None,
) -> list[str]:
    lang = resolve_language(config.language)
    allowed = toolsets_for(Role.OWNER, config, registry)
    ctx = ToolContext(
        TurnContext("", "local", "", Role.OWNER, ""), 0, home, config, secrets,
        asyncio.Event(), {},
    )
    names = {schema["function"]["name"] for schema in registry.schemas(ctx, allowed)}
    available = {registry.get(name).toolset for name in names}
    lines = [t(lang, "doctor.tools")]
    for toolset in registry.toolsets():
        if toolset == "browser" and browser_reason is not None:
            lines.append(f"✗ browser：{browser_reason}")
        elif toolset not in allowed:
            lines.append(t(lang, "doctor.tool_disabled", toolset=toolset))
        elif toolset == "vision" and toolset not in available:
            refs = (config.chat, config.auxiliary)
            if any(ref is not None and ref.provider in config.providers
                   and (info := config.providers[ref.provider].models.get(ref.model)) is not None
                   and info.vision for ref in refs):
                lines.append(t(lang, "doctor.vision_no_key"))
            else:
                lines.append(t(lang, "doctor.vision_unavailable"))
        elif toolset == "web":
            search = config.web_search
            detail = ""
            if search is None:
                detail = t(lang, "doctor.search_missing")
            elif search.provider == "searxng" and not search.base_url:
                detail = t(lang, "doctor.searxng_missing")
            elif "web_search" not in names:
                detail = t(lang, "doctor.brave_missing")
            lines.append(f"✓ web {detail}".rstrip())
        else:
            lines.append(f"✓ {toolset}")
    marker = "!" if config.approvals_mode == "off" else "✓"
    lines.append(t(lang, "doctor.approvals_mode", marker=marker, mode=config.approvals_mode))
    return lines


def _grant_diagnostics(home: Home, config: Config, library: SkillLibrary, registry: ToolRegistry) -> list[str]:
    lang = resolve_language(config.language)
    if (
        config.skills_allow is None and config.skills_subagent is None
        and not config.has_group_defaults and config.group_default_skills is None
        and not config.group_skills and not config.dm_skills
    ):
        return []

    identity = Identity(home.pairing_dir)
    try:
        approved = identity.approved_groups()
    except UserFacingError:
        # 主人身份检查已报告无法读取配对状态。
        approved = []
        identity = None
    configured_groups = set(config.raw.get("groups", {}))
    group_keys = known_group_keys(config, approved)

    builtin = set(registry.toolsets())
    registered = builtin | configured_mcp_toolsets(config)
    owner = registered if config.owner_toolsets is None else set(config.owner_toolsets)
    restricted = set(config.restricted_toolsets)
    targets = [
        (t(lang, "doctor.restricted_default"), config.skills_allow, restricted, "--restricted", None),
        ("skills.subagent", config.skills_subagent, owner - MODE_EXCLUDED["kanban"], "", None),
    ]
    labels = {key: f"groups.{key}" if key in configured_groups else t(lang, "doctor.group", key=key) for key in group_keys}
    inherited = {"group_defaults": [], "global": []}
    has_default_group = False
    for key in sorted(group_keys):
        channel, _, chat_id = key.partition(":")
        if not channel or not chat_id:
            continue
        names, source = chat_grant(config, "group", channel, chat_id, Role.RESTRICTED)
        if source == "group_defaults":
            has_default_group = True
        if source in inherited and key not in config.group_toolsets:
            inherited[source].append(key)
            continue
        tools = set(group_toolsets_for(config, channel, chat_id))
        targets.append((labels[key], names, tools, "", key))
    default_tools = restricted if config.group_default_toolsets is None else set(config.group_default_toolsets)
    for source, names in (("group_defaults", config.group_default_skills), ("global", config.skills_allow)):
        keys = inherited[source]
        if keys:
            group_key = keys[0] if len(keys) == 1 else None
            targets.append(("、".join(labels[key] for key in keys),
                            names, default_tools, "--group-default", group_key))
    if not has_default_group:
        targets.append(("group_defaults", config.group_default_skills, default_tools, "--group-default", None))
    for key in sorted(config.dm_skills):
        channel, _, chat_id = key.partition(":")
        if not channel or not chat_id:
            continue
        role = _role_for_dm(identity, channel, chat_id) if identity is not None else Role.RESTRICTED
        names, _ = chat_grant(config, "dm", channel, chat_id, role)
        tools, flag = (owner, "") if role is Role.OWNER else (restricted, "--restricted")
        targets.append((f"dms.{key}", names, tools, flag, None))

    skills, _ = library.with_toolsets(()).scan()
    required = {
        skill.name: {item.removeprefix("toolset: ") for item in skill.missing if item.startswith("toolset: ")}
        for skill in skills
    }
    lines = []
    installed_checks = [
        ("skills.allow", config.skills_allow),
        ("skills.subagent", config.skills_subagent),
        ("group_defaults.skills", config.group_default_skills),
        *((f"groups.{key}", names) for key, names in sorted(config.group_skills.items())),
        *((f"dms.{key}", names) for key, names in sorted(config.dm_skills.items())),
    ]
    for label, names in installed_checks:
        if names is not None and "*" not in names and (missing := sorted(set(names) - required.keys())):
            lines.append(t(lang, "doctor.skill_missing", label=label, skills=("、" if lang == "zh" else ", ").join(missing)))
    for label, names, tools, flag, group_key in targets:
        if names is None or "*" in names:
            continue
        if names and "skills" not in tools:
            lines.append(t(lang, "doctor.skills_disabled", label=label))
        if unsafe := unenforceable(tools, builtin):
            lines.append(t(lang, "doctor.unsafe_toolsets", label=label, toolsets=("、" if lang == "zh" else ", ").join(unsafe)))
        for name in sorted(set(names) & required.keys()):
            for tool in sorted(required[name] - (tools & registered)):
                detail = t(lang, "doctor.skill_toolset_missing", label=label, name=name, toolset=tool)
                if tool in registered:
                    detail += f"。{toolset_enable_hint(home, config, tool, flag=flag, group_key=group_key)}"
                lines.append(detail)
    if affected := groups_losing_skills(config, group_keys):
        affected_labels = "、".join(labels[key] for key in affected)
        lines.append(t(lang, "doctor.groups_no_skills", groups=affected_labels))
    return lines


def _memory_skill_diagnostics(
    home: Home, config: Config, secrets: dict[str, str], registry: ToolRegistry,
) -> list[str]:
    lang = resolve_language(config.language)
    lines = [t(lang, "doctor.memory_skills")]
    memory = MemoryStore(
        home, memory_char_limit=config.memory_char_limit, user_char_limit=config.user_char_limit,
    )
    for target, filename in (("memory", "MEMORY.md"), ("user", "USER.md")):
        try:
            used, limit = memory.usage(target)
        except MemoryError_ as error:
            lines.append(f"✗ {filename}：{error}")
        else:
            marker = "!" if used > limit else "✓"
            lines.append(t(lang, "doctor.memory_usage", marker=marker, file=filename, used=used, limit=limit))

    available, _ = offline_owner_toolsets(home, config, secrets, registry)
    library = SkillLibrary(home.skills_dir, env=os.environ | secrets, toolsets=available)
    skills, broken = library.scan()
    lines.append(t(lang, "doctor.skill_count", count=len(skills), missing=sum(bool(skill.missing) for skill in skills)))
    try:
        records = Records(home.skills_dir)._read()
    except (OSError, UserFacingError):
        lines.append(t(lang, "doctor.records_error"))
    else:
        lines.append(t(lang, "doctor.installed_count", count=len(records)))
    for item in broken:
        path = item.directory.relative_to(library.root)
        lines.append(t(lang, "doctor.broken_skill", path=path, reason=localize_error(lang, item.reason)))
    lines.extend(_grant_diagnostics(home, config, library, registry))

    try:
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE VIRTUAL TABLE search_probe USING fts5(text, tokenize='trigram')")
    except sqlite3.Error:
        lines.append(t(lang, "doctor.search_unavailable"))
    else:
        lines.append(t(lang, "doctor.search_available"))

    window = chat_context_window(config)
    threshold = int(config.compression_threshold * window)
    state = t(lang, "doctor.on") if config.compression_enabled else t(lang, "doctor.off")
    lines.append(t(lang, "doctor.compression", state=state, window=window, threshold=threshold))
    return lines


async def _channel_diagnostics(home: Home, config: Config, secrets: dict[str, str]) -> list[str]:
    lang = resolve_language(config.language)
    lines = []
    for name, factory in (
        ("pion", pion.factory), ("telegram", telegram.factory), ("feishu", feishu.factory),
    ):
        label = "Pion IM" if name == "pion" else name
        sdk_missing = (
            name == "feishu" and config.feishu.enabled and config.feishu.mode == "ws"
            and find_spec("lark_oapi") is None
        )
        try:
            channel = factory(home, config, secrets)
            if channel is None:
                continue
            try:
                detail = await channel.check()
            finally:
                await channel.stop()
        except (UserFacingError, BotAPIError) as error:
            hint = t(lang, "setup.feishu_install_hint") if sdk_missing else ""
            detail = localize_error(lang, error)
            if hint:
                detail += ("。" if lang == "zh" else " ") + hint
            lines.append(t(lang, "doctor.channel_error", name=label, detail=detail))
        else:
            key = "doctor.channel_error" if sdk_missing else "doctor.channel_ok"
            lines.append(t(lang, key, name=label, detail=t(lang, "setup.feishu_install_hint") if sdk_missing else detail))
            lines.extend(t(lang, "doctor.channel_warning", name=label, detail=warning)
                         for warning in getattr(channel, "check_warnings", ()))
    return lines


def _cron_diagnostics(home: Home, config: Config, *, gateway_active: bool) -> list[str]:
    lang = resolve_language(config.language)
    lines = [
        t(lang, "doctor.scheduled_tasks"),
        t(lang, "doctor.timezone", zone=config.timezone or t(lang, "doctor.local_timezone")),
        t(lang, "doctor.scheduling", state=t(lang, "doctor.enabled") if config.cron_enabled else t(lang, "doctor.disabled")),
        t(lang, "doctor.gateway_running") if gateway_active else t(lang, "doctor.gateway_stopped"),
    ]
    if not gateway_active:
        lines.append(t(lang, "doctor.cron_requires_gateway"))
    try:
        jobs = JobStore(home.cron_dir).list()
    except UserFacingError as error:
        lines.append(f"✗ jobs.json：{error}")
    else:
        active = sum(job.state == "active" for job in jobs)
        paused = [job for job in jobs if job.state == "paused"]
        lines.append(t(lang, "doctor.job_count", active=active, paused=len(paused)))
        for job in paused:
            if job.paused_reason:
                lines.append(t(lang, "doctor.paused_job", name=job.name, id=job.id, reason=job.paused_reason))
    return lines


def _profile_diagnostics(home: Home) -> list[str]:
    lang = profile_language(home)
    lines = ["profile"]
    try:
        profiles = list_profiles({"PION_AGENT_HOME": str(home.base_root)})
    except UserFacingError as error:
        return [*lines, t(lang, "doctor.profiles_error", error=localize_error(lang, error))]

    ports: dict[int, dict[str, list[str]]] = {}
    for profile in profiles:
        state = t(lang, "doctor.running") if profile.running_pid is not None else t(lang, "doctor.stopped")
        lines.append(f"{profile.name}：{state}")
        try:
            config = load_config(profile.home)
        except UserFacingError:
            lines.append(t(lang, "doctor.profile_config_error", profile=profile.name))
            continue
        if config.api.enabled and config.api.port:
            ports.setdefault(config.api.port, {}).setdefault(profile.name, []).append("api")
        for name in ("pion", "telegram", "feishu"):
            channel = getattr(config, name)
            if channel.enabled and channel.mode == "webhook":
                ports.setdefault(channel.webhook_port, {}).setdefault(profile.name, []).append(name)

    for port, listeners in sorted(ports.items()):
        if len(listeners) > 1:
            names = "、".join(f"{name}（{'、'.join(channels)}）" for name, channels in listeners.items())
            lines.append(t(lang, "doctor.port_conflict", port=port, names=names))
    return lines


def _service_diagnostics(home: Home) -> list[str]:
    lang = profile_language(home)
    lines = [t(lang, "doctor.service")]
    try:
        current = service.status(home, runner=service_cmd._run_command, platform=service_cmd.platform)
    except UserFacingError as error:
        return [*lines, f"! {error}"]
    if not current["installed"]:
        return [*lines, t(lang, "doctor.service_absent")]
    if current["running"]:
        lines.append(t(lang, "doctor.service_running", pid=current['pid']))
    else:
        lines.append(t(lang, "doctor.service_stopped"))
    if current["stale"]:
        lines.append(
            t(lang, "doctor.service_stale", profile=home.profile)
        )
    return lines


def _version_line(home: Home) -> str:
    lang = profile_language(home)
    version = t(lang, "doctor.version", version=__version__)
    root = selfupdate.install_root()
    if root is not None:
        try:
            with selfupdate._operation(home):
                commit = selfupdate._head(root)
        except UserFacingError:
            return version
        return f"{version}（{commit[:7]}）"
    return version


def _pip_diagnostics(*, root: Path | None, has_pip: bool, lang: Lang = "zh") -> list[str]:
    if root is None or has_pip:
        return []
    return [t(lang, "doctor.pip_missing", python=sys.executable)]


def _api_diagnostics(home: Home, config: Config) -> list[str]:
    lang = resolve_language(config.language)
    api = config.api
    if not api.enabled:
        return [t(lang, "doctor.api_disabled")]

    host = f"[{api.host}]" if ":" in api.host else api.host
    lines = [t(lang, "doctor.api_listening", host=host, port=api.port)]
    try:
        loopback = ip_address(api.host).is_loopback
    except ValueError:
        loopback = api.host.lower().rstrip(".") == "localhost"
    if not loopback:
        lines.append(t(lang, "doctor.api_public"))
    try:
        count = len(ApiKeyStore(home.api_keys_file).list())
    except UserFacingError as error:
        lines.append(f"✗ {error}")
    else:
        lines[0] += t(lang, "doctor.api_key_count", count=count)
        if count == 0:
            lines.append(t(lang, "doctor.api_create_key"))
    return lines


async def _gateway_hook_failures(home: Home) -> list:
    if not home.console_socket.is_socket():
        return []
    backend = SocketBackend(home.console_socket)

    async def ignore_event(event):
        pass

    try:
        async with asyncio.timeout(1):
            await backend.connect(ignore_event)
            return (await backend.request("status")).get("hook_failures", [])
    except (BackendError, TimeoutError):
        return []
    finally:
        await backend.close()


async def _plugin_diagnostics(
    home: Home, config: Config, secrets: dict[str, str], registry: ToolRegistry,
    runtime: "Runtime | None",
) -> tuple[list[str], set[str]]:
    lang = resolve_language(config.language)
    lines = [t(lang, "doctor.plugins")]
    plugin_env = set()
    if config.plugins_enabled:
        lines.append(t(lang, "doctor.plugin_load_note"))
        # discover 先列目录插件，与加载器的同名选择规则一致。
        enabled = {item.name: item for item in reversed(discover(home))
                   if item.name in config.plugins_enabled}
        if runtime is None:
            from pion_agent.plugins.loader import _load_plugins

            hooks = HookBus(timeout=config.hooks_timeout)
            hooks._configure(config.hooks_timeout, redaction_values(home, config, secrets))
            results, plugin_env = await asyncio.to_thread(
                _load_plugins, home, config, secrets,
                registry=registry, hooks=hooks, commands=CommandTable(),
            )
        else:
            results = runtime.plugins
            plugin_env = runtime._services["plugin_env"]
        by_name = {result.name: result for result in results}
        try:
            env = load_env_file(home)
        except UserFacingError:
            env = {}
        for name in sorted(config.plugins_enabled):
            item = enabled.get(name)
            result = by_name.get(name)
            if item is None:
                lines.append(t(lang, "doctor.plugin_missing", name=name))
            elif result is None:
                lines.append(t(lang, "doctor.plugin_restart", name=name))
            elif result.ok:
                lines.append(t(lang, "doctor.plugin_loaded", name=name))
            else:
                lines.append(t(lang, "doctor.plugin_failed", name=name, error=localize_error(lang, result.problem)))
            if item is not None and item.manifest is not None:
                missing = [key for key in item.manifest.env if not env.get(key)]
                if missing:
                    lines.append(t(lang, "doctor.plugin_env", name=name, variables=("、" if lang == "zh" else ", ").join(missing)))
    else:
        lines.append(t(lang, "doctor.no_plugins"))
    failures = (
        runtime._services["hooks"].failures()[-5:]
        if runtime is not None else await _gateway_hook_failures(home)
    )
    if failures:
        lines.append(t(lang, "doctor.failed_hooks"))
        lines.extend(f"! {source} · {point}：{detail}" for source, point, detail in failures)
    return lines, plugin_env


async def _mcp_diagnostics(
    home: Home, config: Config, secrets: dict[str, str], plugin_env: set[str],
) -> list[str]:
    lang = resolve_language(config.language)
    lines = ["MCP"]
    if not config.mcp_servers:
        return [*lines, t(lang, "doctor.no_mcp")]
    limit = asyncio.Semaphore(4)

    async def check(server):
        if not server.enabled:
            return t(lang, "doctor.mcp_disabled", name=server.name)
        async with limit:
            status = await probe(
                server, secrets=secrets, home=home,
                child_env=lambda: child_environment(home, config, secrets, {"plugin_env": plugin_env}),
            )
        if status.state == "connected":
            return t(lang, "doctor.mcp_connected", name=status.name, count=len(status.tools))
        return t(lang, "doctor.mcp_failed", name=status.name, error=localize_error(lang, status.detail))

    results = await asyncio.gather(*(check(config.mcp_servers[name]) for name in sorted(config.mcp_servers)))
    return lines + results


def _missing_chromium_libraries(executable: Path) -> list[str]:
    try:
        result = subprocess.run(
            ["ldd", str(executable.absolute())], check=False, capture_output=True, text=True,
            errors="replace", timeout=3, env={"LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode:
        return []
    names = re.findall(
        r"^[ \t]*([A-Za-z0-9_+.-]{1,128})[ \t]+=>[ \t]+not found[ \t]*$",
        result.stdout, re.MULTILINE,
    )
    return list(dict.fromkeys(names))[:5]


def _browser_diagnostics(
    home: Home, config: Config, browser_reason: str | None, executable: Path | None,
) -> list[str]:
    lang = resolve_language(config.language)
    lines = [t(lang, "doctor.browser")]
    installed = BrowserManager.installed()
    if installed:
        lines.append(t(lang, "doctor.playwright_installed"))
    lines.append(f"! {browser_reason}" if browser_reason else t(lang, "doctor.chromium_available"))
    if sys.platform == "linux" and executable is not None:
        missing = _missing_chromium_libraries(executable)
        if missing:
            lines.append(t(lang, "doctor.chromium_dependencies", libraries=("、" if lang == "zh" else ", ").join(missing), hint=INSTALL_CHROMIUM_DEPS))
    if not installed:
        lines.append(t(lang, "doctor.chromium_install"))
    if config.browser_persist_login:
        lines.append(t(lang, "doctor.browser_credentials", path=home.browser_state_file))
    return lines


def _media_diagnostics(config: Config, secrets: dict[str, str]) -> list[str]:
    lang = resolve_language(config.language)
    lines = [t(lang, "doctor.image_voice")]
    for purpose, ref in (
        ("image", config.image_model),
        ("transcription", config.transcription_model),
        ("speech", config.speech_model),
    ):
        if ref is None:
            lines.append(t(lang, "doctor.media_unconfigured", purpose=purpose))
            continue
        if purpose == "transcription" and ref.provider == LOCAL_TRANSCRIPTION_PROVIDER:
            lines.append(
                t(lang, "doctor.local_transcription", model=ref.model) if local_whisper_installed()
                else f"! transcription：{LOCAL_INSTALL_HINT}"
            )
            continue
        provider = config.providers.get(ref.provider)
        name = f"{ref.provider}/{ref.model}"
        if provider is None:
            lines.append(t(lang, "doctor.media_provider_missing", purpose=purpose, model=name))
        elif not secrets.get(provider.api_key_env):
            lines.append(t(lang, "doctor.media_key_missing", purpose=purpose, model=name))
        else:
            lines.append(t(lang, "doctor.media_configured", purpose=purpose, model=name))
    if config.voice_auto_reply != "off" and config.speech_model is None:
        lines.append(t(lang, "doctor.auto_voice_missing"))
    return lines


def _kanban_diagnostics(home: Home, config: Config) -> list[str]:
    lang = resolve_language(config.language)
    lines = [t(lang, "doctor.kanban"), t(lang, "doctor.kanban_dispatch", enabled=str(config.kanban_dispatch).lower())]
    ready = False
    try:
        slugs = boards.list_boards(home)
        held = gateway_pid(home.kanban_dir / ".dispatcher.lock") is not None
        lines.append(t(lang, "doctor.kanban_lock", state=t(lang, "doctor.lock_held") if held else t(lang, "doctor.lock_free")))
        profiles = {info.name for info in list_profiles({"PION_AGENT_HOME": str(home.base_root)})}
        for slug in slugs:
            if not (boards.board_dir(home, slug) / "board.db").is_file():
                lines.append(f"  {slug}：" + " ".join(f"{state}=0" for state in (
                    "triage", "todo", "ready", "running", "blocked", "review", "done", "archived",
                )))
                continue
            with closing(boards.open_board(home, slug)) as board:
                counts = board.stats()
                ready |= counts["ready"] > 0
                lines.append(f"  {slug}：" + " ".join(f"{state}={count}" for state, count in counts.items()))
                for task in board.list(include_archived=True, limit=2**63 - 1):
                    if task.assignee is not None and task.assignee not in profiles:
                        lines.append(t(lang, "doctor.kanban_assignee", board=slug, id=task.id, assignee=task.assignee))
        if ready and not held:
            lines.append(t(lang, "doctor.kanban_no_dispatcher"))
    except (UserFacingError, OSError, sqlite3.Error):
        lines.append(t(lang, "doctor.kanban_error"))
    return lines


def _search_index_diagnostic(home: Home, lang: Lang, *, rebuild: bool) -> str:
    try:
        home.state_db.stat()
    except FileNotFoundError:
        return t(lang, "doctor.search_no_database")
    except OSError:
        return t(lang, "doctor.search_check_failed")
    try:
        healthy = maintain_search_index(home.state_db, rebuild=rebuild)
    except (sqlite3.Error, OSError, ValueError):
        key = "doctor.search_rebuild_failed" if rebuild else "doctor.search_check_failed"
    else:
        if healthy is None:
            key = "doctor.search_legacy_database"
        elif not healthy:
            key = "doctor.search_unhealthy"
        else:
            key = "doctor.search_rebuilt" if rebuild else "doctor.search_healthy"
    return t(lang, key)


async def _diagnose(
    home: Home, *, runtime: "Runtime | None" = None, rebuild_search_index: bool = False,
) -> tuple[int, list[str]]:
    lang = profile_language(home)
    lines = []
    config = None
    secrets = {}
    try:
        home.ensure()
        with TemporaryFile(dir=home.root) as file:
            file.write(b"ok")
        lines.append(t(lang, "doctor.home_writable"))
    except OSError:
        lines.append(t(lang, "doctor.home_unwritable"))

    try:
        config = load_config(home)
    except UserFacingError as error:
        lines.append(t(lang, "doctor.config_error", error=localize_error(lang, error)))
    else:
        lines.append(t(lang, "doctor.config_valid"))
        lines.extend(f"! {warning}" for warning in unknown_config_warnings(config))
        try:
            secrets = load_secrets(home)
        except UserFacingError as error:
            lines.append(t(lang, "doctor.secrets_error", error=localize_error(lang, error)))
        else:
            try:
                primary, *_ = resolve_chat_models(config, secrets)
            except UserFacingError as error:
                lines.append(t(lang, "doctor.chat_model_error", error=localize_error(lang, error)))
                lines.append(t(lang, "doctor.model_check_pending"))
            else:
                lines.append(t(lang, "doctor.model_ready"))
                try:
                    await probe_model(primary, t(lang, "doctor.probe"))
                except LLMError as error:
                    lines.append(t(lang, "doctor.model_check_error", error=localize_error(lang, error.user_message)))
                else:
                    lines.append(t(lang, "doctor.model_connected"))

            lines.extend(await _channel_diagnostics(home, config, secrets))

    try:
        owners = Identity(home.pairing_dir).owners()
    except UserFacingError as error:
        lines.append(t(lang, "doctor.owner_error", error=localize_error(lang, error)))
    else:
        lines.append(t(lang, "doctor.owner_configured") if owners else t(lang, "doctor.owner_missing"))
    status = int(any(line.startswith("✗") for line in lines))
    if config is not None:
        registry = build_registry()
        diagnostics = _memory_skill_diagnostics(home, config, secrets, registry)
        status |= int(any(line.startswith("✗") for line in diagnostics))
        executable, browser_reason = chromium_installation(config)
        lines.extend(_tool_diagnostics(home, config, secrets, registry, browser_reason))
        lines.extend(diagnostics)
        lines.extend(_browser_diagnostics(home, config, browser_reason, executable))
        lines.extend(_media_diagnostics(config, secrets))
        api_lines = _api_diagnostics(home, config)
        status |= int(any(line.startswith("✗") for line in api_lines))
        lines.extend(api_lines)
        plugin_lines, plugin_env = await _plugin_diagnostics(home, config, secrets, registry, runtime)
        mcp_lines = await _mcp_diagnostics(home, config, secrets, plugin_env)
        lines.extend(plugin_lines + mcp_lines)
        status |= int(any(line.startswith("✗") for line in plugin_lines + mcp_lines))
    search_line = await asyncio.to_thread(
        _search_index_diagnostic, home, lang, rebuild=rebuild_search_index,
    )
    lines.append(search_line)
    status |= int(search_line.startswith("✗"))
    path = home.console_socket
    active = path.is_socket() and await gateway_running(path)
    if config is None:
        lines.append(t(lang, "doctor.gateway_running") if active else t(lang, "doctor.gateway_stopped"))
    else:
        cron_lines = _cron_diagnostics(home, config, gateway_active=active)
        status |= int(any(line.startswith("✗") for line in cron_lines))
        lines.extend(cron_lines)
        lines.extend(await asyncio.to_thread(_kanban_diagnostics, home, config))
    lines.extend(_profile_diagnostics(home))
    lines.extend(await asyncio.to_thread(_service_diagnostics, home))
    lines.append(await asyncio.to_thread(_version_line, home))
    lines.extend(_pip_diagnostics(root=selfupdate.install_root(), has_pip=find_spec("pip") is not None, lang=lang))
    return status, lines


async def run_doctor(runtime: "Runtime") -> tuple[int, list[str]]:
    return await _diagnose(runtime.home, runtime=runtime)


async def run(
    home: Home, *, check_update: bool = False, rebuild_search_index: bool = False,
) -> int:
    status, lines = await _diagnose(home, rebuild_search_index=rebuild_search_index)
    if check_update:
        lines.append(await asyncio.to_thread(doctor_line, home))
    for line in lines:
        print(" ".join(line.splitlines()))
    return status
