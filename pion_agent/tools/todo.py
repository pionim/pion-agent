from pion_agent.tools.registry import Tool, ToolContext

_STATUSES = ("pending", "in_progress", "completed", "cancelled")
_FIELDS = ("id", "content", "status")


async def _todo_list(args: dict, ctx: ToolContext) -> dict:
    merge = args.get("merge", False)
    if not isinstance(merge, bool):
        return {"error": "merge 必须是布尔值。"}

    store = ctx.services["store"]
    current = store.get_session_data(ctx.session_id, "todos") or []
    if "todos" in args:
        todos = args["todos"]
        if not isinstance(todos, list):
            return {"error": "todos 必须是数组。"}

        updates = {}
        for item in todos:
            if not isinstance(item, dict) or not all(
                isinstance(item.get(field), str) for field in _FIELDS
            ):
                return {"error": "每项任务必须包含字符串 id、content 和 status。"}
            if item["status"] not in _STATUSES:
                return {"error": "任务状态无效。"}
            if item["id"] in updates:
                return {"error": "同一次调用中任务 id 不能重复。"}
            updates[item["id"]] = {field: item[field] for field in _FIELDS}

        by_id = {item["id"]: item for item in current} if merge else {}
        by_id.update(updates)
        current = list(by_id.values())
        store.set_session_data(ctx.session_id, "todos", current)

    summary = dict.fromkeys(_STATUSES, 0)
    for item in current:
        summary[item["status"]] += 1
    return {"todos": current, "summary": {"total": len(current), **summary}}


TOOLS: list[Tool] = [
    Tool(
        name="todo_list",
        toolset="todo",
        description="Read, replace, or merge the current session's task list.",
        parameters={
            "type": "object",
            "properties": {
                "todos": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "content": {"type": "string"},
                            "status": {"type": "string", "enum": list(_STATUSES)},
                        },
                        "required": list(_FIELDS),
                    },
                },
                "merge": {"type": "boolean", "default": False},
            },
        },
        handler=_todo_list,
    ),
]
