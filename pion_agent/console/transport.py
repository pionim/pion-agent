import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path

from pion_agent.console import BackendError
from pion_agent.console.service import ConsoleService
from pion_agent.errors import UserFacingError

_MAX_LINE = 8 * 1024 * 1024
_DISCONNECTED = "控制台连接已断开"


def _encode(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"


async def _read_line(reader: asyncio.StreamReader) -> bytes:
    try:
        return await reader.readuntil(b"\n")
    except asyncio.IncompleteReadError:
        return b""


def _reject_constant(value: str) -> None:
    raise ValueError("无效的 JSON 常量")


def _decode(line: bytes) -> dict:
    payload = json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
    if not isinstance(payload, dict):
        raise TypeError("需要 JSON 对象")
    return payload


async def _handle(service: ConsoleService, op: str, params: dict) -> dict:
    try:
        return await service.handle(op, params)
    except BackendError:
        raise
    except UserFacingError as error:
        raise BackendError(str(error)) from None
    except Exception:  # noqa: BLE001 — 内部异常可能含配置或消息内容。
        raise BackendError("处理控制台请求时发生内部错误") from None


class _EventDelivery:
    def __init__(self, callback: Callable[[dict], Awaitable[None]]):
        self._events: asyncio.Queue[dict] = asyncio.Queue(maxsize=256)
        self._stopped = False
        self.task = asyncio.create_task(self._run(callback))

    async def publish(self, event: dict) -> None:
        if self.task.done():
            raise BackendError(_DISCONNECTED)
        try:
            self._events.put_nowait(event)
        except asyncio.QueueFull:
            self.task.cancel()
            raise

    async def _run(self, callback: Callable[[dict], Awaitable[None]]) -> None:
        while not self._stopped:
            await callback(await self._events.get())

    async def stop(self) -> None:
        self._stopped = True
        if self.task is not asyncio.current_task():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


class InProcessBackend:
    def __init__(self, service):
        self._service = service
        self.closed = asyncio.Event()
        self.closed.set()
        self._events: _EventDelivery | None = None
        self._unsubscribe: Callable[[], None] | None = None

    async def connect(self, on_event: Callable[[dict], Awaitable[None]]) -> None:
        await self.close()
        events = self._events = _EventDelivery(on_event)
        unsubscribe = self._unsubscribe = self._service.subscribe(events.publish)
        self.closed.clear()

        def event_delivery_stopped(task: asyncio.Task) -> None:
            if not task.cancelled():
                task.exception()
            unsubscribe()
            if self._events is events:
                self.closed.set()

        events.task.add_done_callback(event_delivery_stopped)

    async def request(self, op: str, **params) -> dict:
        if self.closed.is_set():
            raise BackendError(_DISCONNECTED)
        return await _handle(self._service, op, params)

    async def close(self) -> None:
        events, self._events = self._events, None
        self.closed.set()
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        if events is not None:
            await events.stop()


class SocketBackend:
    def __init__(self, path):
        self._path = path
        self.closed = asyncio.Event()
        self.closed.set()
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task | None = None
        self._events: _EventDelivery | None = None
        self._pending: dict[int, asyncio.Future[dict]] = {}
        self._next_id = 0

    async def connect(self, on_event: Callable[[dict], Awaitable[None]]) -> None:
        await self._open(on_event)
        try:
            # 首次普通请求让服务端登记事件订阅，随后即使界面空闲也能收到提问。
            await asyncio.wait_for(self.request("status"), 5)
        except BaseException as error:
            await self.close()
            if isinstance(error, TimeoutError):
                raise BackendError("控制台连接未收到网关应答") from None
            raise

    async def _open(self, on_event: Callable[[dict], Awaitable[None]]) -> None:
        await self.close()
        try:
            reader, writer = await asyncio.open_unix_connection(self._path, limit=_MAX_LINE)
        except OSError:
            raise BackendError("无法连接控制台，请检查网关是否运行") from None
        self._writer = writer
        events = self._events = _EventDelivery(on_event)
        events.task.add_done_callback(self._event_delivery_stopped)
        self.closed.clear()
        self._reader_task = asyncio.create_task(self._receive(reader, events))

    def _event_delivery_stopped(self, task: asyncio.Task) -> None:
        if not task.cancelled():
            task.exception()
        if self._events is not None and self._events.task is task and self._writer is not None:
            self._writer.transport.abort()
            self._disconnected()

    def _disconnected(self) -> None:
        self.closed.set()
        for pending in self._pending.values():
            if not pending.done():
                pending.set_exception(BackendError(_DISCONNECTED))

    async def _receive(self, reader: asyncio.StreamReader, events: _EventDelivery) -> None:
        try:
            while line := await _read_line(reader):
                payload = _decode(line)
                if "id" not in payload and isinstance(payload.get("event"), str):
                    await events.publish(payload)
                    continue
                request_id = payload.pop("id", None)
                if type(request_id) is not int:
                    continue
                pending = self._pending.get(request_id)
                if pending is None or pending.done():
                    continue
                if payload.pop("ok", None) is True:
                    pending.set_result(payload)
                else:
                    error = payload.get("error")
                    pending.set_exception(BackendError(
                        error if isinstance(error, str) else "控制台请求失败",
                    ))
        except (TypeError, ValueError, RecursionError, OSError, asyncio.LimitOverrunError,
                asyncio.QueueFull, BackendError):
            pass
        finally:
            if self._writer is not None:
                self._writer.transport.abort()
            self._disconnected()
            # 正常断开时让已读取的事件继续投递，close 负责回收事件任务。

    async def request(self, op: str, **params) -> dict:
        writer = self._writer
        if writer is None or self.closed.is_set():
            raise BackendError(_DISCONNECTED)
        self._next_id += 1
        request_id = self._next_id
        try:
            data = _encode({**params, "id": request_id, "op": op})
        except (TypeError, ValueError, RecursionError):
            raise BackendError("请求参数无法编码为 JSON") from None
        if len(data) - 1 > _MAX_LINE:
            writer.transport.abort()
            self._disconnected()
            raise BackendError("控制台请求超过 8 MiB，连接已断开")
        pending = self._pending[request_id] = asyncio.get_running_loop().create_future()
        try:
            try:
                writer.write(data)
                await writer.drain()
            except OSError:
                self._disconnected()
            return await pending
        finally:
            self._pending.pop(request_id, None)
            if pending.done() and not pending.cancelled():
                pending.exception()

    async def close(self) -> None:
        writer, self._writer = self._writer, None
        reader_task, self._reader_task = self._reader_task, None
        events, self._events = self._events, None
        self._disconnected()
        if writer is not None:
            writer.transport.abort()
        if reader_task is not None:
            reader_task.cancel()
            await asyncio.gather(reader_task, return_exceptions=True)
        if events is not None:
            await events.stop()
        if writer is not None:
            await asyncio.gather(writer.wait_closed(), return_exceptions=True)


class ConsoleServer:
    def __init__(self, service, path):
        self._service = service
        self._path = Path(path)
        self._server: asyncio.AbstractServer | None = None
        self._clients: dict[asyncio.Task, asyncio.StreamWriter] = {}
        self._socket_identity: tuple[int, int] | None = None

    async def start(self) -> None:
        if self._server is not None:
            return
        try:
            self._path.parent.mkdir(mode=0o700, exist_ok=True)
            directory = os.open(self._path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            raise BackendError("无法打开控制台套接字目录，请检查目录权限和符号链接") from None
        try:
            if os.fstat(directory).st_uid != os.getuid():
                raise BackendError("控制台套接字目录必须属于当前用户")
            os.fchmod(directory, 0o700)
        finally:
            os.close(directory)

        try:
            self._path.unlink(missing_ok=True)
            self._server = await asyncio.start_unix_server(
                self._accept, self._path, limit=_MAX_LINE, start_serving=False,
            )
            info = self._path.lstat()
            self._socket_identity = (info.st_dev, info.st_ino)
            self._path.chmod(0o600)
            await self._server.start_serving()
        except BaseException:
            await self.stop()
            raise

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._server is None:
            writer.close()
            return
        task = asyncio.create_task(self._serve(reader, writer))
        self._clients[task] = writer
        task.add_done_callback(self._client_done)

    def _client_done(self, task: asyncio.Task) -> None:
        self._clients.pop(task, None)
        if not task.cancelled():
            task.exception()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async def publish(event: dict) -> None:
            data = _encode(event)
            if (writer.is_closing() or len(data) - 1 > _MAX_LINE
                    or writer.transport.get_write_buffer_size() + len(data) > 2 * _MAX_LINE):
                writer.transport.abort()
                raise BackendError(_DISCONNECTED)
            writer.write(data)

        unsubscribe: Callable[[], None] | None = None

        def subscribe() -> None:
            nonlocal unsubscribe
            if unsubscribe is None:
                unsubscribe = self._service.subscribe(publish)

        try:
            while line := await _read_line(reader):
                response = await self._respond(line, subscribe)
                data = _encode(response)
                if len(data) - 1 > _MAX_LINE:
                    break
                writer.write(data)
                await writer.drain()
        except (OSError, asyncio.LimitOverrunError):
            pass
        finally:
            if unsubscribe is not None:
                unsubscribe()
            writer.transport.abort()
            await asyncio.gather(writer.wait_closed(), return_exceptions=True)

    async def _respond(self, line: bytes, subscribe: Callable[[], None]) -> dict:
        request_id = None
        try:
            try:
                params = _decode(line)
            except (TypeError, ValueError, RecursionError):
                raise BackendError("请求必须是一行 UTF-8 JSON 对象") from None
            request_id = params.pop("id", None)
            if type(request_id) is not int:
                request_id = None
                raise BackendError("请求编号必须是整数")
            op = params.pop("op", None)
            if op != "reload":
                subscribe()
            result = await _handle(self._service, op, params)
            return {"id": request_id, "ok": True, **result}
        except BackendError as error:
            return {"id": request_id, "ok": False, "error": str(error)}

    async def stop(self) -> None:
        server, self._server = self._server, None
        if server is None:
            return
        server.close()
        clients = self._clients.copy()
        for task, writer in clients.items():
            writer.transport.abort()
            task.cancel()
        try:
            await asyncio.gather(*clients, return_exceptions=True)
            await server.wait_closed()
        finally:
            identity, self._socket_identity = self._socket_identity, None
            try:
                info = self._path.lstat()
                if identity == (info.st_dev, info.st_ino):
                    self._path.unlink()
            except FileNotFoundError:
                pass


async def gateway_running(path) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_unix_connection(path), 0.5)
    except (OSError, TimeoutError):
        return False
    writer.close()
    await asyncio.gather(writer.wait_closed(), return_exceptions=True)
    return True


async def notify_reload(home) -> bool:
    """向当前 profile 的运行中网关请求热加载，失败时保留服务端原因。"""
    path = home.console_socket
    if not path.is_socket():
        return False

    async def ignore_event(event: dict) -> None:
        pass

    backend = SocketBackend(path)
    try:
        try:
            await asyncio.wait_for(backend._open(ignore_event), 0.5)
        except (BackendError, TimeoutError):
            return False
        try:
            await asyncio.wait_for(backend.request("reload"), 5)
        except BackendError as error:
            raise UserFacingError(f"配置热加载失败：{error}") from None
        except TimeoutError:
            raise UserFacingError("配置热加载未收到网关应答") from None
        return True
    finally:
        await backend.close()
