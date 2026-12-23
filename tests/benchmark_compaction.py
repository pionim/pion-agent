"""Run with python -m pytest -qs tests/benchmark_compaction.py."""

import asyncio
from statistics import median
from time import perf_counter

from fakes.model_server import reply
from test_agent import CTX, turn
from test_agent_compaction import answer, checkpoint, setup  # noqa: F401


async def test_prepared_compaction_latency(setup):  # noqa: F811
    chat, summaries, store, make_agent = setup
    cases = [(False, 0), (False, 0.25), (True, 0.25), (False, 1), (True, 1)]
    for prepared, delay in cases:
        samples = []
        for _ in range(3):
            agent = make_agent(compression_prepare=prepared)
            agent._new_session(CTX)
            chat.script(answer("答", usage=1495), reply("继续"))

            async def delayed_summary(request, payload, *, delay=delay):
                await asyncio.sleep(delay)
                return await reply("摘要")(request, payload)

            requests_before = len(summaries.requests)
            summaries.script(delayed_summary)
            await turn(agent, "短问题")
            # 模拟用户下一轮前有足够的空闲时间，测量预备命中的情况。
            await agent.when_models_idle()
            assert checkpoint(store) is None
            assert len(summaries.requests) == requests_before + int(prepared)
            start = perf_counter()
            result, _ = await turn(agent, "短追问")
            samples.append((perf_counter() - start) * 1000)
            assert result.status == "ok"
            assert checkpoint(store).summary == "摘要"
            assert len(summaries.requests) == requests_before + 1
        print(f"prepare={prepared} delay={delay * 1000:g} ms median={median(samples):.1f} ms")
