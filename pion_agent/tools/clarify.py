from pion_agent.channels.base import Button
from pion_agent.tools.registry import Tool, ToolContext

_OUTCOMES = {
    "timeout": "timed_out",
    "cancelled": "cancelled",
    "undeliverable": "undelivered",
}


def _available(ctx: ToolContext) -> bool:
    prompter = ctx.services.get("prompter")
    return prompter is not None and prompter.can_prompt(ctx.turn.channel)


async def _clarify(args: dict, ctx: ToolContext) -> dict:
    questions = args.get("questions")
    if not isinstance(questions, list) or not 1 <= len(questions) <= 5:
        return {"error": "questions 必须包含 1 至 5 道问题。"}

    prepared = []
    for item in questions:
        if not isinstance(item, dict) or not isinstance(item.get("question"), str):
            return {"error": "每道题必须包含字符串 question。"}
        choices = item.get("choices", [])
        if not isinstance(choices, list) or len(choices) > 4 or not all(
            isinstance(choice, str) for choice in choices
        ):
            return {"error": "choices 必须是最多包含 4 个字符串的数组。"}
        prepared.append((item["question"], choices))

    responses = [
        {"question": question, "status": "unanswered", "answer": None}
        for question, _ in prepared
    ]
    prompter = ctx.services["prompter"]
    target = (ctx.turn.channel, ctx.turn.chat_id)
    for response, (question, choices) in zip(responses, prepared):
        labels = {str(index): choice for index, choice in enumerate(choices)}
        rows = [(Button(label, value),) for value, label in labels.items()]
        text = f"{question}\n也可以直接回复文字。" if choices else question
        answer = await prompter.ask(
            target, text, rows, timeout=ctx.config.approvals_timeout,
            accept_text=True, owner_only=False, only_user=ctx.turn.sender_id, cancel=ctx.cancel,
        )
        if answer.kind in _OUTCOMES:
            return {"responses": responses, "outcome": _OUTCOMES[answer.kind]}
        response["status"] = "answered"
        response["answer"] = labels[answer.value] if answer.kind == "button" else answer.value

    return {"responses": responses, "outcome": "submitted"}


TOOLS: list[Tool] = [
    Tool(
        name="clarify",
        toolset="clarify",
        description="Ask the current conversation one to five questions and wait for answers.",
        parameters={
            "type": "object",
            "properties": {
                "questions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 5,
                    "items": {
                        "type": "object",
                        "properties": {
                            "question": {"type": "string"},
                            "choices": {
                                "type": "array", "items": {"type": "string"}, "maxItems": 4,
                            },
                        },
                        "required": ["question"],
                    },
                },
            },
            "required": ["questions"],
        },
        handler=_clarify,
        read_only=False,
        available=_available,
    ),
]
