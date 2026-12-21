import os

import pytest

from pion_agent.errors import UserFacingError
from pion_agent.lock import GatewayLock


def test_second_acquire_reports_pid(home):
    first = GatewayLock(home.lock_file)
    second = GatewayLock(home.lock_file)
    first.acquire()
    try:
        with pytest.raises(UserFacingError, match=f"已经在运行（进程号 {os.getpid()}）"):
            second.acquire()
        assert home.lock_file.read_text().strip() == str(os.getpid())
    finally:
        first.release()
        second.release()


def test_release_allows_reacquire(home):
    first = GatewayLock(home.lock_file)
    second = GatewayLock(home.lock_file)
    first.acquire()
    first.release()
    try:
        second.acquire()
        first.release()
        with pytest.raises(UserFacingError, match="已经在运行"):
            first.acquire()
    finally:
        second.release()
        first.release()
