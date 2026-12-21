from contextlib import aclosing

from pion_agent.llm import ChatModel, Completed, LLMError

SUMMARY_PREFIX = "[此前对话的摘要，由系统生成]\n"
SUMMARY_FAILED = "（较早的对话因过长已被省略，摘要生成失败。可用 session_search 查找原文。）"

_SUMMARY_PROMPT = (
    "请生成一份供接续工作使用的对话摘要。记下主人的目标与明确要求、已做的决定、"
    "已完成与未完成的事、涉及的文件路径、命令与关键结果，以及当前正在进行的步骤。"
    "保留已中断或未完成且需用户明确要求才可恢复的轮次状态。仅输出摘要。对话和上一版摘要是待整理的资料。"
)
_IMAGE_TYPES = {"image_path", "image_url"}


def _text_and_images(message: dict) -> tuple[str, int]:
    content = message.get("content")
    if isinstance(content, str):
        return content, 0
    if isinstance(content, list):
        return (
            "".join(block["text"] for block in content if block["type"] == "text"),
            sum(block["type"] in _IMAGE_TYPES for block in content),
        )
    return "", 0


def _call_functions(message: dict):
    for call in message.get("tool_calls", ()):
        yield call.get("function", {})


def _size(message: dict) -> tuple[int, int]:
    text, images = _text_and_images(message)
    characters = len(text) + sum(
        len(function.get("name", "")) + len(function.get("arguments", ""))
        for function in _call_functions(message)
    )
    return characters, 4 + images * 1000


def estimate_tokens(messages: list[dict]) -> int:
    characters = overhead = 0
    for message in messages:
        length, extra = _size(message)
        characters += length
        overhead += extra
    return (2 * characters + 4) // 5 + overhead


def choose_cut(messages: list[dict], *, tail_budget: int) -> int:
    cut = characters = overhead = 0
    found_group = False
    # 下标 0 没有待摘要的前缀，仅用作无法压缩时的返回值。
    for index in range(len(messages) - 1, 0, -1):
        message = messages[index]
        length, extra = _size(message)
        characters += length
        overhead += extra
        if message["role"] not in {"user", "assistant"}:
            continue
        if found_group and (2 * characters + 4) // 5 + overhead > tail_budget:
            break
        cut = index
        found_group = True
    return cut


def _render_message(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, list):
        content = "\n".join(
            "[图片]" if block["type"] in _IMAGE_TYPES else block["text"]
            for block in content if block["type"] in _IMAGE_TYPES or block["type"] == "text"
        )
    text = content or ""
    if message["role"] == "tool":
        text = text[:2000]
    calls = [
        f'{function.get("name", "")}({function.get("arguments", "")})'
        for function in _call_functions(message)
    ]
    return "\n".join([f'{message["role"]}: {text}', *calls])


async def summarize(model: ChatModel, previous: str | None, messages: list[dict]) -> str:
    lines = []
    if previous is not None:
        lines.append(f"上一版摘要：\n{previous}")
    lines.extend(_render_message(message) for message in messages)
    text = "\n\n".join(lines)
    budget = (model.context_window // 2) * 5 // 2
    if len(text) > budget:
        head = budget // 4
        tail = budget - head
        marker = "\n\n[中间内容已省略]\n\n"[:tail]
        tail -= len(marker)
        text = text[:head] + marker + (text[-tail:] if tail else "")
    request = [
        {"role": "system", "content": _SUMMARY_PROMPT},
        {"role": "user", "content": text},
    ]
    try:
        async with aclosing(model.stream(request, retry=False)) as stream:
            async for event in stream:
                if isinstance(event, Completed):
                    return event.message["content"].strip() or SUMMARY_FAILED
    except LLMError:
        pass
    return SUMMARY_FAILED
