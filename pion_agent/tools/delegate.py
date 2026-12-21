"""在独立会话里运行子任务，只向调用者返回总结。"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from time import monotonic
from typing import Literal, TypedDict
from uuid import uuid4

from pion_agent.agent import Agent
from pion_agent.identity import Role
from pion_agent.store import Store
from pion_agent.tools.registry import (
    MAX_RESULT_CHARS,
    MODE_EXCLUDED,
    Tool,
    ToolContext,
)

_SUMMARY_LIMIT = 20_000
_CANCELLED = "子任务已取消。"
_TIMED_OUT = "子任务运行超时。"
Status = Literal["ok", "error", "timeout", "cancelled"]


class Result(TypedDict):
    goal: str
    status: Status
    summary: str
    seconds: float


@dataclass(frozen=True)
class _Task:
    goal: str
    context: str
    toolsets: frozenset[str] | None


@dataclass
class _Sink:
    text: list[str] = field(default_factory=list)
    note: str | None = None

    async def on_text(self, delta: str) -> None:
        self.text.append(delta)

    async def on_finish(self, *, note: str | None) -> None:
        self.note = note


@dataclass
class _Capacity:
    semaphore: asyncio.Semaphore
    callers: int = 0


_capacities: dict[Agent, _Capacity] = {}


@asynccontextmanager
async def _capacity(agent: Agent, limit: int) -> AsyncIterator[asyncio.Semaphore]:
    current = _capacities.get(agent)
    if current is None:
        current = _Capacity(asyncio.Semaphore(limit))
        _capacities[agent] = current
    current.callers += 1
    try:
        yield current.semaphore
    finally:
        current.callers -= 1
        if not current.callers:
            del _capacities[agent]


def _parse_tasks(args: dict) -> list[_Task]:
    if ("goal" in args) == ("tasks" in args):
        raise ValueError("goal 与 tasks 必须二选一。")
    if "tasks" in args and ("context" in args or "toolsets" in args):
        raise ValueError("使用 tasks 时须在各项内指定 context 和 toolsets。")
    items = args.get("tasks", [args])
    if not isinstance(items, list) or not 1 <= len(items) <= 10:
        raise ValueError("tasks 必须是包含 1 到 10 项的数组。")
    tasks = []
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise TypeError(f"第 {index} 项必须是对象。")
        goal, context = item.get("goal"), item.get("context", "")
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError(f"第 {index} 项的 goal 必须是非空字符串。")
        if not isinstance(context, str):
            raise TypeError(f"第 {index} 项的 context 必须是字符串。")
        toolsets = None
        if "toolsets" in item:
            values = item["toolsets"]
            if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
                raise ValueError(f"第 {index} 项的 toolsets 必须是字符串数组。")
            toolsets = frozenset(values)
        tasks.append(_Task(goal, context, toolsets))
    return tasks


def _child_toolsets(task: _Task, ctx: ToolContext) -> frozenset[str] | None:
    # 父轮配置是快照。子轮即使遇到配置重载也只能进一步收窄权限。
    turn, config = ctx.turn, ctx.config
    if turn.chat_kind != "dm":
        configured = config.group_toolsets.get(
            f"{turn.channel}:{turn.chat_id}", config.restricted_toolsets,
        )
    elif turn.role is Role.OWNER:
        configured = config.owner_toolsets
    elif turn.role is Role.RESTRICTED:
        configured = config.restricted_toolsets
    else:
        configured = ()
    toolsets = task.toolsets
    for limit in (configured, turn.toolsets):
        if limit is not None:
            toolsets = frozenset(limit) if toolsets is None else toolsets.intersection(limit)
    if turn.mode != "chat":
        if toolsets is None:
            # 定时轮与子轮的禁止项目前有包含关系，子轮会再应用自己的限制。
            return None
        toolsets -= MODE_EXCLUDED[turn.mode]
    return toolsets


def _noted(text: str, note: str) -> str:
    return f"{text}\n\n{note}" if text else note


async def _run_child(
    task: _Task, ctx: ToolContext, agent: Agent, store: Store, semaphore: asyncio.Semaphore,
) -> Result:
    async with semaphore:
        if ctx.cancel.is_set():
            return Result(goal=task.goal, status="cancelled", summary=_CANCELLED, seconds=0.0)
        started = monotonic()
        cancel = asyncio.Event()
        sink = _Sink()
        turn = replace(
            ctx.turn, conversation_key=f"delegate:{ctx.session_id}:{uuid4().hex}",
            mode="delegate", toolsets=_child_toolsets(task, ctx),
        )
        prompt = _noted(task.goal, f"背景：{task.context}") if task.context else task.goal
        worker = asyncio.create_task(agent.run_turn(
            turn, prompt, sink, cancel, max_iterations=ctx.config.delegation_max_iterations,
        ))
        status: Status
        deadline = asyncio.timeout(ctx.config.delegation_timeout)
        try:
            async with deadline:
                outcome = await asyncio.shield(worker)
            status, summary = outcome.status, outcome.text
            if status == "ok":
                # run_turn 的文本包含工具调用前的进度文字。会话最后一条是最终回复。
                session = store.current_session(turn.conversation_key)
                if session is not None:
                    summary = store.messages(session.id)[-1]["content"]
            elif sink.note:
                if sink.note.startswith("已达到单轮迭代上限"):
                    status = "ok"
                summary = _noted(summary, sink.note)
        except TimeoutError:
            if deadline.expired():
                status, summary = "timeout", _noted("".join(sink.text), _TIMED_OUT)
            else:
                status, summary = "error", "子任务运行失败（TimeoutError）。"
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling() and not ctx.cancel.is_set():
                raise
            status, summary = "cancelled", _CANCELLED
        except Exception as error:  # noqa: BLE001 — 单项的意外错误不应中断同批任务。
            # 未知异常可能含密钥、路径或请求内容，只暴露异常类型。
            status, summary = "error", f"子任务运行失败（{type(error).__name__}）。"
        finally:
            if deadline.expired() or asyncio.current_task().cancelling():
                cancel.set()
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
        return Result(
            goal=task.goal, status=status, summary=summary,
            seconds=round(monotonic() - started, 3),
        )


def _truncate(item: Result, limit: int) -> str:
    summary = item["summary"]
    if len(summary) <= limit:
        return summary
    notice = f"\n（已截断，总长度 {len(summary)} 字符）"
    if item["status"] == "timeout":
        notice += "\n" + _TIMED_OUT
    return summary[:max(0, limit - len(notice))] + notice


def _encode_results(results: list[Result]) -> str:
    def encode(limit: int) -> str:
        return json.dumps({"results": [
            {**item, "summary": _truncate(item, limit)} for item in results
        ]}, ensure_ascii=False)

    payload = encode(_SUMMARY_LIMIT)
    if len(payload) <= MAX_RESULT_CHARS:
        return payload
    # 注册表对整条结果还有长度限制。缩短各项总结，保留结构与每项的状态。
    low, high = 0, _SUMMARY_LIMIT
    payload = encode(low)
    while low + 1 < high:
        mid = (low + high) // 2
        candidate = encode(mid)
        if len(candidate) <= MAX_RESULT_CHARS:
            low, payload = mid, candidate
        else:
            high = mid
    return payload


async def delegate_task(args: dict, ctx: ToolContext) -> dict | str:
    try:
        tasks = _parse_tasks(args)
    except (TypeError, ValueError) as error:
        return {"error": str(error)}
    agent: Agent | None = ctx.services.get("agent")
    store: Store | None = ctx.services.get("store")
    if agent is None or store is None:
        return {"error": "子任务运行服务不可用。"}
    empty_results = [
        Result(goal=task.goal, status="cancelled", summary=_CANCELLED, seconds=0.0)
        for task in tasks
    ]
    # 给状态与截断说明保留空间，使任意输出仍能按 JSON 解读。
    if len(json.dumps(empty_results, ensure_ascii=False)) > MAX_RESULT_CHARS - 1000:
        return {"error": "子任务的 goal 总长度超过工具结果的容量。"}

    async with _capacity(agent, ctx.config.delegation_max_concurrent) as semaphore, (
        asyncio.TaskGroup()
    ) as group:
        workers = [group.create_task(_run_child(task, ctx, agent, store, semaphore)) for task in tasks]
        stop = group.create_task(ctx.cancel.wait())
        pending = set(workers)
        while pending and not ctx.cancel.is_set():
            done, _ = await asyncio.wait((*pending, stop), return_when=asyncio.FIRST_COMPLETED)
            pending.difference_update(done)
        if ctx.cancel.is_set():
            for worker in pending:
                worker.cancel()
        stop.cancel()
    if ctx.cancel.is_set():
        for result, worker in zip(empty_results, workers, strict=True):
            if not worker.cancelled():
                result["seconds"] = worker.result()["seconds"]
        return _encode_results(empty_results)
    return _encode_results([worker.result() for worker in workers])


_TASK_PROPERTIES = {
    "goal": {"type": "string", "description": "The task for the sub-agent."},
    "context": {"type": "string", "description": "Additional background for this task."},
    "toolsets": {"type": "array", "items": {"type": "string"}},
}
TOOLS = (Tool(
    "delegate_task", "delegation",
    "Run one or more independent sub-agent tasks and return their final summaries. "
    "Supply either a single goal or an array of tasks. Toolsets can only narrow access.",
    {
        "type": "object",
        "properties": {
            **_TASK_PROPERTIES,
            "tasks": {
                "type": "array", "minItems": 1, "maxItems": 10,
                "items": {"type": "object", "properties": _TASK_PROPERTIES, "required": ["goal"]},
            },
        },
    },
    delegate_task,
),)
