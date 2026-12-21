"""用 Python 脚本组合工具调用，隔离边界仍是专用主机。"""

import asyncio
import codecs
import json
import os
import re
import secrets
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from pion_agent.tools.code_child import stub_source
from pion_agent.tools.registry import (
    MAX_RESULT_CHARS,
    Tool,
    ToolContext,
    ToolRegistry,
    toolsets_for_turn,
)
from pion_agent.tools.terminal import filtered_environment, stop_process_group

SCRIPT_TOOLSETS = frozenset({"terminal", "file", "web"})
_SOCKET_LIMIT = 103
_REQUEST_LIMIT = 1024 * 1024


@contextmanager
def _script_directory() -> Iterator[Path]:
    with TemporaryDirectory(prefix="pion-code-") as directory:
        root = Path(directory)
        if len(os.fsencode(root / "tools.sock")) <= _SOCKET_LIMIT:
            yield root
            return
    with TemporaryDirectory(prefix="pion-code-", dir="/tmp") as directory:
        yield Path(directory)


class _Output:
    def __init__(self, limit: int, secret_values: list[str]):
        self.limit = limit
        self.head = ""
        self.tail = ""
        self.total = 0
        self.redacted_total = 0
        self._pending = ""
        self._overlap = max(map(len, secret_values), default=1) - 1
        self._pattern = re.compile("|".join(map(re.escape, secret_values))) if secret_values else None
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def feed(self, data: bytes, *, final: bool = False) -> None:
        text = self._decoder.decode(data, final=final)
        self.total += len(text)
        text = self._pending + text
        end = len(text) if final else max(0, len(text) - self._overlap)
        if self._pattern is not None and end:
            parts = []
            start = 0
            for match in self._pattern.finditer(text):
                if match.start() >= end:
                    break
                parts.extend((text[start:match.start()], "***"))
                start = match.end()
            end = max(start, end)
            parts.append(text[start:end])
            chunk = "".join(parts)
        else:
            chunk = text[:end]
        self._pending = text[end:]
        self.redacted_total += len(chunk)
        head_limit = self.limit // 2
        self.head += chunk[:head_limit - len(self.head)]
        self.tail = (self.tail + chunk)[-self.limit:]

    def stdout(self, error: str = "") -> str:
        # JSON 转义也计入注册表的长度限制，预留状态、计数和耗时字段。
        budget = MAX_RESULT_CHARS - len(json.dumps(error, ensure_ascii=False)) - 256
        if max(self.total, self.redacted_total) <= self.limit and len(
            json.dumps(self.tail, ensure_ascii=False)
        ) <= budget:
            return self.tail

        def preview(size: int) -> str:
            head = size // 2
            tail = size - head
            marker = f"\n[输出已截断，共 {self.total} 字符]\n"
            return self.head[:head] + marker + (self.tail[-tail:] if tail else "")

        low, high = 0, min(self.limit, self.redacted_total)
        while low < high:
            size = (low + high + 1) // 2
            if len(json.dumps(preview(size), ensure_ascii=False)) <= budget:
                low = size
            else:
                high = size - 1
        return preview(low)


class _ScriptProcess(asyncio.SubprocessProtocol):
    def __init__(self, ctx: ToolContext, token: str):
        values = sorted(ctx.redaction_values | {token}, key=len, reverse=True)
        self.stdout = _Output(min(ctx.config.code_max_output_chars, MAX_RESULT_CHARS), values)
        self.stderr = _Output(2000, values)
        self.exited = asyncio.Event()
        self.closed = asyncio.Event()

    def pipe_data_received(self, fd: int, data: bytes) -> None:
        (self.stdout if fd == 1 else self.stderr).feed(data)

    def pipe_connection_lost(self, fd: int, exc: Exception | None) -> None:
        (self.stdout if fd == 1 else self.stderr).feed(b"", final=True)

    def process_exited(self) -> None:
        # 孙进程可能仍持有管道写端，脚本退出不依赖 EOF。
        self.exited.set()

    def connection_lost(self, exc: Exception | None) -> None:
        self.closed.set()

    async def stop(self, transport: asyncio.SubprocessTransport) -> None:
        try:
            await stop_process_group(transport.get_pid())
            await self.exited.wait()
            with suppress(TimeoutError):
                await asyncio.wait_for(self.closed.wait(), 0.1)
        finally:
            transport.close()
        await self.closed.wait()


