import asyncio
import codecs
import contextlib
import json
import logging
import os
import re
import signal
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from pion_agent.approval import ApprovalManager, detect
from pion_agent.config import (
    load_env_file,
    plugin_secret_names,
    secret_environment_names,
)
from pion_agent.tools.registry import MAX_RESULT_CHARS, Tool, ToolContext

logger = logging.getLogger(__name__)

_BUFFER_BYTES = 2 * 1024 * 1024
_HEAD_CHARS = 20_000
_TAIL_CHARS = 30_000
_ESCAPE = re.compile(r"[\x1b\x90\x98\x9b-\x9f]")
_ESCAPE_END = {
    "csi": re.compile(r"[@-~]"),
    "escape": re.compile(r"[0-~]"),
    "osc": re.compile(r"[\x07\x1b\x9c]"),
    "string": re.compile(r"[\x1b\x9c]"),
}
_ESCAPE_START = {
    "[": "csi", "]": "osc", "P": "string", "X": "string", "^": "string", "_": "string",
    "\x9b": "csi", "\x9d": "osc", "\x90": "string", "\x98": "string",
    "\x9e": "string", "\x9f": "string",
}


class _AnsiFilter:
    def __init__(self):
        self.state = "text"

    def strip(self, text: str) -> str:
        parts = []
        position = 0
        while position < len(text):
            if self.state == "text":
                match = _ESCAPE.search(text, position)
                if match is None:
                    parts.append(text[position:])
                    break
                parts.append(text[position:match.start()])
                code = match[0]
                self.state = "start" if code == "\x1b" else _ESCAPE_START.get(code, "text")
                position = match.end()
            elif self.state == "start":
                code = text[position]
                self.state = _ESCAPE_START.get(code, "escape" if " " <= code <= "/" else "text")
                position += 1
            elif self.state == "string_escape":
                self.state = "text" if text[position] == "\\" else "string"
                position += 1
            else:
                match = _ESCAPE_END[self.state].search(text, position)
                if match is None:
                    break
                self.state = "string_escape" if match[0] == "\x1b" else "text"
                position = match.end()
        return "".join(parts)


class _Output:
    def __init__(self, background: bool):
        self.head_limit = 0 if background else _HEAD_CHARS
        self.head = ""
        self.tail = bytearray()
        self.total_chars = 0
        self.total_bytes = 0
        self.dropped_lines = 0
        self.poll_cursor = 0

    def append(self, text: str) -> None:
        self.total_chars += len(text)
        self.head += text[:self.head_limit - len(self.head)]
        data = text.encode("utf-8")
        self.total_bytes += len(data)
        self.tail.extend(data)
        excess = len(self.tail) - (_BUFFER_BYTES - len(self.head) * 4)
        if excess > 0:
            while excess < len(self.tail) and self.tail[excess] & 0xc0 == 0x80:
                excess += 1
            self.dropped_lines += self.tail.count(b"\n", 0, excess)
            del self.tail[:excess]

    def foreground(self) -> dict:
        if self.total_chars <= _HEAD_CHARS + _TAIL_CHARS:
            text = self.tail.decode()
            if _fits_result(text):
                return {"output": text}
        return {
            "output": _truncate(
                self.head, self.tail[-_TAIL_CHARS * 4:].decode(errors="replace"),
                self.total_chars,
            ),
            "truncated": True,
            "output_total_chars": self.total_chars,
        }

    def poll(self) -> str:
        start = max(0, len(self.tail) - (self.total_bytes - self.poll_cursor))
        self.poll_cursor = self.total_bytes
        return self.tail[start:].decode()

    def log(self, offset: int | None, limit: int) -> dict:
        total_lines = self.dropped_lines + self.tail.count(b"\n")
        if self.tail and self.tail[-1] != 10:
            total_lines += 1
        first_line = max(self.dropped_lines, total_lines - limit if offset is None else offset)

        if first_line >= total_lines or limit == 0:
            return {"output": "", "total_lines": total_lines}
        start = 0
        if offset is None:
            end = len(self.tail) - 1
            for _ in range(total_lines - first_line):
                end = self.tail.rfind(b"\n", 0, end)
            start = end + 1
        else:
            for _ in range(first_line - self.dropped_lines):
                start = self.tail.index(b"\n", start) + 1
        end = len(self.tail)
        if first_line + limit < total_lines:
            end = start
            for _ in range(limit):
                end = self.tail.index(b"\n", end) + 1
        return {
            "output": _preview(self.tail[start:end].decode()),
            "total_lines": total_lines,
        }


