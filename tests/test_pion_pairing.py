from dataclasses import replace

import pytest
from fakes.pion_server import FakePionServer

from pion_agent.channels.pion import pairing
from pion_agent.channels.pion.pairing import start_pairing, wait_for_token
from pion_agent.errors import UserFacingError


@pytest.fixture
def fake_clock(monkeypatch):
    now = 0
    delays = []

    async def sleep(delay):
        nonlocal now
        delays.append(delay)
        now += delay

    monkeypatch.setattr(pairing, "monotonic", lambda: now)
    return sleep, delays


async def test_pairing_happy_path(fake_clock):
    sleep, delays = fake_clock
    async with FakePionServer() as srv:
        start = await start_pairing(srv.api_root, name="测试")
        assert srv.calls["pair"] == [{"name": "测试", "source": "pion-agent"}]
        assert start.confirm_url == f"{srv.api_root}/pair/{start.user_code}"
        assert start.device_code not in repr(start)

        async def confirm_on_second_poll(delay):
            await sleep(delay)
            if len(delays) == 2:
                srv.confirm_pairing()

        token = await wait_for_token(srv.api_root, start, sleep=confirm_on_second_poll)
        assert token == srv.token and token.startswith("bcn_bot_")
        assert delays == [start.interval, start.interval]
        assert srv.calls["pair/token"] == [{"device_code": start.device_code}] * 2


async def test_pairing_denied(fake_clock):
    sleep, _ = fake_clock
    async with FakePionServer() as srv:
        start = await start_pairing(srv.api_root, name="测试")
        srv.deny_pairing()
        with pytest.raises(UserFacingError, match="^配对被拒绝$"):
            await wait_for_token(srv.api_root, start, sleep=sleep)
        assert len(srv.calls["pair/token"]) == 1


async def test_pairing_times_out(fake_clock):
    sleep, delays = fake_clock
    async with FakePionServer() as srv:
        start = await start_pairing(srv.api_root, name="测试")
        start = replace(start, expires_in=start.interval * 1.5)
        with pytest.raises(UserFacingError, match="^配对超时，请重新运行 pion-agent setup$"):
            await wait_for_token(srv.api_root, start, sleep=sleep)
        assert delays == [start.interval, start.interval / 2]
        assert len(srv.calls["pair/token"]) == 1
