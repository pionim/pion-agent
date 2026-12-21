"""网页搜索服务与受地址检查约束的网页抓取。"""

import asyncio
import ipaddress
import re
import socket
from dataclasses import dataclass
from html.parser import HTMLParser

import httpx

from .registry import Tool, ToolContext

_MAX_EXTRACT_BYTES = 5 * 1024 * 1024
_MAX_REDIRECTS = 5
_BRAVE_BASE_URL = "https://api.search.brave.com"
_IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


@dataclass(frozen=True)
class FetchResult:
    url: str
    status: int
    content_type: str
    body: bytes


class UnsafeURL(Exception):
    pass


def _is_public(address: _IPAddress) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return (
        address.is_global
        and not address.is_multicast
        and not address.is_reserved
        and not getattr(address, "is_site_local", False)
    )


async def checked_address(url: httpx.URL, allow_private: bool, resolver) -> _IPAddress:
    if url.scheme not in ("http", "https") or not url.host:
        raise UnsafeURL("只允许抓取带主机名的 HTTP 或 HTTPS 地址")
    if url.userinfo:
        raise UnsafeURL("网址不得包含账号或密码")
    host = url.raw_host.decode("ascii")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        port = url.port if url.port is not None else (443 if url.scheme == "https" else 80)
        resolve = resolver if resolver is not None else asyncio.get_running_loop().getaddrinfo
        records = await resolve(host, port, type=socket.SOCK_STREAM)
        addresses = [ipaddress.ip_address(record[4][0]) for record in records]
    else:
        addresses = [literal]
    if not addresses:
        raise ValueError(f"主机没有可用地址：{host}")
    if not allow_private and any(not _is_public(address) for address in addresses):
        raise UnsafeURL(f"Refusing to fetch a non-public address: {host}")
    return addresses[0]


_checked_address = checked_address


async def safe_fetch(
    url: str, ctx: ToolContext, *, max_bytes: int, timeout: float = 20, resolver=None,
) -> FetchResult:
    if max_bytes < 0:
        raise ValueError("读取上限不能为负数")
    target = httpx.URL(url)
    async with asyncio.timeout(timeout):
        for hop in range(_MAX_REDIRECTS + 1):
            address = await _checked_address(target, ctx.config.web_allow_private_hosts, resolver)
            pinned = target.copy_with(host=str(address))
            # 每跳独立建连，避免不同域名共用 IP 时复用错误的 TLS 会话。
            async with (
                httpx.AsyncClient(trust_env=False, follow_redirects=False) as client,
                client.stream(
                    "GET", pinned,
                    headers={"Host": target.netloc.decode("ascii"), "Accept-Encoding": "identity"},
                    extensions={"sni_hostname": target.raw_host.decode("ascii")},
                ) as response,
            ):
                location = response.headers.get("location")
                if 300 <= response.status_code < 400 and location:
                    if hop == _MAX_REDIRECTS:
                        raise ValueError(f"网页跳转超过 {_MAX_REDIRECTS} 次")
                    target = target.join(location)
                    continue
                content_type = response.headers.get("content-type", "")
                encoding = response.headers.get("content-encoding", "identity")
                if encoding.strip().lower() != "identity":
                    raise ValueError("网站返回了不支持的压缩响应")
                body = bytearray()
                if max_bytes:
                    async for chunk in response.aiter_raw():
                        body.extend(chunk[:max_bytes - len(body)])
                        if len(body) == max_bytes:
                            break
                return FetchResult(str(target), response.status_code, content_type, bytes(body))
    raise AssertionError("网页跳转循环未返回结果")


_HIDDEN_TAGS = frozenset({"script", "style", "noscript", "svg", "nav", "footer", "header", "aside", "form"})
_BLOCK_TAGS = frozenset({
    "address", "article", "blockquote", "br", "dd", "details", "dialog", "div", "dl", "dt",
    "fieldset", "figcaption", "figure", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "li",
    "main", "ol", "p", "pre", "section", "summary", "table", "td", "th", "tr", "ul",
})


class _TextParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.title = []
        self.text = []
        self.hidden = []
        self.in_title = False
        self.link = None

    def handle_starttag(self, tag, attrs):
        if tag in _HIDDEN_TAGS:
            self.hidden.append(tag)
        if self.hidden:
            return
        if tag == "title":
            self.in_title = True
        elif tag in _BLOCK_TAGS:
            self.text.append("\n")
        elif tag == "a":
            self.link = dict(attrs).get("href")

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
            return
        if tag == "title":
            self.in_title = False
        elif tag in _BLOCK_TAGS:
            self.text.append("\n")
        elif tag == "a" and self.link:
            self.text.append(f" ({self.link})")
            self.link = None

    def handle_data(self, data):
        if not self.hidden:
            if self.in_title:
                self.title.append(data)
            else:
                self.text.append(re.sub(r"\s+", " ", data))


