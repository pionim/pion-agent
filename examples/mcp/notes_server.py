"""在安装了 MCP 支持的 Python 环境里运行 python notes_server.py <已存在的目录>。"""

import os
import sys
from pathlib import Path

from mcp.server import MCPServer
from mcp.types import ToolAnnotations


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("请提供一个笔记目录。")
    directory = Path(sys.argv[1])
    if not directory.is_dir():
        raise SystemExit("笔记目录不存在或不是目录。")

    notes = directory / "notes.txt"
    server = MCPServer("notes")

    def open_private(path: str, flags: int) -> int:
        return os.open(path, flags | os.O_NOFOLLOW, 0o600)

    @server.tool()
    def add_note(text: str) -> str:
        """Append a note to the notebook."""
        with open(notes, "a", encoding="utf-8", opener=open_private) as file:
            os.fchmod(file.fileno(), 0o600)
            file.write(text + "\n")
        return "已记下。"

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def list_notes() -> str:
        """Read all notes in the notebook."""
        try:
            with open(notes, "r", encoding="utf-8", opener=open_private) as file:
                return file.read().rstrip("\n") or "还没有笔记。"
        except FileNotFoundError:
            return "还没有笔记。"

    server.run("stdio")


if __name__ == "__main__":
    main()
