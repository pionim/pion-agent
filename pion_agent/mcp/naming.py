import re
from collections.abc import Collection, Iterable
from hashlib import sha256


def _normalized(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", name)


def server_suffixes(servers: Iterable[str]) -> dict[str, str]:
    prefixes = {name: _normalized(f"mcp__{name}__") for name in servers}
    groups: dict[str, list[str]] = {}
    for name, prefix in prefixes.items():
        # 服务器名可含双下划线，两个不同的前缀也可能覆盖同一登记名。
        root = min((other for other in prefixes.values() if prefix.startswith(other)), key=len)
        groups.setdefault(root, []).append(name)
    return {name: f"_{index}" for group in groups.values() if len(group) > 1
            for index, name in enumerate(sorted(group), start=1)}


def tool_name(server: str, tool: str, taken: Collection[str], *, server_suffix: str = "") -> str:
    base = _normalized(f"mcp__{server}__{tool}")
    if not server_suffix and len(base) <= 64 and base not in taken:
        return base
    index = 0
    while True:
        raw = f"{server}\0{tool}\0{index}".encode("utf-8", errors="surrogatepass")
        suffix = f"_{sha256(raw).hexdigest()[:8]}{server_suffix}"
        candidate = f"{base[:64 - len(suffix)]}{suffix}"
        if candidate not in taken:
            return candidate
        index += 1
