from datetime import datetime

from pion_agent.identity import Role
from pion_agent.store import SearchHit, SearchScope, Store
from pion_agent.tools.registry import Tool, ToolContext


def _local_time(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M")


def _search(store: Store, query: str, scope: SearchScope, limit: int) -> dict:
    groups: dict[int, list[SearchHit]] = {}
    for hit in store.search_messages(query, scope, limit=limit * 8):
        matches = groups.setdefault(hit.session_id, [])
        if len(matches) < 3:
            matches.append(hit)

    sessions = []
    # Store 的命中按时间降序返回，字典保留各会话第一次命中的顺序。
    for session_id, matches in groups.items():
        session = store.get_session(session_id)
        if session is None:
            continue
        sessions.append({
            "session_id": session.id,
            "date": _local_time(session.created_at),
            "channel": session.conversation_key.split(":", 1)[0],
            "matches": [
                {"role": hit.role, "time": _local_time(hit.created_at), "snippet": hit.snippet}
                for hit in matches
            ],
        })
        if len(sessions) == limit:
            break

    result = {"query": query, "sessions": sessions}
    if not sessions:
        result["note"] = "No matches. Try fewer or different words."
    return result


async def _session_search(args: dict, ctx: ToolContext) -> dict:
    query = args.get("query", "")
    if not isinstance(query, str):
        return {"error": "query 必须是字符串。"}

    limit = args.get("limit", 5)
    if type(limit) is not int:
        return {"error": "limit 必须是整数。"}
    limit = max(1, min(10, limit))

    store = ctx.services["store"]
    if ctx.turn.role is Role.OWNER:
        scope = SearchScope(role="owner", exclude_session_id=ctx.session_id)
    else:
        # 同一个对话里早先以主人身份留下的会话，降为受限用户后也不可见。
        scope = SearchScope(
            role=ctx.turn.role.value,
            conversation_key=ctx.turn.conversation_key,
            exclude_session_id=ctx.session_id,
        )

    if query.strip():
        return _search(store, query, scope, limit)
    return {
        "sessions": [
            {
                "session_id": session.id,
                "date": _local_time(session.created_at),
                "channel": session.conversation_key.split(":", 1)[0],
                "messages": session.message_count,
                "first_message": session.first_user_text,
            }
            for session in store.list_sessions(scope, limit=limit)
        ],
    }


TOOLS: list[Tool] = [
    Tool(
        name="session_search",
        toolset="session_search",
        description="Search previous conversations for text, or omit the query to list recent sessions.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "default": 5, "minimum": 1, "maximum": 10},
            },
        },
        handler=_session_search,
        read_only=True,
        available=lambda ctx: ctx.services.get("store") is not None,
    ),
]
