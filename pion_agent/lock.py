import fcntl
import os
import time
from pathlib import Path

from pion_agent.errors import UserFacingError


def gateway_pid(path: Path) -> int | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise UserFacingError("无法检查网关进程锁，请检查主目录权限") from None
    try:
        # flock 没有只查询的接口。用非阻塞共享锁探测，关闭描述符即释放。
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                pid = os.pread(fd, 32, 0).strip()
            except OSError:
                return 0
            return int(pid) if pid.isdigit() else 0
        return None
    except OSError:
        raise UserFacingError("无法检查网关进程锁，请检查主目录权限") from None
    finally:
        os.close(fd)


class GatewayLock:
    def __init__(self, path: Path):
        self._path = path
        self._fd: int | None = None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        try:
            fd = os.open(self._path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pid = os.pread(fd, 32, 0).strip()
                    # 首次启动可能刚取到锁，还没来得及写进程号。
                    for _ in range(5):
                        if pid.isdigit():
                            break
                        time.sleep(0.01)
                        pid = os.pread(fd, 32, 0).strip()
                    detail = pid.decode() if pid.isdigit() else "未知"
                    raise UserFacingError(
                        f"这个 profile 的网关已经在运行（进程号 {detail}）。"
                    ) from None
                pid = f"{os.getpid()}\n".encode()
                os.pwrite(fd, pid, 0)
                os.ftruncate(fd, len(pid))
            except BaseException:
                os.close(fd)
                raise
            self._fd = fd
        except OSError:
            raise UserFacingError("无法取得网关进程锁，请检查主目录权限") from None

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            # 保留文件 inode，避免其他进程在不同文件上各自取得锁。
            os.close(fd)