def _fits_result(text: str) -> bool:
    # 留出元数据的空间，避免注册表把已序列化的 JSON 截断。
    return len(json.dumps(text, ensure_ascii=False)) <= MAX_RESULT_CHARS - 1024


def _truncate(head: str, tail: str, total_chars: int) -> str:
    marker = f"\n[output truncated: {total_chars} chars total]\n"
    low, high = 0, min(total_chars, _HEAD_CHARS + _TAIL_CHARS)
    while low < high:
        size = (low + high + 1) // 2
        head_size = size * 2 // 5
        tail_size = size - head_size
        if _fits_result(head[:head_size] + marker + tail[-tail_size:]):
            low = size
        else:
            high = size - 1
    head_size = low * 2 // 5
    return head[:head_size] + marker + (tail[-(low - head_size):] if low else "")


def _preview(text: str) -> str:
    if len(text) <= _HEAD_CHARS + _TAIL_CHARS and _fits_result(text):
        return text
    return _truncate(text, text, len(text))


def _signal_group_members(pgid: int, sig: int) -> bool:
    # macOS 对只剩僵尸进程的组返回 EPERM，即使调用者拥有这些进程。
    listing = subprocess.check_output(
        ["/bin/ps", "-A", "-o", "pid=,pgid=,stat="], text=True, errors="replace",
    )
    active = False
    denied = None
    for line in listing.splitlines():
        pid, group, status = line.split()
        if int(group) != pgid or status.startswith("Z"):
            continue
        member = int(pid)
        try:
            if os.getpgid(member) != pgid:
                continue
            os.kill(member, sig)
        except ProcessLookupError:
            continue
        except PermissionError as exc:
            if sig:
                logger.warning("无法向进程组 %d 的进程 %d 发送信号 %d", pgid, member, sig)
                denied = exc
        active = True
    if denied is not None:
        raise denied
    return active


def _signal_group(pid: int, sig: int) -> bool:
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        return False
    except PermissionError:
        return _signal_group_members(pid, sig)
    return True


async def stop_process_group(pid: int) -> None:
    if _signal_group(pid, signal.SIGTERM):
        deadline = asyncio.get_running_loop().time() + 2
        while _signal_group(pid, 0):
            if asyncio.get_running_loop().time() >= deadline:
                _signal_group(pid, signal.SIGKILL)
                break
            await asyncio.sleep(0.05)


class _Process:
    def __init__(self, proc, reader, transport, command: str, background: bool):
        self.proc = proc
        self.command = command
        self.transport = transport
        self.started_at = datetime.now(UTC).isoformat()
        self.output = _Output(background)
        self.stopping: asyncio.Task | None = None
        self.done = asyncio.create_task(self._collect(reader, background))

    async def _collect(self, reader: asyncio.StreamReader, background: bool) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        ansi = _AnsiFilter()
        try:
            while chunk := await reader.read(32768):
                self.output.append(ansi.strip(decoder.decode(chunk)))
            self.output.append(ansi.strip(decoder.decode(b"", final=True)))
        finally:
            self.transport.close()
        await self.proc.wait()
        # 即使 shell 已退出，重定向过输出的子进程仍可能留在后台进程组里。
        while background and self.stopping is None and _signal_group(self.proc.pid, 0):
            await asyncio.sleep(0.05)

    def status(self) -> dict:
        if self.stopping is not None:
            status = "killed" if self.stopping.done() else "running"
        else:
            status = "exited" if self.done.done() else "running"
        return {"status": status, "exit_code": self.proc.returncode if status != "running" else None}

    async def stop(self) -> None:
        if self.stopping is None:
            self.stopping = asyncio.create_task(self._stop())
        await asyncio.shield(self.stopping)

    async def _stop(self) -> None:
        await stop_process_group(self.proc.pid)
        await self.proc.wait()
        # 已脱离进程组的子进程可能仍持有写端，清理不依赖管道 EOF。
        if not self.done.done():
            done, _ = await asyncio.wait((self.done,), timeout=0.1)
            if not done:
                self.transport.close()
        await self.done


