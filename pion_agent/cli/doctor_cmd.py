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
from pion_agent.channels.feishu.source import _INSTALL_HINT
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


def register(commands) -> None:
    parser = commands.add_parser("doctor", help="检查配置和连接")
    parser.add_argument("--check-update", action="store_true", help="检查程序更新")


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
    allowed = toolsets_for(Role.OWNER, config, registry)
    ctx = ToolContext(
        TurnContext("", "local", "", Role.OWNER, ""), 0, home, config, secrets,
        asyncio.Event(), {},
    )
    names = {schema["function"]["name"] for schema in registry.schemas(ctx, allowed)}
    available = {registry.get(name).toolset for name in names}
    lines = ["工具"]
    for toolset in registry.toolsets():
        if toolset == "browser" and browser_reason is not None:
            lines.append(f"✗ browser：{browser_reason}")
        elif toolset not in allowed:
            lines.append(f"✗ {toolset}：未在 tools.owner 中启用")
        elif toolset == "vision" and toolset not in available:
            refs = (config.chat, config.auxiliary)
            if any(ref is not None and ref.provider in config.providers
                   and (info := config.providers[ref.provider].models.get(ref.model)) is not None
                   and info.vision for ref in refs):
                lines.append("✗ vision：视觉模型缺少服务商密钥")
            else:
                lines.append("✗ vision：对话模型与辅助模型都未声明支持视觉")
        elif toolset == "web":
            search = config.web_search
            detail = ""
            if search is None:
                detail = "（web_search：未配置搜索服务）"
            elif search.provider == "searxng" and not search.base_url:
                detail = "（web_search：未配置 SearXNG 地址）"
            elif "web_search" not in names:
                detail = "（web_search：未配置 Brave 搜索密钥）"
            lines.append(f"✓ web {detail}".rstrip())
        else:
            lines.append(f"✓ {toolset}")
    marker = "!" if config.approvals_mode == "off" else "✓"
    lines.append(f"{marker} 护栏模式：{config.approvals_mode}")
    return lines


def _grant_diagnostics(home: Home, config: Config, library: SkillLibrary, registry: ToolRegistry) -> list[str]:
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
        ("受限私聊默认", config.skills_allow, restricted, "--restricted", None),
        ("skills.subagent", config.skills_subagent, owner - MODE_EXCLUDED["kanban"], "", None),
    ]
    labels = {key: f"groups.{key}" if key in configured_groups else f"群 {key}" for key in group_keys}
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
            lines.append(f"! {label}：没有安装：{'、'.join(missing)}")
    for label, names, tools, flag, group_key in targets:
        if names is None or "*" in names:
            continue
        if names and "skills" not in tools:
            lines.append(f"! {label}：未启用 skills 工具集，清单不会生效。")
        if unsafe := unenforceable(tools, builtin):
            lines.append(f"! {label}：这些工具集无法强制执行技能授权：{'、'.join(unsafe)}")
        for name in sorted(set(names) & required.keys()):
            for tool in sorted(required[name] - (tools & registered)):
                detail = f"! {label}：技能 {name} 缺少 toolset: {tool}"
                if tool in registered:
                    detail += f"。{toolset_enable_hint(home, config, tool, flag=flag, group_key=group_key)}"
                lines.append(detail)
    if affected := groups_losing_skills(config, group_keys):
        affected_labels = "、".join(labels[key] for key in affected)
        lines.append(f"! {affected_labels}：group_defaults 已设置，且无技能清单覆盖，这些群看不到技能。")
    return lines


