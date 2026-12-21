import asyncio
import signal
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from pion_agent.agent import TurnContext
from pion_agent.console.channel import ConsoleChannel
from pion_agent.errors import UserFacingError
from pion_agent.identity import Role
from pion_agent.kanban.approvals import RemoteApprovals
from pion_agent.kanban.boards import open_board
from pion_agent.kanban.db import Board, KanbanError, Run, StaleRun, Task
from pion_agent.paths import Home


class _LogSink:
    def __init__(self, secrets: tuple[str, ...]):
        self._channel = ConsoleChannel(secrets)
        self._text: list[str] = []

    async def on_text(self, delta: str) -> None:
        self._text.append(delta)

    async def on_finish(self, *, note: str | None) -> None:
        text = "".join(self._text)
        if text:
            self.write(text)
        if note:
            self.write(note)

    def write(self, text: str) -> None:
        print(self._channel.redact(text), flush=True)


def _prompt(board: Board, task: Task, current: Run, workspace: Path) -> str:
    lines = [
        f"看板任务 #{task.id}：{task.title}", task.body, f"工作区：{workspace}",
        "父任务结果：",
        *(f"#{parent.id} {parent.title}：{parent.result or '无'}" for parent in board.parents(task.id)),
        "评论与打回意见：",
        *(f"{comment.author}：{comment.body}" for comment in board.comments(task.id)),
    ]
    if current.kind == "review":
        lines.extend([
            f"实施人的完成摘要：{task.result or '无'}",
            "交付文件：", *task.artifacts,
            "请用 kanban_complete 通过评审、kanban_request_changes 打回，或 kanban_block 报告阻塞。",
        ])
    else:
        lines.append("请用 kanban_complete、kanban_request_review 或 kanban_block 结束这次运行。")
    return "\n".join(lines)


async def _heartbeat(board: Board, run_id: int, interval: float, cancel: asyncio.Event) -> None:
    while not cancel.is_set():
        await asyncio.sleep(interval)
        if cancel.is_set():
            return
        try:
            board.heartbeat(run_id)
        except StaleRun:
            cancel.set()
            return


async def run(home: Home, board_slug: str, task_id: int, run_id: int) -> int:
    from pion_agent.cli.main import build_runtime

    cancel = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, cancel.set)
    runtime = None
    sink = None
    try:
        try:
            runtime = build_runtime(home)
        except UserFacingError:
            print("无法加载看板工作进程的配置，请检查受让 profile。", flush=True)
            return 78
        sink = _LogSink(runtime.console_secrets)
        if runtime.agent is None:
            sink.write("受让 profile 没有配置对话模型。")
            return 78
        with closing(open_board(home, board_slug)) as board:
            try:
                task = board.get(task_id)
            except KanbanError:
                sink.write("指定的看板任务不存在。")
                return 0
            if task.current_run != run_id:
                sink.write("指定的看板运行已失效。")
                return 0
            current = board.get_run(run_id)
            if current.profile != home.profile:
                sink.write("指定运行属于另一个 profile。")
                return 0
            workspace = Path.cwd()
            config = replace(runtime.config, terminal_cwd=str(workspace))
            runtime.agent.reconfigure(config, runtime.secrets, runtime.model, runtime.summarizer)
            runtime._services.update(
                kanban_run={
                    "board": board, "task_id": task_id, "run_id": run_id, "kind": current.kind,
                    "workspace": workspace,
                },
                approvals=RemoteApprovals(home, config, cancel=cancel),
            )
            if config.mcp_servers:
                await runtime.start_services()
            beat = asyncio.create_task(
                _heartbeat(board, run_id, runtime.config.kanban_heartbeat_timeout / 5, cancel),
            )
            try:
                turn = TurnContext(
                    f"kanban:{board_slug}:{task_id}:{run_id}", "kanban", str(task_id),
                    Role.OWNER, f"看板任务 #{task_id}", mode="kanban",
                )
                result = await runtime.agent.run_turn(
                    turn, _prompt(board, task, current, workspace), sink, cancel,
                )
                return int(result.status == "error" and not cancel.is_set())
            finally:
                beat.cancel()
                await asyncio.gather(beat, return_exceptions=True)
    except Exception as error:  # noqa: BLE001 — 子进程统一记录错误并返回退出码。
        if sink is not None:
            sink.write(f"看板工作进程出错：{error}")
        return 0 if cancel.is_set() else 1
    finally:
        try:
            if runtime is not None:
                try:
                    await runtime.processes.shutdown()
                    await runtime.aclose()
                finally:
                    runtime.store.close()
        finally:
            loop.remove_signal_handler(signal.SIGTERM)
