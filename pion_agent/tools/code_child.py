"""生成写入脚本目录的工具桩，子进程仅依赖标准库。"""

_STUB = '''\
import json as _json
import os as _os
import socket as _socket


def _call(tool, arguments):
    request = {
        "token": _os.environ["PION_AGENT_CODE_TOKEN"],
        "tool": tool,
        "arguments": arguments,
    }
    with _socket.socket(_socket.AF_UNIX) as sock:
        sock.connect(_os.environ["PION_AGENT_CODE_SOCKET"])
        sock.sendall((_json.dumps(request) + "\\n").encode("utf-8"))
        with sock.makefile(encoding="utf-8") as stream:
            response = _json.loads(stream.readline())
    if "error" in response:
        raise RuntimeError(response["error"])
    result = response["result"]
    try:
        return _json.loads(result)
    except ValueError:
        return result
'''


def stub_source(names: list[str]) -> str:
    return _STUB + "".join(
        f"\n\ndef {name}(**kwargs):\n    return _call({name!r}, kwargs)\n"
        for name in names
    )