def _memory_skill_diagnostics(
    home: Home, config: Config, secrets: dict[str, str], registry: ToolRegistry,
) -> list[str]:
    lines = ["记忆与技能"]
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
            lines.append(f"{marker} {filename}：{used}/{limit} 字符")

    available, _ = offline_owner_toolsets(home, config, secrets, registry)
    library = SkillLibrary(home.skills_dir, env=os.environ | secrets, toolsets=available)
    skills, broken = library.scan()
    lines.append(f"✓ 技能：{len(skills)} 个，{sum(bool(skill.missing) for skill in skills)} 个缺少条件")
    try:
        records = Records(home.skills_dir)._read()
    except (OSError, UserFacingError):
        lines.append("✗ 无法读取技能安装记录 .installed.json，请检查文件内容和权限")
    else:
        lines.append(f"已从市场安装 {len(records)} 个")
    for item in broken:
        path = item.directory.relative_to(library.root)
        lines.append(f"✗ 无法加载技能 {path}：{item.reason}")
    lines.extend(_grant_diagnostics(home, config, library, registry))

    try:
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE VIRTUAL TABLE search_probe USING fts5(text, tokenize='trigram')")
    except sqlite3.Error:
        lines.append("✗ 会话搜索：需要 SQLite 3.34 或以上，且支持 FTS5 的 trigram 分词")
    else:
        lines.append("✓ 会话搜索：SQLite 支持 FTS5 的 trigram 分词")

    window = chat_context_window(config)
    threshold = int(config.compression_threshold * window)
    state = "开" if config.compression_enabled else "关"
    lines.append(f"✓ 上下文压缩：{state}，窗口 {window} token，阈值 {threshold} token")
    return lines


async def _channel_diagnostics(home: Home, config: Config, secrets: dict[str, str]) -> list[str]:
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
            hint = f"。{_INSTALL_HINT}" if sdk_missing else ""
            lines.append(f"✗ {label}：{error}{hint}")
        else:
            lines.append(f"✗ {label}：{_INSTALL_HINT}" if sdk_missing else f"✓ {label}：{detail}")
            lines.extend(f"! {label}：{warning}" for warning in getattr(channel, "check_warnings", ()))
    return lines


def _cron_diagnostics(home: Home, config: Config, *, gateway_active: bool) -> list[str]:
    lines = [
        "定时任务",
        f"时区：{config.timezone or '系统本地时区'}",
        f"调度：{'已启用' if config.cron_enabled else '未启用'}",
        "网关：运行中" if gateway_active else "网关：未运行",
    ]
    if not gateway_active:
        lines.append("定时任务只在网关运行时执行")
    try:
        jobs = JobStore(home.cron_dir).list()
    except UserFacingError as error:
        lines.append(f"✗ jobs.json：{error}")
    else:
        active = sum(job.state == "active" for job in jobs)
        paused = [job for job in jobs if job.state == "paused"]
        lines.append(f"任务数：进行中 {active}，暂停 {len(paused)}")
        for job in paused:
            if job.paused_reason:
                lines.append(f"! {job.name}（{job.id}）已暂停：{job.paused_reason}")
    return lines


def _profile_diagnostics(home: Home) -> list[str]:
    lines = ["profile"]
    try:
        profiles = list_profiles({"PION_AGENT_HOME": str(home.base_root)})
    except UserFacingError as error:
        return [*lines, f"! 无法列出 profile：{error}"]

    ports: dict[int, dict[str, list[str]]] = {}
    for profile in profiles:
        state = "运行中" if profile.running_pid is not None else "未运行"
        lines.append(f"{profile.name}：{state}")
        try:
            config = load_config(profile.home)
        except UserFacingError:
            lines.append(f"! {profile.name} 的 config.yaml 无法加载，无法检查监听端口")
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
            lines.append(f"! 多个 profile 配置了相同的监听端口 {port}：{names}")
    return lines


def _service_diagnostics(home: Home) -> list[str]:
    lines = ["后台服务"]
    try:
        current = service.status(home, runner=service_cmd._run_command, platform=service_cmd.platform)
    except UserFacingError as error:
        return [*lines, f"! {error}"]
    if not current["installed"]:
        return [*lines, "尚未安装后台服务。"]
    if current["running"]:
        lines.append(f"后台服务运行中（进程号 {current['pid']}）。")
    else:
        lines.append("后台服务已安装，当前未运行。")
    if current["stale"]:
        lines.append(
            f"! 后台服务的 Python 路径已失效，请运行 pion-agent --profile {home.profile} service install"
        )
    return lines


def _version_line(home: Home) -> str:
    version = f"版本：{__version__}"
    root = selfupdate.install_root()
    if root is not None:
        try:
            with selfupdate._operation(home):
                commit = selfupdate._head(root)
        except UserFacingError:
            return version
        return f"{version}（{commit[:7]}）"
    return version


