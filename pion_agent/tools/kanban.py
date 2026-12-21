from contextlib import closing, nullcontext
from dataclasses import asdict
from datetime import datetime

from pion_agent.identity import Role
from pion_agent.kanban.boards import open_board
from pion_agent.kanban.db import KanbanError, StaleRun
from pion_agent.profiles import list_profiles
from pion_agent.tools.registry import Tool, ToolContext


def _data(record):
    return {
        key: value.isoformat() if isinstance(value, datetime) else value
        for key, value in asdict(record).items()
    }


def _profile(ctx, name):
    if name is None:
        return
    names = [info.name for info in list_profiles({"PION_AGENT_HOME": str(ctx.home.base_root)})]
    if name not in names:
        raise KanbanError(f"profile 不存在：{name}。可选：{', '.join(names)}")


def _available(ctx: ToolContext, scope: str) -> bool:
    turn = ctx.turn
    if turn.role is not Role.OWNER or turn.chat_kind != "dm":
        return False
    if turn.mode == "chat":
        return scope in {"both", "chat"}
    run = ctx.services.get("kanban_run")
    return turn.mode == "kanban" and run is not None and scope in {
        "both", "worker", run["kind"],
    }


async def _report(name, board, run, args, ctx):
    task_id, run_id = run["task_id"], run["run_id"]
    try:
        task = board.get(task_id)
        if task.current_run != run_id:
            raise StaleRun("这次运行已失效")
        actor = ctx.home.profile
        if name == "block":
            task = board.block(task_id, args["reason"], actor=actor, run_id=run_id)
        elif name == "request_changes":
            task = board.request_changes(task_id, args["reason"], actor=actor, run_id=run_id)
        else:
            reviewer = args.get("reviewer", ctx.config.kanban_reviewer)
            if name == "request_review":
                _profile(ctx, reviewer)
            artifacts = task.artifacts if run["kind"] == "review" else ()
            if "artifacts" in args:
                paths = args["artifacts"]
                if not isinstance(paths, list) or any(not isinstance(path, str) for path in paths):
                    raise KanbanError("交付文件必须是路径字符串列表")
                from pion_agent.kanban.workspace import save_artifacts

                if paths:
                    artifacts = save_artifacts(ctx.home, board, task, run["workspace"], paths)
            if name == "complete":
                task = board.complete(
                    task_id, args["summary"], actor=actor, run_id=run_id, artifacts=artifacts,
                )
            else:
                task = board.request_review(
                    task_id, args["summary"], run_id=run_id, reviewer=reviewer, artifacts=artifacts,
                )
    except StaleRun:
        ctx.cancel.set()
        return {"error": "这次看板运行已失效", "final": True}
    ctx.cancel.set()
    return {**_data(task), "final": True}


def _tool(name, description, scope, required=(), **properties):
    async def handler(args, ctx):
        run = ctx.services["kanban_run"] if ctx.turn.mode == "kanban" else None
        source = nullcontext(run["board"]) if run else closing(open_board(ctx.home))
        with source as board:
            actor = ctx.home.profile
            if scope in {"worker", "work", "review"}:
                return await _report(name, board, run, args, ctx)
            if name == "list":
                return {"tasks": [_data(task) for task in board.list(**args)]}
            if name == "create":
                _profile(ctx, args.get("assignee"))
                if run:
                    args.setdefault("parents", [run["task_id"]])
                    subscriptions = [
                        (sub.profile, sub.channel, sub.chat_id, sub.mode)
                        for sub in board.subscriptions(task_id=run["task_id"])
                    ]
                else:
                    subscriptions = [(actor, ctx.turn.channel, ctx.turn.chat_id, ctx.config.kanban_subscribe_mode)]
                task, created = board.create_task(created_by=actor, subscriptions=subscriptions, **args)
                return {**_data(task), "created": created}
            if name == "link":
                board.link(args["parent_id"], args["child_id"], actor=actor)
                return {"ok": True}
            task_id = args.get("task_id", run["task_id"] if run else None)
            if task_id is None:
                return {"error": "请提供 task_id"}
            if name == "show":
                return {
                    **_data(board.get(task_id)),
                    "parents": [_data(task) for task in board.parents(task_id)],
                    "children": [_data(task) for task in board.children(task_id)],
                    "comments": [_data(comment) for comment in board.comments(task_id)],
                    "runs": [_data(item) for item in board.runs(task_id)[-5:]],
                }
            if name == "comment":
                return _data(board.comment(task_id, actor, args["body"]))
            if name == "unblock":
                return _data(board.unblock(task_id, actor=actor))
            _profile(ctx, args["assignee"])
            return _data(board.assign(task_id, args["assignee"], actor=actor))

    return Tool(
        f"kanban_{name}", "kanban", description,
        {
            "type": "object",
            "properties": {
                key: {"type": value} if isinstance(value, str) else value
                for key, value in properties.items()
            },
            "required": list(required),
        },
        handler, read_only=name in {"show", "list"}, available=lambda ctx: _available(ctx, scope),
    )


_ARTIFACTS = {"type": "array", "items": {"type": "string"}}
TOOLS = [
    _tool("show", "Show a task, its dependencies, comments and recent runs.", "both",
          task_id="integer"),
    _tool("list", "List tasks on the board.", "both",
          status="string", assignee="string", limit="integer"),
    _tool("create", "Create a task on the board.", "both", ("title",),
          title="string", assignee="string", body="string",
          parents={"type": "array", "items": {"type": "integer"}},
          priority="integer", workspace="string", triage="boolean", idempotency_key="string",
          max_runtime="integer"),
    _tool("comment", "Add a comment to a task.", "both", ("task_id", "body"),
          task_id="integer", body="string"),
    _tool("link", "Link a parent task to a dependent task.", "both", ("parent_id", "child_id"),
          parent_id="integer", child_id="integer"),
    _tool("complete", "Complete the current task or approve it in review.", "worker", ("summary",),
          summary="string", artifacts=_ARTIFACTS),
    _tool("block", "Block the current task with a reason.", "worker", ("reason",), reason="string"),
    _tool("request_review", "Submit the current task for review.", "work", ("summary",),
          summary="string", reviewer="string", artifacts=_ARTIFACTS),
    _tool("request_changes", "Return the task to its implementer.", "review", ("reason",),
          reason="string"),
    _tool("unblock", "Unblock a task.", "chat", ("task_id",), task_id="integer"),
    _tool("assign", "Assign a task to a profile.", "chat", ("task_id", "assignee"),
          task_id="integer", assignee="string"),
]
