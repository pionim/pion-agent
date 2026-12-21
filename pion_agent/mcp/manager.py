"""管理 MCP 会话。官方 SDK 是顶层包 mcp，此模块按需绝对导入。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import stat
from collections.abc import Callable, Iterable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Literal

from pion_agent.apikeys import redactable_values
from pion_agent.errors import UserFacingError
from pion_agent.mcp.config import _VARIABLE, McpServerConfig, resolve_values
from pion_agent.mcp.naming import server_suffixes, tool_name
from pion_agent.tools.registry import Tool, ToolRegistry

logger = logging.getLogger(__name__)

_INSTALL = "需要安装：pip install 'pion-agent[mcp]'"
_FIRST_CONNECT_WAIT = 10.0
_RECONNECT_INITIAL = 1.0
_RECONNECT_MAX = 60.0
_TERMINATE_TIMEOUT = 5.0
_HEALTH_INTERVAL = 5.0
_LOG_LIMIT = 1024 * 1024
_MESSAGE_LIMIT = 32 * 1024 * 1024
_TOOL_LIMIT = 200

_in_mcp = ContextVar("pion_mcp_client_logging", default=False)


def _sdk_log_filter(record: logging.LogRecord) -> bool:
    # SDK 在 DEBUG 和异常日志中会附上 URL、协议消息或服务器原始输出。
    return not _in_mcp.get()


def _protect_sdk_logs() -> None:
    prefixes = {"mcp", "mcp_types", "httpx2", "httpcore2"}
    for name in ("connection", "http11", "http2", "proxy", "socks"):
        # httpcore2 可以在第一次请求时延迟创建这些日志器。
        logging.getLogger(f"httpcore2.{name}").addFilter(_sdk_log_filter)
    for name, obj in logging.Logger.manager.loggerDict.copy().items():
        if name.partition(".")[0] in prefixes and isinstance(obj, logging.Logger):
            obj.addFilter(_sdk_log_filter)


@dataclass(frozen=True)
class ServerStatus:
    name: str
    state: Literal["disabled", "connecting", "connected", "failed"]
    detail: str
    tools: tuple[str, ...]


@dataclass(frozen=True)
class ProbedTool:
    original_name: str
    registered_name: str
    description: str


@dataclass(frozen=True)
class ProbeResult(ServerStatus):
    tool_details: tuple[ProbedTool, ...]


@dataclass
class _Server:
    config: McpServerConfig
    status: ServerStatus
    name_suffix: str
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    first_wait: asyncio.Task[None] | None = None
    startup: asyncio.Timeout | None = None
    registered: tuple[str, ...] = ()
    probed_tools: tuple[ProbedTool, ...] = ()


def _redaction(values) -> re.Pattern:
    return re.compile("|".join(map(re.escape, sorted(set(values) - {""}, key=len, reverse=True)))
                      or r"(?!)")


async def _write_stderr(reader, path, secrets) -> None:
    values = {value.encode() for value in secrets if value}
    pattern = re.compile(b"|".join(map(re.escape, sorted(values, key=len, reverse=True))) or b"(?!)")
    overlap = max(map(len, values), default=1) - 1
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchmod(directory, 0o700)
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(path.name, flags, 0o600, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, "wb") as log:
        info = os.fstat(log.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("MCP 日志路径必须是普通文件")
        os.fchmod(log.fileno(), 0o600)
        log.seek(info.st_size)

        def write(data):
            while data:
                size = _LOG_LIMIT - log.tell()
                if size <= 0:
                    log.seek(0)
                    log.truncate()
                    size = _LOG_LIMIT
                log.write(data[:size])
                data = data[size:]
            log.flush()

        pending = b""
        while chunk := await reader.read(16384):
            pending += chunk
            end = max(0, len(pending) - overlap)
            if not end:
                continue
            # 保留可能跨块的密钥，已经匹配的完整密钥一次写入替换文字。
            cursor = 0
            for match in pattern.finditer(pending):
                if match.start() >= end:
                    break
                write(pending[cursor:match.start()] + b"***")
                cursor = match.end()
            end = max(cursor, end)
            write(pending[cursor:end])
            pending = pending[end:]
        write(pattern.sub(b"***", pending))


async def _stop_process(process) -> None:
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        async with asyncio.timeout(_TERMINATE_TIMEOUT):
            await process.wait()
    except TimeoutError:
        pass
    # 主进程可以先退出，但同一进程组内的子进程仍可能持有管道。
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    await process.wait()


async def _discard_stdout(reader) -> None:
    while await reader.read(16384):
        pass


@asynccontextmanager
async def _stdio(config, env, home, secrets, lost):
    import anyio
    from mcp.shared.message import SessionMessage
    from mcp.types import jsonrpc_message_adapter

    incoming, reader = anyio.create_memory_object_stream(0)
    writer, outgoing = anyio.create_memory_object_stream(0)
    home.ensure()
    process = await asyncio.create_subprocess_exec(
        config.command, *config.args, env=env, start_new_session=True, limit=_MESSAGE_LIMIT,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )

    async def read_stdout():
        async with incoming:
            try:
                while line := await process.stdout.readline():
                    try:
                        message = jsonrpc_message_adapter.validate_json(line, by_name=False)
                    except ValueError:
                        # 启动脚本误写标准输出时仍可继续握手。
                        continue
                    await incoming.send(SessionMessage(message))
            except (OSError, ValueError, anyio.ClosedResourceError, anyio.BrokenResourceError):
                pass
            finally:
                lost.set()

    async def write_stdin():
        async with outgoing:
            try:
                async for message in outgoing:
                    data = message.message.model_dump_json(by_alias=True, exclude_unset=True)
                    process.stdin.write(data.encode() + b"\n")
                    await process.stdin.drain()
            except OSError:
                lost.set()

    async def log_stderr():
        try:
            await _write_stderr(process.stderr, home.logs_dir / f"mcp-{config.name}.log", secrets)
        except (OSError, ValueError):
            logger.warning("无法写入 MCP 服务器 %s 的标准错误日志", config.name)
            while await process.stderr.read(16384):
                pass

    tasks = [asyncio.create_task(read_stdout()), asyncio.create_task(write_stdin())]
    log_task = asyncio.create_task(log_stderr())
    try:
        yield reader, writer
    finally:
        lost.set()
        process.stdin.close()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # 保持读管道畅通，确保退出时能收齐 stderr，并避免 wait 等待 EOF。
        drain = asyncio.create_task(_discard_stdout(process.stdout))
        try:
            await _stop_process(process)
        finally:
            drain.cancel()
            await asyncio.gather(drain, log_task, return_exceptions=True)
            reader.close()
            writer.close()


@asynccontextmanager
async def _http(config, headers, lost):
    import httpx2
    from mcp.client.streamable_http import streamable_http_client

    class SessionClient(httpx2.AsyncClient):
        async def send(self, request, **kwargs):
            if request.method == "DELETE":
                # 服务器关停或失联时，结束本地会话只为远端清理等待一小段时间。
                async with asyncio.timeout(1):
                    return await super().send(request, **kwargs)
            response = await super().send(request, **kwargs)
            if (response.status_code == 404 and "mcp-session-id" in request.headers
                    and "mcp-session-id" not in response.headers):
                lost.set()
            return response

    async with (
        SessionClient(
            headers=headers, timeout=httpx2.Timeout(config.timeout, connect=config.connect_timeout),
            trust_env=False,
        ) as client,
        streamable_http_client(config.url, http_client=client) as transport,
    ):
        yield transport


async def _selected_tools(session, config):
    from mcp.types import PaginatedRequestParams

    include = None if config.include is None else set(config.include)
    exclude = set(config.exclude)
    missing = (include or set()) | exclude
    tools = {}
    cursors = set()
    cursor = None
    capped = False
    while True:
        page = await session.list_tools(params=PaginatedRequestParams(cursor=cursor) if cursor else None)
        for tool in page.tools:
            missing.discard(tool.name)
            if tool.name in exclude or (include is not None and tool.name not in include):
                continue
            if tool.name in tools:
                continue
            if len(tools) >= _TOOL_LIMIT:
                capped = True
            else:
                tools[tool.name] = tool
        cursor = page.next_cursor
        if not cursor or (capped and not missing):
            break
        if cursor in cursors:
            raise ValueError("工具列表分页游标重复")
        cursors.add(cursor)
    if capped:
        logger.warning("MCP 服务器 %s 的工具超过 %d 个，已限制登记数量", config.name, _TOOL_LIMIT)
    return list(tools.values()), missing


def _binary_size(data: str) -> int:
    # Base64 以四字符表示三个字节，末尾的 = 是填充。
    return max(0, len(data) * 3 // 4 - (len(data) - len(data.rstrip("="))))


def _render_result(result) -> str:
    lines = []
    for block in result.content:
        match block.type:
            case "text":
                lines.append(block.text)
            case "image" | "audio":
                lines.append(f"[{block.type}: {block.mime_type}, {_binary_size(block.data)} bytes]")
            case "resource":
                resource = block.resource
                if hasattr(resource, "blob"):
                    size = _binary_size(resource.blob)
                else:
                    size = len(resource.text.encode())
                lines.append(f"[resource: {resource.mime_type or 'application/octet-stream'}, {size} bytes]")
            case "resource_link":
                lines.append(f"[resource: {block.mime_type or 'application/octet-stream'}, {block.size or 0} bytes]")
    if not lines and result.structured_content is not None:
        return json.dumps(result.structured_content, ensure_ascii=False)
    return "\n".join(lines)


class McpManager:
    def __init__(
        self, home, registry: ToolRegistry, *, secrets: Mapping[str, str],
        child_env: Callable[[], dict[str, str]],
    ):
        self._home = home
        self._registry = registry
        self._secrets = secrets
        self._child_env = child_env
        self._servers: dict[str, _Server] = {}
        self._workers: dict[str, asyncio.Task] = {}
        self._closing = asyncio.Event()

    async def apply(self, servers: Mapping[str, McpServerConfig]) -> None:
        suffixes = server_suffixes(name for name, config in servers.items() if config.enabled)
        for name, server in list(self._servers.items()):
            if servers.get(name) != server.config or suffixes.get(name, "") != server.name_suffix:
                self._retire(server)
                del self._servers[name]
        for name, config in servers.items():
            if name not in self._servers:
                self._start(config, name_suffix=suffixes.get(name, ""))

    def _start(self, config: McpServerConfig, *, name_suffix: str, retry: bool = True) -> None:
        name = config.name
        status = (ServerStatus(name, "connecting", "正在连接", ()) if config.enabled
                  else ServerStatus(name, "disabled", "已停用", ()))
        server = self._servers[name] = _Server(config, status, name_suffix)
        previous = self._workers.get(name)
        if config.enabled:
            task = asyncio.create_task(self._run(server, previous, retry))
            self._workers[name] = task

            def discard(finished):
                if self._workers.get(name) is finished:
                    del self._workers[name]

            task.add_done_callback(discard)
        else:
            server.ready.set()

    def _unregister(self, server: _Server) -> None:
        for name in server.registered:
            self._registry.unregister(name)
        server.registered = ()

    def _retire(self, server: _Server) -> None:
        server.stop.set()
        server.ready.set()
        self._unregister(server)
        if server.startup is not None and not server.startup.expired():
            server.startup.reschedule(asyncio.get_running_loop().time())

    async def wait_ready(self, timeout: float) -> None:
        pending = [server.ready.wait() for server in self._servers.values()]
        pending.extend(asyncio.shield(task) for name, task in self._workers.items()
                       if name not in self._servers or not self._servers[name].config.enabled)
        async with asyncio.timeout(timeout):
            await asyncio.gather(*pending)

    def first_connection_tasks(self) -> list[asyncio.Task[None]]:
        pending = []
        for server in self._servers.values():
            if server.ready.is_set():
                continue
            if server.first_wait is not None and server.first_wait.done():
                # 每台服务器只等一次：等过了上限仍没结果的，后面的对话不再为它停留。
                continue
            if server.first_wait is None:
                deadline = asyncio.get_running_loop().time() + min(
                    _FIRST_CONNECT_WAIT, server.config.connect_timeout,
                )
                if server.startup is not None and (startup_deadline := server.startup.when()) is not None:
                    deadline = min(deadline, startup_deadline)
                server.first_wait = asyncio.create_task(self._wait_first_result(server, deadline))
            pending.append(server.first_wait)
        return pending

    async def _wait_first_result(self, server: _Server, deadline: float) -> None:
        try:
            async with asyncio.timeout_at(deadline):
                await server.ready.wait()
        except TimeoutError:
            if not server.ready.is_set():
                logger.warning("等待 MCP 首次连接超时，对话将使用当前已登记的工具")

    def status(self) -> list[ServerStatus]:
        return [self._servers[name].status for name in sorted(self._servers)]

    async def close(self) -> None:
        self._closing.set()
        await self.apply({})
        await asyncio.gather(*(asyncio.shield(task) for task in self._workers.values()))
        self._closing.clear()

    async def _run(self, server, previous, retry):
        if previous is not None:
            await previous
        name = server.config.name
        delay = _RECONNECT_INITIAL
        token = _in_mcp.set(True)
        try:
            while not server.stop.is_set():
                # 重连期间保留失败信息，等待者可读到最近一次诊断。
                detail = "连接已断开"
                try:
                    await self._connect(server, retry)
                    if server.stop.is_set() or not retry:
                        return
                except ImportError:
                    server.status = ServerStatus(name, "failed", _INSTALL, ())
                    return
                except UserFacingError as error:
                    detail = str(error)
                except TimeoutError:
                    detail = "连接 MCP 服务器超时"
                except Exception:  # noqa: BLE001 — 隔离单个服务器与 SDK 传输的故障。
                    detail = ("连接已断开" if server.status.state == "connected" else
                              "无法连接 MCP 服务器，请检查服务器配置和日志")
                finally:
                    self._unregister(server)
                if server.stop.is_set():
                    return
                if server.status.state == "connected":
                    delay = _RECONNECT_INITIAL
                server.status = ServerStatus(name, "failed", detail, ())
                server.ready.set()
                if not retry:
                    return
                with suppress(TimeoutError):
                    async with asyncio.timeout(delay):
                        await server.stop.wait()
                delay = min(delay * 2, _RECONNECT_MAX)
        finally:
            server.ready.set()
            _in_mcp.reset(token)

    async def _connect(self, server, retry):
        import httpx2
        from mcp import ClientSession
        from mcp.client.sse import sse_client

        _protect_sdk_logs()
        config = server.config
        env = resolve_values(config.env, self._secrets)
        headers = resolve_values(config.headers, self._secrets)
        confidential = {*env.values(), *headers.values()}
        confidential.update(
            self._secrets[name] for value in (*config.env.values(), *config.headers.values())
            for name in _VARIABLE.findall(value)
        )
        if config.url and "?" in config.url:
            confidential.add(config.url)
        confidential = redactable_values(confidential)
        redact = _redaction(confidential)
        lost = asyncio.Event()
        pending: set[asyncio.Task] = set()
        async with asyncio.timeout(config.connect_timeout) as startup:
            server.startup = startup
            try:
                async with AsyncExitStack() as stack:
                    if config.transport == "stdio":
                        transport = _stdio(config, self._child_env() | env, self._home, confidential, lost)
                    elif config.transport == "sse":
                        def http_client(**kwargs):
                            return httpx2.AsyncClient(trust_env=False, **kwargs)

                        transport = sse_client(config.url, headers=headers, httpx_client_factory=http_client)
                    else:
                        transport = _http(config, headers, lost)
                    read, write = await stack.enter_async_context(transport)
                    session = await stack.enter_async_context(ClientSession(read, write))
                    await session.initialize()
                    tools, missing = await _selected_tools(session, config)
                    if missing:
                        logger.warning("MCP 服务器 %s 的筛选项没有匹配工具：%s",
                                       config.name, redact.sub("***", ", ".join(sorted(missing))))
                    startup.reschedule(None)
                    server.startup = None
                    server.registered = self._register(server, session, tools, lost, redact, pending)
                    if not retry:
                        server.probed_tools = tuple(
                            ProbedTool(
                                redact.sub("***", tool.name), redact.sub("***", name),
                                next(iter(redact.sub("***", tool.description or "")[:1024].splitlines()), ""),
                            )
                            for tool, name in zip(tools, server.registered, strict=True)
                        )
                    server.status = ServerStatus(config.name, "connected", "已连接", server.registered)
                    server.ready.set()
                    if not retry:
                        return
                    try:
                        await self._monitor(server, session, lost)
                        if server.stop.is_set():
                            await self._drain_calls(pending)
                    finally:
                        lost.set()
                        self._unregister(server)
            finally:
                server.startup = None

    async def _monitor(self, server, session, lost):
        async def connection_lost():
            if server.config.transport == "stdio":
                await lost.wait()
            else:
                while not lost.is_set():
                    try:
                        async with asyncio.timeout(_HEALTH_INTERVAL):
                            await lost.wait()
                    except TimeoutError:
                        async with asyncio.timeout(_HEALTH_INTERVAL):
                            await session.send_ping()

        async with asyncio.TaskGroup() as tasks:
            stop_task = tasks.create_task(server.stop.wait())
            check_task = tasks.create_task(connection_lost())
            _, waiting = await asyncio.wait((stop_task, check_task), return_when=asyncio.FIRST_COMPLETED)
            for task in waiting:
                task.cancel()

    async def _drain_calls(self, pending):
        if not pending or self._closing.is_set():
            return
        stop = asyncio.create_task(self._closing.wait())
        drained = asyncio.gather(*(asyncio.shield(task) for task in pending), return_exceptions=True)
        try:
            await asyncio.wait((stop, drained), return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop.cancel()
            drained.cancel()
            await asyncio.gather(stop, drained, return_exceptions=True)

    def _register(self, server, session, tools, lost, redact, pending):
        config = server.config
        taken: set[str] = set()
        names = []
        try:
            for tool in tools:
                name = tool_name(config.name, tool.name, taken, server_suffix=server.name_suffix)
                parameters = dict(tool.input_schema)
                parameters["type"] = "object"
                if not isinstance(parameters.get("properties"), dict):
                    parameters["properties"] = {}
                required = parameters.get("required")
                if required is not None and (
                    not isinstance(required, list) or not all(isinstance(key, str) for key in required)
                ):
                    parameters.pop("required")
                self._registry.register(Tool(
                    name, f"mcp:{config.name}", redact.sub("***", tool.description or "")[:1024],
                    parameters, self._handler(server, session, tool.name, lost, redact, pending),
                    read_only=bool(tool.annotations and tool.annotations.read_only_hint),
                ))
                names.append(name)
                taken.add(name)
        except Exception:
            for name in names:
                self._registry.unregister(name)
            raise
        return tuple(names)

    def _handler(self, server, session, name, lost, redact, pending):
        from mcp.shared.exceptions import MCPError
        from mcp.types import CONNECTION_CLOSED

        config = server.config
        disconnected = f"MCP server {config.name} is not connected"

        async def call(args, ctx):
            if lost.is_set() or server.stop.is_set():
                return {"error": disconnected}
            task = asyncio.create_task(invoke(args))
            pending.add(task)
            task.add_done_callback(pending.discard)
            try:
                async with asyncio.timeout(config.timeout):
                    return await asyncio.shield(task)
            except TimeoutError:
                # SDK 发出取消通知时可能还要等待传输，工具调用者可以立即继续。
                task.cancel()
                return {"error": "MCP 工具调用超时"}
            except asyncio.CancelledError:
                task.cancel()
                raise

        async def invoke(args):
            token = _in_mcp.set(True)
            try:
                result = await session.call_tool(name, args)
                rendered = _render_result(result)
            except TimeoutError:
                return {"error": "MCP 工具调用超时"}
            except MCPError as error:
                if lost.is_set() or error.code == CONNECTION_CLOSED:
                    lost.set()
                    self._unregister(server)
                    return {"error": disconnected}
                return {"error": "MCP 服务器拒绝了工具调用"}
            except Exception:  # noqa: BLE001 — SDK 异常可能含远端回复或密钥，不向调用者透传。
                return {"error": "MCP 工具调用失败"}
            finally:
                _in_mcp.reset(token)
            if result.is_error:
                return {"error": redact.sub("***", rendered) or "MCP 工具调用失败"}
            return rendered

        return call


async def probe(
    config: McpServerConfig, *, secrets, child_env, home, enabled_servers: Iterable[str] = (),
) -> ProbeResult:
    manager = McpManager(home, ToolRegistry(), secrets=secrets, child_env=child_env)
    suffixes = server_suffixes((*enabled_servers, config.name))
    manager._start(config, name_suffix=suffixes.get(config.name, ""), retry=False)
    try:
        worker = manager._workers.get(config.name)
        if worker is not None:
            await asyncio.shield(worker)
        server = manager._servers[config.name]
        status = server.status
        return ProbeResult(status.name, status.state, status.detail, status.tools,
                           server.probed_tools if status.state == "connected" else ())
    finally:
        await manager.close()
