import socket
from pathlib import Path

import pytest

from pion_agent.paths import Home, resolve_home


@pytest.fixture(autouse=True)
def network_fence(monkeypatch: pytest.MonkeyPatch) -> None:
    getaddrinfo = socket.getaddrinfo
    connect = socket.socket.connect

    def check_host(host):
        if host not in ("127.0.0.1", b"127.0.0.1"):
            raise AssertionError(f"测试中出现了对外连接: {host}")

    def fenced_getaddrinfo(host, port, *args, **kwargs):
        check_host(host)
        return getaddrinfo(host, port, *args, **kwargs)

    def fenced_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            check_host(address[0])
        return connect(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", fenced_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", fenced_connect)


@pytest.fixture(autouse=True)
def default_test_ui_language(monkeypatch: pytest.MonkeyPatch) -> None:
    # Pin the UI language for tests that assert the existing Chinese copy.
    # Language-selection tests set or remove this override explicitly.
    monkeypatch.setenv("PION_AGENT_LANG", "zh")


@pytest.fixture
def home(tmp_path: Path) -> Home:
    home = resolve_home(env={"PION_AGENT_HOME": str(tmp_path / "home")})
    home.ensure()
    return home