def _pip_diagnostics(*, root: Path | None, has_pip: bool) -> list[str]:
    if root is None or has_pip:
        return []
    return [f"! 当前 Python 环境缺少 pip，pion-agent update 会失败。请运行 {sys.executable} -m ensurepip"]


def _api_diagnostics(home: Home, config: Config) -> list[str]:
    api = config.api
    if not api.enabled:
        return ["OpenAI 兼容入口：未启用"]

    host = f"[{api.host}]" if ":" in api.host else api.host
    lines = [f"OpenAI 兼容入口：监听配置 {host}:{api.port}"]
    try:
        loopback = ip_address(api.host).is_loopback
    except ValueError:
        loopback = api.host.lower().rstrip(".") == "localhost"
    if not loopback:
        lines.append("! OpenAI 兼容入口配置的监听地址不是回环地址，请限制网络访问。")
    try:
        count = len(ApiKeyStore(home.api_keys_file).list())
    except UserFacingError as error:
        lines.append(f"✗ {error}")
    else:
        lines[0] += f"，密钥数量：{count}"
        if count == 0:
            lines.append("! 请运行 pion-agent api-keys create <名字> 创建访问密钥。")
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
    lines = ["插件"]
    plugin_env = set()
    if config.plugins_enabled:
        lines.append("doctor 会按启动流程加载已启用的插件。")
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
                lines.append(f"✗ 插件 {name}：已启用但未找到")
            elif result is None:
                lines.append(f"! 插件 {name}：重启后加载")
            elif result.ok:
                lines.append(f"✓ 插件 {name}：已加载")
            else:
                lines.append(f"✗ 插件 {name}：加载失败：{result.problem}")
            if item is not None and item.manifest is not None:
                missing = [key for key in item.manifest.env if not env.get(key)]
                if missing:
                    lines.append(f"! 插件 {name} 在 .env 中缺少：{'、'.join(missing)}")
    else:
        lines.append("没有启用插件")
    failures = (
        runtime._services["hooks"].failures()[-5:]
        if runtime is not None else await _gateway_hook_failures(home)
    )
    if failures:
        lines.append("最近的钩子失败")
        lines.extend(f"! {source} · {point}：{detail}" for source, point, detail in failures)
    return lines, plugin_env


async def _mcp_diagnostics(
    home: Home, config: Config, secrets: dict[str, str], plugin_env: set[str],
) -> list[str]:
    lines = ["MCP"]
    if not config.mcp_servers:
        return [*lines, "没有配置 MCP 服务器"]
    limit = asyncio.Semaphore(4)

    async def check(server):
        if not server.enabled:
            return f"  {server.name}：已停用"
        async with limit:
            status = await probe(
                server, secrets=secrets, home=home,
                child_env=lambda: child_environment(home, config, secrets, {"plugin_env": plugin_env}),
            )
        if status.state == "connected":
            return f"✓ MCP {status.name}：已连接，{len(status.tools)} 个工具"
        return f"✗ MCP {status.name}：失败：{status.detail}"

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
    lines = ["浏览器"]
    installed = BrowserManager.installed()
    if installed:
        lines.append("✓ Playwright 已安装")
    lines.append(f"! {browser_reason}" if browser_reason else "✓ Chromium 可执行文件存在")
    if sys.platform == "linux" and executable is not None:
        missing = _missing_chromium_libraries(executable)
        if missing:
            lines.append(f"! Chromium 缺少系统依赖：{'、'.join(missing)}。{INSTALL_CHROMIUM_DEPS}")
    if not installed:
        lines.append("  然后运行 playwright install chromium")
    if config.browser_persist_login:
        lines.append(f"! 登录状态文件：{home.browser_state_file}，请按登录凭据保管")
    return lines


