"""用 OpenAI SDK 验证已运行的 pion-agent 入口。"""

import argparse
import sys

from openai import OpenAI, OpenAIError


def _smoke(base_url: str, api_key: str, session: str | None) -> int:
    headers = {"X-Pion-Session": session} if session is not None else None
    with OpenAI(
        base_url=base_url, api_key=api_key, default_headers=headers, timeout=60, max_retries=0,
    ) as client:
        models = client.models.list().data
        if not models:
            print("入口没有返回模型。", file=sys.stderr)
            return 1

        model = models[0].id
        messages = [{"role": "user", "content": "请用一句话自我介绍。"}]
        response = client.chat.completions.create(model=model, messages=messages)
        first = response.choices[0].message.content or ""
        if not first:
            print("非流式对话没有返回文字。", file=sys.stderr)
            return 1
        print("非流式回复 " + first.replace(api_key, "***"), flush=True)

        messages.extend([
            {"role": "assistant", "content": first},
            {"role": "user", "content": "请再用一句话描述你的用途。"},
        ])
        with client.chat.completions.create(model=model, messages=messages, stream=True) as stream:
            chunks = [
                choice.delta.content for chunk in stream for choice in chunk.choices
                if choice.delta.content
            ]
        if not chunks:
            print("流式对话没有返回文字。", file=sys.stderr)
            return 1
        print("流式回复 " + "".join(chunks).replace(api_key, "***"), flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="验证运行中的 OpenAI 兼容入口")
    parser.add_argument("--base-url", required=True, help="入口的 API 地址，包含 /v1")
    parser.add_argument("--api-key", required=True, help="入口的访问密钥")
    parser.add_argument("--session", help="X-Pion-Session 会话标识")
    args = parser.parse_args()
    if not args.api_key:
        parser.error("访问密钥不能为空")
    try:
        return _smoke(args.base_url, args.api_key, args.session)
    except (OpenAIError, ValueError):
        print("入口请求失败，请检查访问密钥、入口地址与网关状态。", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("冒烟测试已中断。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