class ProcessTable:
    def __init__(self) -> None:
        self._sessions: dict[str, _Process] = {}
        self._closed = False
        self._launch_lock = asyncio.Lock()

    async def shutdown(self) -> None:
        self._closed = True
        async with self._launch_lock:
            await asyncio.gather(*(
                process.stop() for process in self._sessions.values()
                if not process.done.done() or process.stopping is not None
            ))

    async def _start(self, command: str, cwd: Path, ctx: ToolContext) -> dict:
        async with self._launch_lock:
            if self._closed or ctx.cancel.is_set():
                return {"error": "后台启动已取消"}
            process = await _launch(command, cwd, ctx, background=True)
            if self._closed or ctx.cancel.is_set():
                await process.stop()
                return {"error": "后台启动已取消"}
            return {
                "output": "Background process started",
                "session_id": self._add(process),
                "pid": process.proc.pid,
            }

    def _add(self, process: _Process) -> str:
        session_id = uuid4().hex[:8]
        while session_id in self._sessions:
            session_id = uuid4().hex[:8]
        self._sessions[session_id] = process
        return session_id


def filtered_environment(ctx: ToolContext) -> dict[str, str]:
    plugin_env = ctx.services.get("plugin_env")
    if plugin_env is None:
        plugin_env = plugin_secret_names(ctx.home, ctx.config)
    excluded = secret_environment_names(ctx.config, plugin_env) | load_env_file(ctx.home).keys()
    return {key: value for key, value in os.environ.items() if key not in excluded}


async def _spawn(command: str, cwd: Path, ctx: ToolContext, background: bool) -> _Process:
    # 由本工具持有读端，进程退出和输出 EOF 可以独立处理。
    read_fd, write_fd = os.pipe()
    reader = asyncio.StreamReader()
    try:
        read_pipe = os.fdopen(read_fd, "rb", buffering=0)
        try:
            transport, _ = await asyncio.get_running_loop().connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(reader), read_pipe,
            )
        except BaseException:
            read_pipe.close()
            raise
        try:
            proc = await asyncio.create_subprocess_exec(
                "/bin/bash" if Path("/bin/bash").is_file() else "/bin/sh", "-c", command,
                cwd=cwd, env=filtered_environment(ctx), stdin=asyncio.subprocess.DEVNULL,
                stdout=write_fd, stderr=asyncio.subprocess.STDOUT, start_new_session=True,
            )
        except BaseException:
            transport.close()
            raise
    finally:
        os.close(write_fd)
    return _Process(proc, reader, transport, command, background)


async def _foreground(process: _Process, timeout: int, cancel: asyncio.Event) -> dict:
    cancellation = asyncio.create_task(cancel.wait())
    try:
        done, _ = await asyncio.wait(
            (process.done, cancellation), timeout=timeout, return_when=asyncio.FIRST_COMPLETED,
        )
        if process.done in done:
            await process.done
            return {**process.output.foreground(), "exit_code": process.proc.returncode}
        await process.stop()
        result = process.output.foreground()
        if cancellation in done:
            return {**result, "exit_code": process.proc.returncode, "error": "命令已取消"}
        return {**result, "exit_code": 124, "error": f"Command timed out after {timeout}s"}
    finally:
        cancellation.cancel()
        if not process.done.done():
            await process.stop()


def _valid_integer(value, minimum: int) -> bool:
    return type(value) is int and value >= minimum


