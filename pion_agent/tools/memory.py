from pion_agent.identity import Role
from pion_agent.memory import MemoryError_, MemoryStore
from pion_agent.tools.registry import Tool, ToolContext

_ACTIONS = ("add", "replace", "remove")
_TARGETS = ("memory", "user")
_NOTE = (
    "Saved. The system prompt of this session is unchanged; "
    "the change is visible from the next session."
)


async def _memory(args: dict, ctx: ToolContext) -> dict:
    action = args.get("action")
    target = args.get("target")
    if action not in _ACTIONS:
        return {"error": "action must be add, replace, or remove."}
    if target not in _TARGETS:
        return {"error": "target must be memory or user."}

    store = ctx.services.get("memory")
    if store is None:
        store = MemoryStore(
            ctx.home,
            memory_char_limit=ctx.config.memory_char_limit,
            user_char_limit=ctx.config.user_char_limit,
        )
    try:
        if action == "add":
            store.add(target, args.get("content"))
        elif action == "replace":
            store.replace(target, args.get("old_text"), args.get("content"))
        else:
            store.remove(target, args.get("old_text"))
        entries = store.entries(target)
        used, limit = store.usage(target)
    except MemoryError_ as error:
        return {"error": str(error)}

    return {
        "ok": True,
        "target": target,
        "entries": entries,
        "usage": f"{used}/{limit}",
        "note": _NOTE,
    }


TOOLS: list[Tool] = [
    Tool(
        name="memory",
        toolset="memory",
        description=(
            "Save stable facts that remain useful across sessions. Use memory for the agent's "
            "own notes about environment facts, conventions, and lessons. Use user for facts "
            "about the owner, such as preferences, identity, and habits. Do not store one-off "
            "task progress. When nearly full, merge or remove old entries first."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": list(_ACTIONS)},
                "target": {"type": "string", "enum": list(_TARGETS)},
                "content": {"type": "string", "description": "New entry for add or replace."},
                "old_text": {
                    "type": "string",
                    "description": "Unique substring of the entry to replace or remove.",
                },
            },
            "required": ["action", "target"],
        },
        handler=_memory,
        available=lambda ctx: ctx.turn.chat_kind == "dm" and ctx.turn.role is Role.OWNER,
    ),
]
