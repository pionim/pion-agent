from contextlib import asynccontextmanager

from fakes.model_server import FakeModelServer, http_error, reply


def test_estimate_counts_text_tool_calls_and_images():
    from pion_agent.compaction import estimate_tokens

    messages = [
        {"role": "user", "content": [
            {"type": "text", "text": "一二三"},
            {"type": "image_path", "path": "x" * 5000},
            {"type": "image_url", "image_url": {"url": "y" * 5000}},
        ]},
        {"role": "assistant", "content": "好", "tool_calls": [
            {"function": {"name": "get", "arguments": "{}"}},
        ]},
        {"role": "tool", "content": "1234"},
    ]
    assert estimate_tokens(messages) == 2018


def test_choose_cut_never_splits_tool_group():
    from pion_agent.compaction import choose_cut

    messages = [
        {"role": "user", "content": "查找"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "a"}, {"id": "b"}]},
        {"role": "tool", "content": "甲" * 50, "tool_call_id": "a"},
        {"role": "tool", "content": "乙" * 50, "tool_call_id": "b"},
        {"role": "user", "content": "继续"},
    ]
    for budget in range(65):
        assert choose_cut(messages, tail_budget=budget) in {0, 1, 4}


def test_choose_cut_keeps_last_group_even_if_huge():
    from pion_agent.compaction import choose_cut

    messages = [
        {"role": "user", "content": "查"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "a"}]},
        {"role": "tool", "content": "大" * 10000, "tool_call_id": "a"},
    ]
    assert choose_cut(messages, tail_budget=10) == 1


def test_choose_cut_nothing_to_summarize_returns_zero():
    from pion_agent.compaction import choose_cut

    assert choose_cut([], tail_budget=1) == 0
    assert choose_cut([{"role": "user", "content": "大" * 1000}], tail_budget=1) == 0


def test_choose_cut_prefers_earliest_point_within_budget():
    from pion_agent.compaction import choose_cut

    messages = [{"role": "user", "content": "12345"}] * 4
    assert choose_cut(messages, tail_budget=18) == 1
    assert choose_cut(messages, tail_budget=17) == 2
    assert choose_cut(messages, tail_budget=24) == 1


@asynccontextmanager
async def summary_service(window=128000):
    from pion_agent.config import ModelInfo, ProviderConfig, ResolvedModel
    from pion_agent.llm import ChatModel

    async with FakeModelServer() as server:
        info = ModelInfo(context_window=window)
        provider = ProviderConfig("摘要", server.base_url, "KEY", {"摘要模型": info})
        model = ChatModel([ResolvedModel(provider, "摘要模型", info, "test-key")])
        try:
            yield server, model
        finally:
            await model.aclose()


async def test_summarize_includes_previous_summary_and_truncates_tool_results():
    from pion_agent.compaction import summarize

    async with summary_service() as (server, model):
        server.script(reply("新摘要"))
        assert await summarize(model, "上一版的事实", [
            {"role": "user", "content": [
                {"type": "text", "text": "继续"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,PRIVATE"}},
            ]},
            {"role": "assistant", "content": "", "tool_calls": [
                {"function": {"name": "read", "arguments": '{"path":"/tmp/report"}'}},
            ]},
            {"role": "tool", "content": "甲" * 2000 + "超出的工具结果"},
        ]) == "新摘要"
        request, = server.requests
        text = "\n".join(item["content"] for item in request["messages"])
        assert "tools" not in request
        assert "上一版的事实" in text
        assert "甲" * 2000 in text
        assert "超出的工具结果" not in text
        assert "继续" in text and "[图片]" in text and "PRIVATE" not in text
        assert "read" in text and "/tmp/report" in text


async def test_summarize_failure_returns_placeholder():
    from pion_agent.compaction import SUMMARY_FAILED, summarize

    async with summary_service() as (server, model):
        server.script(http_error(400), reply(" \n "))
        messages = [{"role": "user", "content": "原文"}]
        assert await summarize(model, None, messages) == SUMMARY_FAILED
        assert await summarize(model, None, messages) == SUMMARY_FAILED
        assert len(server.requests) == 2


async def test_summary_budget_keeps_head_and_larger_tail():
    from pion_agent.compaction import summarize

    async with summary_service(window=400) as (server, model):
        server.script(reply("摘要"))
        await summarize(model, None, [
            {"role": "user", "content": "甲" * 350 + "需要删除的原文" + "乙" * 400},
        ])
        text = server.requests[0]["messages"][-1]["content"]
        assert "需要删除的原文" not in text and "省略" in text
        assert 100 <= text.count("甲") <= 125
        assert 350 <= text.count("乙") <= 375
