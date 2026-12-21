import asyncio
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_approval import buttons, click, start_check
from test_gateway import approve, running  # noqa: F401

from pion_agent.agent import TurnContext
from pion_agent.approval import SELF_MODIFY, Risk
from pion_agent.config import load_config, set_secret
from pion_agent.console.channel import ConsoleChannel
from pion_agent.console.service import ConsoleService
from pion_agent.console.transport import ConsoleServer
from pion_agent.identity import Role
from pion_agent.kanban.approvals import RemoteApprovals
from pion_agent.kanban.boards import open_board
from pion_agent.prompts_io import Prompter
from pion_agent.tools.registry import ToolContext

RISK = Risk("rm_recursive", "递归删除")


@pytest.fixture
def scenario(home, running, monkeypatch):  # noqa: F811
    gateway, channel, identity, *_ = running

    @asynccontextmanager
    async def build(*, has_home=True, socket=True, mode="on", unreachable_home=False):
        if has_home:
            approve(identity, owner=True)
        config = replace(load_config(home), approvals_timeout=0.03, approvals_mode=mode)
        runtime = SimpleNamespace(config=config, _services={"prompter": Prompter(gateway)})
        console = ConsoleChannel(())
        monkeypatch.setitem(gateway._channels, "local", console)
        if unreachable_home:
            monkeypatch.setattr(gateway, "_config", replace(config, home_chat=("missing", "c1")))
        server = ConsoleServer(
            ConsoleService(runtime, gateway, console, mode="gateway"), home.console_socket,
        )
        monkeypatch.setenv("PION_AGENT_KANBAN_GATEWAY_SOCKET", str(home.console_socket))
        with closing(open_board(home)) as board:
            task, _ = board.create_task("task", created_by="owner", assignee="default")
            _, run = board.claim_ready(1)[0]
            ctx = ToolContext(
                TurnContext("run", "kanban", str(task.id), Role.OWNER, "worker", mode="kanban"),
                1, home, config, {"TOKEN": "private-secret"}, asyncio.Event(),
                {"kanban_run": {"board": board, "task_id": task.id, "run_id": run.id}},
            )
            if socket:
                await server.start()
            try:
                yield RemoteApprovals(home, config), ctx, channel
            finally:
                await server.stop()

    return build


def blocked(ctx, reason):
    run = ctx.services["kanban_run"]
    task = run["board"].get(run["task_id"])
    assert ctx.cancel.is_set() and task.status == "blocked"
    assert reason in task.block_reason
    return task.block_reason


async def test_request_reaches_home_chat_and_allows(scenario):
    async with scenario() as case:
        pending = await start_check(case, RISK)
        assert "看板任务 #1（default）" in case[2].buttons[-1][1]
        await click(case[2], "允许一次")
        assert await pending and not case[1].cancel.is_set()


async def test_deny_blocks_task_with_reason(scenario):
    async with scenario() as case:
        pending = await start_check(case, RISK)
        await click(case[2], "拒绝")
        assert not await pending
        assert "rm -rf" in blocked(case[1], "主人拒绝")


async def test_timeout_blocks(scenario):
    async with scenario() as (manager, ctx, _):
        assert not await manager.check(ctx, action="rm -rf x", risk=RISK)
        blocked(ctx, "批准超时")


async def test_socket_unreachable_blocks(scenario):
    async with scenario(socket=False) as (manager, ctx, _):
        assert not await manager.check(ctx, action="rm -rf x", risk=RISK)
        blocked(ctx, "无法送达")


async def test_no_home_chat_is_undeliverable(scenario):
    async with scenario(has_home=False) as (manager, ctx, channel):
        assert not await manager.check(ctx, action="rm -rf x", risk=RISK)
        blocked(ctx, "无法送达")
        assert not channel.buttons


async def test_only_once_and_deny_offered(scenario):
    async with scenario() as case:
        pending = await start_check(case, RISK)
        assert [button.label for button in buttons(case[2])] == ["允许一次", "拒绝"]
        await click(case[2], "允许一次")
        assert await pending


async def test_action_text_redacted(scenario):
    async with scenario() as case:
        set_secret(case[1].home, "TOKEN", "private-secret")
        pending = await start_check(case, RISK, action="rm -rf private-secret")
        prompt = case[2].buttons[-1][1]
        assert "private-secret" not in prompt and "***" in prompt
        await click(case[2], "拒绝")
        assert not await pending
        assert "private-secret" not in blocked(case[1], "rm -rf ***")


async def test_approvals_off_exempts_but_not_self_modify(scenario):
    async with scenario(mode="off", socket=False) as (manager, ctx, _):
        assert await manager.check(ctx, action="rm -rf x", risk=RISK)
        assert not ctx.cancel.is_set()
        assert not await manager.check(ctx, action="pion-agent owner list", risk=SELF_MODIFY)
        blocked(ctx, "无法送达")


async def test_worker_socket_is_not_a_local_terminal(scenario):
    async with scenario(unreachable_home=True) as (manager, ctx, _):
        assert not await manager.check(ctx, action="rm -rf x", risk=RISK)
        blocked(ctx, "无法送达")
