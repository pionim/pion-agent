from dataclasses import replace

import test_approval

from pion_agent.config import set_secret

running = test_approval.running
approval_module = test_approval.approval_module
scenario = test_approval.scenario
risk = test_approval.risk


async def test_take_denials(scenario, risk):
    manager, ctx, channel = scenario()
    ctx = replace(ctx, turn=replace(ctx.turn, mode="cron"))
    manager.reconfigure(replace(ctx.config, approvals_timeout=0.01))
    secret = "example-private-value"
    set_secret(ctx.home, "TEST_KEY", secret)
    assert not await manager.check(ctx, action=f"rm -rf timeout {secret}", risk=risk)
    assert channel.closed[-1][1] == "已超时"
    manager.reconfigure(replace(ctx.config, approvals_timeout=2))
    for session_id, label, action in (
        (1, "拒绝", f"rm -rf denied {secret}"),
        (2, "拒绝", "rm -rf another"),
        (1, "允许一次", "rm -rf permitted"),
    ):
        case = (manager, replace(ctx, session_id=session_id), channel)
        task = await test_approval.start_check(case, risk, action)
        await test_approval.click(channel, label)
        assert await task is (label == "允许一次")
    assert manager.take_denials(1) == ["批准超时：rm -rf timeout ***", "主人拒绝：rm -rf denied ***"]
    assert manager.take_denials(1) == []
    assert manager.take_denials(2) == ["主人拒绝：rm -rf another"]


async def test_undeliverable_cron_approval_is_recorded(scenario, risk):
    manager, ctx, channel = scenario()
    ctx = replace(ctx, turn=replace(ctx.turn, mode="cron", channel="missing"))
    assert not await manager.check(ctx, action="rm -rf missing-target", risk=risk)
    assert channel.buttons == []
    assert manager.take_denials(ctx.session_id) == ["无法送达批准请求：rm -rf missing-target"]

