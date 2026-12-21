import asyncio
import socket

import pytest

from pion_agent.browser.policy import RequestPolicy, RestrictedProxy


@pytest.mark.parametrize("url", [
    "http://127.0.0.1", "https://10.0.0.1", "ws://169.254.169.254", "wss://[::1]",
    "file:///etc/passwd", "chrome://settings", "view-source:https://8.8.8.8", "ftp://8.8.8.8",
])
async def test_request_policy_denies_private_addresses_and_other_schemes(url):
    assert not await RequestPolicy(False).allows(url)


@pytest.mark.parametrize("url", [
    "http://8.8.8.8", "wss://8.8.8.8", "data:text/plain,hello",
    "blob:https://8.8.8.8/example", "about:blank",
])
async def test_request_policy_allows_public_addresses_and_local_documents(url):
    assert await RequestPolicy(False).allows(url)


async def test_request_policy_allows_private_hosts_when_configured():
    assert await RequestPolicy(True).allows("http://127.0.0.1")


@pytest.mark.parametrize("address, expected", [("10.0.0.1", False), ("8.8.8.8", True)])
async def test_request_policy_caches_resolution_by_host(address, expected):
    calls = []

    async def resolver(host, port, *, type):
        calls.append((host, port, type))
        return [(socket.AF_INET, type, 0, "", (address, port))]

    policy = RequestPolicy(False, resolver)
    assert await policy.allows("https://example.test/") is expected
    assert await policy.allows("ws://example.test:8000/path") is expected
    assert calls == [("example.test", 443, socket.SOCK_STREAM)]


async def test_restricted_proxy_rejects_redirect_destination_without_connecting():
    proxy = RestrictedProxy(RequestPolicy(False))
    connections = []
    server = await asyncio.start_server(lambda _, writer: connections.append(writer), "127.0.0.1", 0)
    try:
        settings = await proxy.start()
        destination = server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", int(settings["server"].rsplit(":", 1)[1]))
        try:
            writer.write(b"\x05\x01\x00")
            assert await asyncio.wait_for(reader.readexactly(2), 1) == b"\x05\x00"
            writer.write(b"\x05\x01\x00\x01\x7f\x00\x00\x01" + destination.to_bytes(2))
            reply = await asyncio.wait_for(reader.readexactly(10), 1)
            assert reply[:2] == b"\x05\x02"
            assert connections == []
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        await proxy.close()
        server.close()
        await server.wait_closed()
        for connection in connections:
            connection.close()


async def test_proxy_relays_half_closed_client_and_releases_connection():
    async def respond(reader, writer):
        try:
            writer.write((await reader.read()).upper())
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    proxy = RestrictedProxy(RequestPolicy(True))
    server = await asyncio.start_server(respond, "127.0.0.1", 0)
    try:
        settings = await proxy.start()
        destination = server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", int(settings["server"].rsplit(":", 1)[1]))
        try:
            writer.write(b"\x05\x01\x00")
            assert await asyncio.wait_for(reader.readexactly(2), 1) == b"\x05\x00"
            writer.write(b"\x05\x01\x00\x01\x7f\x00\x00\x01" + destination.to_bytes(2))
            reply = await asyncio.wait_for(reader.readexactly(10), 1)
            assert reply[:2] == b"\x05\x00"
            writer.write(b"hello")
            await writer.drain()
            writer.write_eof()
            assert await asyncio.wait_for(reader.read(), 1) == b"HELLO"
            if proxy._tasks:
                await asyncio.wait_for(asyncio.wait(proxy._tasks), 1)
            assert not proxy._tasks
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        await proxy.close()
        server.close()
        await server.wait_closed()