def _media_diagnostics(config: Config, secrets: dict[str, str]) -> list[str]:
    lines = ["图像与语音"]
    for purpose, ref in (
        ("image", config.image_model),
        ("transcription", config.transcription_model),
        ("speech", config.speech_model),
    ):
        if ref is None:
            lines.append(f"{purpose}：未配置")
            continue
        if purpose == "transcription" and ref.provider == LOCAL_TRANSCRIPTION_PROVIDER:
            lines.append(
                f"✓ transcription：本地 faster-whisper（{ref.model}）" if local_whisper_installed()
                else f"! transcription：{LOCAL_INSTALL_HINT}"
            )
            continue
        provider = config.providers.get(ref.provider)
        name = f"{ref.provider}/{ref.model}"
        if provider is None:
            lines.append(f"! {purpose}：已配置但服务商不存在（{name}）")
        elif not secrets.get(provider.api_key_env):
            lines.append(f"! {purpose}：已配置但服务商密钥缺失（{name}）")
        else:
            lines.append(f"✓ {purpose}：已配置（{name}）")
    if config.voice_auto_reply != "off" and config.speech_model is None:
        lines.append("! 自动语音回复已开启，但未配置 speech")
    return lines


def _kanban_diagnostics(home: Home, config: Config) -> list[str]:
    lines = ["看板", f"  本 profile 的 kanban_dispatch={str(config.kanban_dispatch).lower()}"]
    ready = False
    try:
        slugs = boards.list_boards(home)
        held = gateway_pid(home.kanban_dir / ".dispatcher.lock") is not None
        lines.append(f"  调度锁：{'已持有' if held else '未持有'}")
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
                        lines.append(f"! {slug} #{task.id} 的受让人不存在：{task.assignee}")
        if ready and not held:
            lines.append("! 没有网关在调度")
    except (UserFacingError, OSError, sqlite3.Error):
        lines.append("! 无法完整检查调度锁或看板数据，请检查目录权限与数据库状态")
    return lines


async def _diagnose(home: Home, *, runtime: "Runtime | None" = None) -> tuple[int, list[str]]:
    lines = []
    config = None
    secrets = {}
    try:
        home.ensure()
        with TemporaryFile(dir=home.root) as file:
            file.write(b"ok")
        lines.append("✓ 主目录可写")
    except OSError:
        lines.append("✗ 主目录不可写，请检查目录权限和磁盘空间")

    try:
        config = load_config(home)
    except UserFacingError as error:
        lines.append(f"✗ config.yaml 无法加载：{error}")
    else:
        lines.append("✓ config.yaml 可解析")
        lines.extend(f"! {warning}" for warning in unknown_config_warnings(config))
        try:
            secrets = load_secrets(home)
        except UserFacingError as error:
            lines.append(f"✗ 无法加载密钥：{error}")
        else:
            try:
                primary, *_ = resolve_chat_models(config, secrets)
            except UserFacingError as error:
                lines.append(f"✗ 对话模型配置：{error}")
                lines.append("✗ 模型连通检查：请先补全对话模型配置和密钥")
            else:
                lines.append("✓ 对话模型已配置且密钥存在")
                try:
                    await probe_model(primary, "好")
                except LLMError as error:
                    lines.append(f"✗ 模型连通检查：{error.user_message}")
                else:
                    lines.append("✓ 模型连通")

            lines.extend(await _channel_diagnostics(home, config, secrets))

    try:
        owners = Identity(home.pairing_dir).owners()
    except UserFacingError as error:
        lines.append(f"✗ 无法检查主人身份：{error}")
    else:
        lines.append("✓ 已指定主人" if owners else "! 还没有指定主人")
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
    path = home.console_socket
    active = path.is_socket() and await gateway_running(path)
    if config is None:
        lines.append("网关：运行中" if active else "网关：未运行")
    else:
        cron_lines = _cron_diagnostics(home, config, gateway_active=active)
        status |= int(any(line.startswith("✗") for line in cron_lines))
        lines.extend(cron_lines)
        lines.extend(await asyncio.to_thread(_kanban_diagnostics, home, config))
    lines.extend(_profile_diagnostics(home))
    lines.extend(await asyncio.to_thread(_service_diagnostics, home))
    lines.append(await asyncio.to_thread(_version_line, home))
    lines.extend(_pip_diagnostics(root=selfupdate.install_root(), has_pip=find_spec("pip") is not None))
    return status, lines


async def run_doctor(runtime: "Runtime") -> tuple[int, list[str]]:
    return await _diagnose(runtime.home, runtime=runtime)


async def run(home: Home, *, check_update: bool = False) -> int:
    status, lines = await _diagnose(home)
    if check_update:
        lines.append(await asyncio.to_thread(doctor_line, home))
    for line in lines:
        print(" ".join(line.splitlines()))
    return status
