import asyncio
import json
import time
from collections import deque
from collections.abc import Awaitable, Callable

from aiohttp import web

Step = Callable[[web.Request, dict], Awaitable[web.StreamResponse]]


async def _start_stream(request: web.Request) -> web.StreamResponse:
    response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
    await response.prepare(request)
    return response


def _chunk_writer(response: web.StreamResponse, payload: dict):
    metadata = {
        "id": "chatcmpl-fake",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": payload["model"],
    }

    async def write(delta=None, *, finish_reason=None, usage=None):
        choices = (
            []
            if delta is None
            else [
                {
                    "index": 0,
                    "delta": delta,
                    "finish_reason": finish_reason,
                    "logprobs": None,
                }
            ]
        )
        chunk = {**metadata, "choices": choices, "usage": usage}
        await response.write(
            f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode()
        )

    return write


def reply(text, *, chunks=None, reasoning=None):
    async def step(request, payload):
        response = await _start_stream(request)
        write = _chunk_writer(response, payload)
        await write({"role": "assistant", "content": ""})
        if reasoning is not None:
            await write({"reasoning_content": reasoning})
        for chunk in [text] if chunks is None else chunks:
            await write({"content": chunk})
        await write({}, finish_reason="stop")
        if (payload.get("stream_options") or {}).get("include_usage"):
            await write(
                usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
            )
        await response.write(b"data: [DONE]\n\n")
        return response

    return step


def tool_calls(*calls, text="", usage=None):
    async def step(request, payload):
        response = await _start_stream(request)
        write = _chunk_writer(response, payload)
        await write({"role": "assistant", "content": text})
        for index, call in enumerate(calls):
            name, arguments, *ids = call
            midpoint = len(arguments) // 2
            await write(
                {
                    "tool_calls": [
                        {
                            "index": index,
                            "id": ids[0] if ids else f"call_{index}",
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": arguments[:midpoint],
                            },
                        }
                    ]
                }
            )
            await write(
                {
                    "tool_calls": [
                        {
                            "index": index,
                            "function": {"arguments": arguments[midpoint:]},
                        }
                    ]
                }
            )
        await write({}, finish_reason="tool_calls")
        if usage is not None and (payload.get("stream_options") or {}).get("include_usage"):
            await write(usage=usage)
        await response.write(b"data: [DONE]\n\n")
        return response

    return step


def http_error(status, body=None):
    async def step(request, payload):
        if body is None:
            return web.json_response(
                {"error": {"message": "脚本指定的错误"}}, status=status
            )
        if isinstance(body, str):
            return web.Response(text=body, status=status)
        return web.json_response(body, status=status)

    return step


def drop_after(text):
    async def step(request, payload):
        response = await _start_stream(request)
        write = _chunk_writer(response, payload)
        await write({"role": "assistant", "content": text})
        transport = request.transport
        assert transport is not None
        transport.close()
        return response

    return step


def hang():
    async def step(request, payload):
        await asyncio.Future()

    return step


class FakeModelServer:
    def __init__(self):
        self.requests: list[dict] = []
        self._steps: deque[Step] = deque()
        self.model_list_requests: list[dict[str, str]] = []
        self._model_list_steps: deque[Step] = deque()
        self.media_requests: dict[str, list[dict]] = {
            purpose: [] for purpose in ("image", "transcription", "speech")
        }
        self._media_steps: dict[str, deque[Step]] = {
            purpose: deque() for purpose in self.media_requests
        }

    def script(self, *steps):
        self._steps.extend(steps)

    def script_models(self, body, *, status=200, delay=0, headers=None):
        async def step(request, payload):
            if delay:
                await asyncio.sleep(delay)
            if isinstance(body, bytes):
                return web.Response(body=body, status=status, headers=headers)
            return web.json_response(body, status=status, headers=headers)

        self._model_list_steps.append(step)

    async def _list_models(self, request):
        self.model_list_requests.append(dict(request.headers))
        if not self._model_list_steps:
            raise web.HTTPBadRequest(text="假模型服务没有剩余的模型列表应答步骤")
        return await self._model_list_steps.popleft()(request, {})

    def script_media(self, purpose, body, *, delay=0, status=200):
        async def step(request, payload):
            if delay:
                await asyncio.sleep(delay)
            if isinstance(body, bytes):
                return web.Response(body=body, status=status)
            return web.json_response(body, status=status)

        self._media_steps[purpose].append(step)

    async def _serve_media(self, request, purpose):
        if purpose == "transcription":
            payload = {}
            parts = await request.multipart()
            async for part in parts:
                if part.name == "file":
                    payload["filename"] = part.filename
                    payload["file"] = bytes(await part.read())
                else:
                    payload[part.name] = await part.text()
        else:
            payload = await request.json()
        self.media_requests[purpose].append(payload)
        steps = self._media_steps[purpose]
        if not steps:
            raise web.HTTPBadRequest(text="假模型服务没有剩余的媒体应答步骤")
        return await steps.popleft()(request, payload)

    async def _image(self, request):
        return await self._serve_media(request, "image")

    async def _transcription(self, request):
        return await self._serve_media(request, "transcription")

    async def _speech(self, request):
        return await self._serve_media(request, "speech")

    async def _complete(self, request: web.Request) -> web.StreamResponse:
        payload = await request.json()
        self.requests.append(payload)
        if not self._steps:
            raise web.HTTPBadRequest(text="假模型服务没有剩余的应答步骤")
        return await self._steps.popleft()(request, payload)

    async def __aenter__(self):
        app = web.Application()
        app.router.add_get("/v1/models", self._list_models)
        app.router.add_post("/v1/chat/completions", self._complete)
        app.router.add_post("/v1/images/generations", self._image)
        app.router.add_post("/v1/audio/transcriptions", self._transcription)
        app.router.add_post("/v1/audio/speech", self._speech)
        self._runner = web.AppRunner(
            app, handler_cancellation=True, shutdown_timeout=0.1
        )
        await self._runner.setup()
        try:
            await web.TCPSite(self._runner, "127.0.0.1", 0).start()
        except BaseException:
            await self._runner.cleanup()
            raise
        port = self._runner.addresses[0][1]
        self.base_url = f"http://127.0.0.1:{port}/v1"
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self._runner.cleanup()