class _ToolSocket:
    def __init__(self, registry: ToolRegistry, ctx: ToolContext, timer: asyncio.Timeout):
        self.registry = registry
        self.ctx = ctx
        self.timer = timer
        allowed = toolsets_for_turn(ctx.turn, ctx.config, registry) & SCRIPT_TOOLSETS
        self.allowed = allowed
        self.names = [schema["function"]["name"] for schema in registry.schemas(ctx, allowed)]
        self.token = secrets.token_hex(32)
        self.calls = 0
        self.lock = asyncio.Lock()
        self.clients: dict[asyncio.Task, asyncio.StreamWriter] = {}
        self.closing = False

    def connect(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.closing:
            writer.transport.abort()
            return
        task = asyncio.create_task(self._serve(reader, writer))
        self.clients[task] = writer
        task.add_done_callback(self.clients.pop)

    async def close(self) -> None:
        self.closing = True
        clients = list(self.clients.items())
        for task, writer in clients:
            writer.transport.abort()
            task.cancel()
        await asyncio.gather(*(task for task, _ in clients), return_exceptions=True)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                request = json.loads(await reader.readline())
                response = await self._dispatch(request)
            except (ValueError, RecursionError):
                response = {"error": "工具请求必须是有效的单行 JSON 对象"}
            writer.write((json.dumps(response) + "\n").encode("utf-8"))
            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    async def _dispatch(self, request: object) -> dict[str, str]:
        if not isinstance(request, dict):
            return {"error": "工具请求必须是 JSON 对象"}
        token = request.get("token")
        if not isinstance(token, str) or not secrets.compare_digest(
            token.encode("utf-8", errors="surrogatepass"), self.token.encode("ascii")
        ):
            return {"error": "工具请求令牌无效"}
        name, arguments = request.get("tool"), request.get("arguments")
        if not isinstance(name, str) or name not in self.names:
            return {"error": f"工具在本轮脚本中不可用：{name}"}
        if not isinstance(arguments, dict):
            return {"error": "工具参数必须是 JSON 对象"}

        async with self.lock:
            if self.calls >= self.ctx.config.code_max_tool_calls:
                return {"error": "已达脚本工具调用次数上限"}
            loop = asyncio.get_running_loop()
            deadline = self.timer.when()
            call_started = loop.time()
            if deadline is None or deadline <= call_started or self.ctx.cancel.is_set():
                return {"error": "脚本已停止"}
            self.calls += 1
            self.timer.reschedule(None)
            try:
                result = await self.registry.dispatch(
                    name, json.dumps(arguments), self.ctx, self.allowed,
                )
            finally:
                # 计时器可能已经随父轮退出而失效。
                with suppress(RuntimeError):
                    self.timer.reschedule(loop.time() + deadline - call_started)
            return {"result": result}


async def _wait(process: _ScriptProcess, cancel: asyncio.Event) -> bool:
    exited = asyncio.create_task(process.exited.wait())
    cancelled = asyncio.create_task(cancel.wait())
    try:
        await asyncio.wait((exited, cancelled), return_when=asyncio.FIRST_COMPLETED)
        return cancel.is_set()
    finally:
        exited.cancel()
        cancelled.cancel()


async def _run(source: str, ctx: ToolContext, registry: ToolRegistry) -> dict:
    loop = asyncio.get_running_loop()
    started = loop.time()
    timer = asyncio.timeout(None)
    tools = _ToolSocket(registry, ctx, timer)
    process = _ScriptProcess(ctx, tools.token)
    transport = None
    status, error = "ok", ""
    try:
        with _script_directory() as root:
            script = root / "script.py"
            script.write_text(source, encoding="utf-8")
            (root / "pion_tools.py").write_text(stub_source(tools.names), encoding="utf-8")
            socket = root / "tools.sock"
            server = await asyncio.start_unix_server(tools.connect, path=socket, limit=_REQUEST_LIMIT)
            try:
                env = filtered_environment(ctx)
                env.update(
                    PION_AGENT_CODE_SOCKET=str(socket),
                    PION_AGENT_CODE_TOKEN=tools.token,
                    PYTHONPATH=os.pathsep.join(filter(None, (str(root), env.get("PYTHONPATH")))),
                )
                async with timer:
                    if ctx.cancel.is_set():
                        status, error = "cancelled", "脚本已取消"
                    else:
                        timer.reschedule(loop.time() + ctx.config.code_timeout)
                        launch = asyncio.create_task(loop.subprocess_exec(
                            lambda: process, sys.executable, "-u", "-B", str(script),
                            cwd=ctx.config.terminal_cwd or Path.home(), env=env,
                            stdin=asyncio.subprocess.DEVNULL, start_new_session=True,
                        ))
                        try:
                            transport, _ = await asyncio.shield(launch)
                        except asyncio.CancelledError:
                            transport, _ = await launch
                            raise
                        if await _wait(process, ctx.cancel):
                            status, error = "cancelled", "脚本已取消"
            finally:
                server.close()

                async def cleanup() -> None:
                    if transport is None:
                        await tools.close()
                    else:
                        await asyncio.gather(tools.close(), process.stop(transport))
                    await server.wait_closed()

                cleaning = asyncio.create_task(cleanup())
                try:
                    await asyncio.shield(cleaning)
                except asyncio.CancelledError:
                    await cleaning
                    raise
    except TimeoutError:
        status, error = "timeout", f"脚本运行超过 {ctx.config.code_timeout} 秒"
    except (OSError, ValueError) as exc:
        status, error = "error", f"无法运行脚本（{type(exc).__name__}）"

    if status == "ok" and transport is not None and transport.get_returncode() != 0:
        status = "error"
        error = f"脚本退出，状态码 {transport.get_returncode()}\n{process.stderr.tail}"
    result = {
        "status": status,
        "output": process.stdout.stdout(error),
        "tool_calls": tools.calls,
        "seconds": loop.time() - started,
    }
    if error:
        result["error"] = error
    return result


def make_tool(registry: ToolRegistry) -> Tool:
    async def execute_code(args: dict, ctx: ToolContext) -> dict:
        source = args.get("code")
        if not isinstance(source, str) or not source.strip():
            return {
                "status": "error", "output": "", "tool_calls": 0, "seconds": 0,
                "error": "code 必须是非空的 Python 源码字符串",
            }
        return await _run(source, ctx, registry)

    return Tool(
        name="execute_code",
        toolset="code_execution",
        description=(
            "Run Python to combine available terminal, file, and web tools. "
            "Import tool functions from pion_tools and print the final result. "
            "This tool runs on the host with no sandbox isolation."
        ),
        parameters={
            "type": "object",
            "properties": {"code": {"type": "string"}},
            "required": ["code"],
        },
        handler=execute_code,
    )