def html_to_text(html: str) -> tuple[str, str]:
    parser = _TextParser()
    parser.feed(html)
    parser.close()
    title = " ".join("".join(parser.title).split())
    lines = (" ".join(line.split()) for line in "".join(parser.text).splitlines())
    return title, "\n".join(filter(None, lines))


def _decode(result: FetchResult) -> str:
    content_type = httpx.Headers({"content-type": result.content_type})
    # 复用 HTTPX 的 charset 解析，二进制专用 codec 回退到 UTF-8。
    encoding = httpx.Response(result.status, headers=content_type).charset_encoding or "utf-8"
    try:
        return result.body.decode(encoding, errors="replace")
    except LookupError:
        return result.body.decode("utf-8", errors="replace")


async def _extract_one(url: str, ctx: ToolContext, char_limit: int) -> dict:
    try:
        result = await safe_fetch(url, ctx, max_bytes=_MAX_EXTRACT_BYTES)
        if not 200 <= result.status < 300:
            return {"url": url, "error": f"网页返回 HTTP {result.status}"}
        mime = result.content_type.partition(";")[0].strip().lower()
        if mime in ("text/html", "application/xhtml+xml"):
            title, content = html_to_text(_decode(result))
        elif mime in ("text/plain", "application/json") or mime.endswith("+json"):
            title, content = "", _decode(result)
        else:
            return {"url": url, "error": f"Unsupported content type: {mime}"}
    except UnsafeURL as exc:
        return {"url": url, "error": str(exc)}
    except (ValueError, httpx.HTTPError, httpx.InvalidURL, OSError):
        return {"url": url, "error": "网页请求失败或地址无效"}
    truncated = len(content) > char_limit
    if truncated:
        head = char_limit * 7 // 10
        tail = char_limit - head
        content = f"{content[:head]}\n[… 正文已截断 …]\n{content[-tail:]}"
    return {"url": url, "title": title, "content": content, "truncated": truncated}


async def web_extract(args: dict, ctx: ToolContext) -> dict:
    urls = args["urls"]
    char_limit = args.get("char_limit", 15_000)
    if not isinstance(urls, list) or any(not isinstance(url, str) for url in urls[:5]):
        return {"error": "urls 必须是网址字符串数组"}
    if type(char_limit) is not int or char_limit < 2000:
        return {"error": "char_limit 必须是至少 2000 的整数"}
    results = await asyncio.gather(*(_extract_one(url, ctx, char_limit) for url in urls[:5]))
    return {"results": results}


def _search_available(ctx: ToolContext) -> bool:
    config = ctx.config.web_search
    if config is None:
        return False
    if config.provider == "searxng":
        return bool(config.base_url)
    return bool(ctx.secrets.get(config.api_key_env or ""))


async def web_search(args: dict, ctx: ToolContext) -> dict:
    config = ctx.config.web_search
    if config is None or not _search_available(ctx):
        return {"error": "未配置搜索服务或缺少搜索密钥"}
    query = args["query"]
    limit = args.get("limit", 5)
    if not isinstance(query, str) or type(limit) is not int:
        return {"error": "query 必须是字符串，limit 必须是整数"}
    limit = min(20, max(1, limit))
    headers = {}
    if config.provider == "searxng":
        url = f"{config.base_url.rstrip('/')}/search"
        params = {"q": query, "format": "json"}
    else:
        base_url = config.base_url or _BRAVE_BASE_URL
        url = f"{base_url.rstrip('/')}/res/v1/web/search"
        params = {"q": query, "count": limit}
        headers["X-Subscription-Token"] = ctx.secrets[config.api_key_env or ""]
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=20, follow_redirects=False) as client:
            response = await client.get(url, params=params, headers=headers)
            if not response.is_success:
                return {"error": f"搜索服务返回 HTTP {response.status_code}"}
            data = response.json()
        if config.provider == "brave":
            data = data.get("web", {})
        items = data.get("results", [])
        if not isinstance(items, list):
            return {"error": "搜索服务返回了无效的结果列表"}
        description_key = "content" if config.provider == "searxng" else "description"
        return {"results": [
            {
                "title": item.get("title") or "",
                "url": item.get("url") or "",
                "description": item.get(description_key) or "",
            }
            for item in items[:limit] if isinstance(item, dict)
        ]}
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, AttributeError):
        return {"error": "搜索服务请求失败或返回了无效数据"}


TOOLS: list[Tool] = [
    Tool("web_search", "web", "Search the web using the configured search provider.", {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
        },
        "required": ["query"],
    }, web_search, read_only=True, available=_search_available),
    Tool("web_extract", "web", "Extract readable content from up to five HTTP or HTTPS URLs.", {
        "type": "object",
        "properties": {
            "urls": {"type": "array", "items": {"type": "string"}, "maxItems": 5},
            "char_limit": {"type": "integer", "minimum": 2000, "default": 15_000},
        },
        "required": ["urls"],
    }, web_extract, read_only=True),
]