async def _terminal(args: dict, ctx: ToolContext) -> dict:
    command = args.get("command")
    background = args.get("background", False)
    timeout = args.get("timeout", ctx.config.terminal_timeout)
    if not isinstance(command, str) or type(background) is not bool:
        return {"error": "命令需为字符串，background 需为布尔值"}
    if not _valid_integer(timeout, 1):
        return {"error": "timeout 需为正整数"}
    if not background and timeout > ctx.config.terminal_max_timeout:
        return {"error": "超出前台超时上限，请改用 background=true"}
    workdir = args.get("workdir", ctx.config.terminal_cwd or str(Path.home()))
    if not isinstance(workdir, str) or not Path(workdir).is_absolute():
        return {"error": "工作目录需为绝对路径"}
    cwd = Path(workdir)
    if not cwd.is_dir():
        return {"error": "工作目录不存在或不是目录"}

    if risk := detect(command, home=ctx.home):
        approvals: ApprovalManager | None = ctx.services.get("approvals")
        if approvals is None or not await approvals.check(ctx, action=command, risk=risk):
            return {"error": f"Denied by owner: {risk.reason}", "status": "denied"}
    if ctx.cancel.is_set():
        return {"error": "命令已取消"}

    try:
        if background:
            table: ProcessTable | None = ctx.services.get("processes")
            if table is None:
                return {"error": "后台进程服务不可用"}
            return await table._start(command, cwd, ctx)
        process = await _launch(command, cwd, ctx, background=False)
    except (OSError, ValueError):
        return {"error": "无法启动命令"}
    return await _foreground(process, timeout, ctx.cancel)


async def _launch(command: str, cwd: Path, ctx: ToolContext, *, background: bool) -> _Process:
    spawn = asyncio.create_task(_spawn(command, cwd, ctx, background))
    try:
        return await asyncio.shield(spawn)
    except asyncio.CancelledError:
        with contextlib.suppress(OSError, ValueError):
            await (await asyncio.shield(spawn)).stop()
        raise


async def _process_manage(args: dict, ctx: ToolContext) -> dict:
    table: ProcessTable | None = ctx.services.get("processes")
    if table is None:
        return {"error": "后台进程服务不可用"}
    action = args.get("action")
    if action == "list":
        return {"processes": [
            {
                "session_id": session_id, "command": process.command, "pid": process.proc.pid,
                "started_at": process.started_at, **process.status(),
            }
            for session_id, process in table._sessions.items()
        ]}

    session_id = args.get("session_id")
    process = table._sessions.get(session_id) if isinstance(session_id, str) else None
    if process is None:
        return {"error": "未知的后台会话编号"}
    if action == "poll":
        return {**process.status(), "new_output": _preview(process.output.poll())}
    if action == "log":
        offset, limit = args.get("offset"), args.get("limit", 200)
        if (offset is not None and not _valid_integer(offset, 0)) or not _valid_integer(limit, 0):
            return {"error": "offset 和 limit 需为非负整数"}
        return process.output.log(offset, limit)
    if action == "wait":
        timeout = args.get("timeout")
        if timeout is not None and not _valid_integer(timeout, 1):
            return {"error": "timeout 需为正整数"}
        cancellation = asyncio.create_task(ctx.cancel.wait())
        try:
            done, _ = await asyncio.wait(
                (process.done, cancellation), timeout=timeout, return_when=asyncio.FIRST_COMPLETED,
            )
            if cancellation in done and process.done not in done:
                return {"error": "等待已取消"}
        finally:
            cancellation.cancel()
        return {**process.status(), "output": _preview(process.output.tail.decode())}
    if action == "kill":
        if not process.done.done() or process.stopping is not None:
            await process.stop()
        return {"status": "killed"}
    return {"error": "未知的后台进程操作"}


TOOLS: list[Tool] = [
    Tool("terminal", "terminal", "Run a shell command in the foreground or background.", {
        "type": "object",
        "properties": {
            "command": {"type": "string"},
            "background": {"type": "boolean", "default": False},
            "timeout": {"type": "integer", "minimum": 1},
            "workdir": {"type": "string", "description": "Absolute working directory."},
        },
        "required": ["command"],
    }, _terminal),
    Tool("process_manage", "terminal", "List, inspect, wait for, or stop background processes.", {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "poll", "log", "wait", "kill"]},
            "session_id": {"type": "string"},
            "timeout": {"type": "integer", "minimum": 1},
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 0, "default": 200},
        },
        "required": ["action"],
    }, _process_manage),
]
