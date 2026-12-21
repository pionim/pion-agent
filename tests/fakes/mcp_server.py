"""SDK-based MCP server for stdio and loopback HTTP tests."""

import argparse
import asyncio
import os
import signal
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import (
    CallToolResult,
    ImageContent,
    ListToolsResult,
    TextContent,
    Tool,
    ToolAnnotations,
)


def server(*, weird=False, many=False, calls_file=None):
    specs = {
        "echo": {"text": "string"},
        "add": {"a": "number", "b": "number"},
        "slow": {"seconds": "number"},
        "big": {"size": "integer"},
        "fail": {},
        "image": {},
        "env": {"name": "string"},
        "die": {},
        "pid": {},
        "structured": {},
    }
    if weird:
        specs = {"get.item/v2": {}, "a.b": {}, "a_b": {}}
    if many:
        specs = {f"tool_{i:03d}": {} for i in range(300)}

    descriptions = {"echo": "x" * 1100, "get.item/v2": "查询条目\n说明第二行"}

    async def list_tools(ctx, params):
        return ListToolsResult(tools=[
            Tool(
                name=name, description=descriptions.get(name, name),
                inputSchema={
                    "type": "object", "required": list(properties),
                    "properties": {key: {"type": kind} for key, kind in properties.items()},
                },
                annotations=ToolAnnotations(readOnlyHint=name in {"slow", "echo", "add"}),
            )
            for name, properties in specs.items()
        ])

    async def call_tool(ctx, params):
        name = params.name
        if calls_file is not None:
            with calls_file.open("a", encoding="utf-8") as log:
                log.write(name + "\n")
        args = params.arguments or {}
        match name:
            case "echo":
                result = args["text"]
            case "add":
                result = str(args["a"] + args["b"])
            case "slow":
                print("慢工具已开始", file=sys.stderr, flush=True)
                await asyncio.sleep(args["seconds"])
                result = "finished"
            case "big":
                result = "x" * args["size"]
            case "fail":
                return CallToolResult(
                    isError=True, content=[TextContent(type="text", text="假服务器工具失败")],
                )
            case "image":
                return CallToolResult(
                    content=[ImageContent(type="image", mimeType="image/png", data="iVBORw0KGgo=")],
                )
            case "env":
                result = os.getenv(args["name"], "")
            case "die":
                os._exit(17)
            case "pid":
                result = str(os.getpid())
            case "structured":
                return CallToolResult(content=[], structuredContent={"count": 2})
            case _:
                result = name
        return CallToolResult(content=[TextContent(type="text", text=result)])

    return Server("fake", on_list_tools=list_tools, on_call_tool=call_tool)


def http_app(required_header, received, *, handshake_delay=0):
    from starlette.responses import Response

    app = server().streamable_http_app(json_response=True)

    async def with_header(scope, receive, send):
        if scope["type"] == "http":
            header = dict(scope["headers"]).get(b"authorization")
            first_request = not received
            received.append((scope["method"], header))
            if required_header is not None and header != required_header:
                await Response(status_code=401)(scope, receive, send)
                return
            if first_request and handshake_delay:
                await asyncio.sleep(handshake_delay)
        await app(scope, receive, send)

    return with_header


@asynccontextmanager
async def http_server(required_header=None, *, handshake_delay=0):
    received = []
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        app = http_app(required_header, received, handshake_delay=handshake_delay)
        config = uvicorn.Config(app, log_config=None, access_log=False)
        runner = uvicorn.Server(config)
        task = asyncio.create_task(runner.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(2):
                while not runner.started:
                    await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}/mcp", received
        finally:
            runner.should_exit = True
            await task


async def main():
    parser = argparse.ArgumentParser()
    for option in ("exit", "hang", "garbage", "weird", "many", "ignore-term"):
        parser.add_argument(f"--{option}", action="store_true")
    parser.add_argument("--pid-file")
    parser.add_argument("--calls-file", type=Path)
    parser.add_argument("--stderr")
    parser.add_argument("--stderr-size", type=int, default=0)
    parser.add_argument("--http", action="store_true")
    parser.add_argument("--require-header")
    options = parser.parse_args()
    if options.pid_file:
        Path(options.pid_file).write_text(str(os.getpid()))
    if options.exit:
        return
    if options.garbage:
        print("不是 JSON", flush=True)
    if options.stderr_size:
        sys.stderr.write("x" * options.stderr_size + "\n日志末尾\n")
        sys.stderr.flush()
    if options.stderr:
        print(options.stderr, file=sys.stderr, flush=True)
    if options.ignore_term:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if options.hang:
        await asyncio.Event().wait()
    if options.http:
        expected = options.require_header.encode() if options.require_header else None
        http = uvicorn.Config(http_app(expected, []), host="127.0.0.1", port=0, access_log=False)
        await uvicorn.Server(http).serve()
        return
    mcp = server(weird=options.weird, many=options.many, calls_file=options.calls_file)
    async with stdio_server() as (reader, writer):
        await mcp.run(reader, writer, mcp.create_initialization_options())
    if options.ignore_term:
        await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
