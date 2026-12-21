import asyncio
import ipaddress
import json
import socket
from dataclasses import replace

import httpx
import pytest
from aiohttp import web as aiohttp_web

from pion_agent.agent import TurnContext
from pion_agent.config import WebSearchConfig, load_config, update_config
from pion_agent.errors import UserFacingError
from pion_agent.identity import Role
from pion_agent.tools import web
from pion_agent.tools.registry import ToolContext, ToolRegistry, toolsets_for


@pytest.fixture
def ctx(home):
    return ToolContext(
        TurnContext("test", "local", "1", Role.OWNER, "测试"),
        1, home, load_config(home), {}, asyncio.Event(), {},
    )


@pytest.fixture
def registry():
    result = ToolRegistry()
    for tool in web.TOOLS:
        result.register(tool)
    return result


@pytest.fixture
async def site():
    async def start(handler):
        app = aiohttp_web.Application()
        app.router.add_get("/{path:.*}", handler)
        runner = aiohttp_web.AppRunner(app)
        await runner.setup()
        runners.append(runner)
        server = aiohttp_web.TCPSite(runner, "127.0.0.1", 0)
        await server.start()
        return f"http://127.0.0.1:{runner.addresses[0][1]}"

    runners = []
    yield start
    for runner in runners:
        await runner.cleanup()


@pytest.fixture
def allow_private(ctx):
    ctx.config = replace(ctx.config, web_allow_private_hosts=True)


def dns(*addresses):
    async def resolve(host, port, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in addresses]

    return resolve


@pytest.fixture
def no_connections(monkeypatch):
    def fail(*args):
        pytest.fail("拒绝前尝试连接")

    monkeypatch.setattr(socket.socket, "connect", fail)


@pytest.fixture
def allow_test_ip(monkeypatch):
    # 只调整测试服务器 IP 的分类，实际解析、重定向及连接仍经过生产路径。
    real = web._is_public
    monkeypatch.setattr(web, "_is_public", lambda ip: str(ip) == "127.0.0.1" or real(ip))


@pytest.mark.parametrize("host", [
    "127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254/latest/meta-data",
    "[::1]", "[::ffff:127.0.0.1]", "0.0.0.0", "[fc00::1]", "[fe80::1]", "224.0.0.1",
])
async def test_refuses_loopback_and_private_literals(ctx, no_connections, host):
    with pytest.raises(web.UnsafeURL, match="Refusing to fetch a non-public address"):
        await web.safe_fetch(f"http://{host}/", ctx, max_bytes=32)


async def test_refuses_hostname_resolving_to_private(ctx, no_connections):
    with pytest.raises(web.UnsafeURL, match="non-public address: evil.example"):
        await web.safe_fetch("http://evil.example/", ctx, max_bytes=32, resolver=dns("10.0.0.1"))


async def test_refuses_when_any_resolved_address_is_private(ctx, no_connections):
    with pytest.raises(web.UnsafeURL, match="non-public address: evil.example"):
        await web.safe_fetch(
            "http://evil.example/", ctx, max_bytes=32, resolver=dns("8.8.8.8", "10.0.0.1"),
        )


async def test_refuses_redirect_to_private(ctx, site, allow_test_ip):
    async def handler(request):
        raise aiohttp_web.HTTPFound("http://169.254.169.254/")

    url = (await site(handler)).replace("127.0.0.1", "public.example")
    with pytest.raises(web.UnsafeURL, match="non-public address: 169.254.169.254"):
        await web.safe_fetch(url, ctx, max_bytes=32, resolver=dns("127.0.0.1"))


async def test_redirect_limit(ctx, site, allow_private):
    paths = []

    async def handler(request):
        paths.append(request.path)
        raise aiohttp_web.HTTPFound(f"/{len(paths)}")

    url = await site(handler)
    with pytest.raises(ValueError, match="5"):
        await web.safe_fetch(url, ctx, max_bytes=32)
    assert paths == ["/", "/1", "/2", "/3", "/4", "/5"]


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://example.com", "gopher://example.com"])
async def test_refuses_non_http_schemes(ctx, no_connections, allow_private, url):
    with pytest.raises(web.UnsafeURL):
        await web.safe_fetch(url, ctx, max_bytes=32)


async def test_connects_to_the_checked_address(ctx, site, allow_test_ip, monkeypatch):
    calls = []
    hosts = []

    async def handler(request):
        hosts.append(request.host)
        return aiohttp_web.Response(text="ok")

    async def resolve(host, port, **kwargs):
        calls.append((host, port))
        address = "127.0.0.1" if len(calls) == 1 else "10.0.0.1"
        return await dns(address)(host, port)

    server = await site(handler)
    url = server.replace("127.0.0.1", "public.example") + "/"
    port = int(server.rsplit(":", 1)[1])
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    result = await web.safe_fetch(url, ctx, max_bytes=32, resolver=resolve)
    assert result == web.FetchResult(url, 200, "text/plain; charset=utf-8", b"ok")
    assert calls == [("public.example", port)]
    assert hosts == [f"public.example:{port}"]


async def test_allow_private_hosts_flag_permits(ctx, site, allow_private):
    async def handler(request):
        return aiohttp_web.Response(text="内网")

    result = await web.safe_fetch(await site(handler), ctx, max_bytes=32)
    assert result.body.decode() == "内网"


async def dispatch(registry, ctx, name, **args):
    allowed = toolsets_for(ctx.turn.role, ctx.config, registry)
    return json.loads(await registry.dispatch(name, json.dumps(args), ctx, allowed))


async def test_restricted_user_is_subject_to_the_same_checks(ctx, registry, no_connections):
    ctx.turn = replace(ctx.turn, role=Role.RESTRICTED)
    url = "http://127.0.0.1/"
    assert await dispatch(registry, ctx, "web_extract", urls=[url]) == {
        "results": [{"url": url, "error": "Refusing to fetch a non-public address: 127.0.0.1"}],
    }


def test_extract_strips_scripts_and_nav_keeps_text_and_links():
    hidden = ("script", "style", "noscript", "svg", "nav", "footer", "header", "aside", "form")
    html = "".join(f"<{tag}><div>隐藏</div></{tag}>" for tag in hidden)
    _, content = web.html_to_text(
        html + '<p>Hello   world</p><p><a href="https://example.org/">Link</a> &amp; text</p>',
    )
    assert content == "Hello world\nLink (https://example.org/) & text"


def test_extract_title():
    assert web.html_to_text("<head><title> A &amp; B </title></head><body>正文</body>") == (
        "A & B", "正文",
    )


async def test_extract_truncates_head_and_tail(ctx, site, registry, allow_private):
    async def handler(request):
        return aiohttp_web.Response(text="a" * 1400 + "b" * 500 + "c" * 600)

    url = await site(handler)
    result, = (await dispatch(registry, ctx, "web_extract", urls=[url], char_limit=2000))["results"]
    assert result["truncated"] is True
    assert result["content"].startswith("a" * 1400)
    assert result["content"].endswith("c" * 600)
    assert "截断" in result["content"]
    assert "b" not in result["content"]


@pytest.mark.parametrize("mime, body", [("text/plain", "  abc\n"), ("application/json", '{ "a": 1 }')])
async def test_extract_plain_text_and_json_pass_through(ctx, site, registry, allow_private, mime, body):
    async def handler(request):
        return aiohttp_web.Response(text=body, content_type=mime)

    url = await site(handler)
    assert await dispatch(registry, ctx, "web_extract", urls=[url]) == {
        "results": [{"url": url, "title": "", "content": body, "truncated": False}],
    }


async def test_extract_unsupported_content_type(ctx, site, registry, allow_private):
    async def handler(request):
        return aiohttp_web.Response(body=b"abc", content_type="image/png")

    url = await site(handler)
    assert await dispatch(registry, ctx, "web_extract", urls=[url]) == {
        "results": [{"url": url, "error": "Unsupported content type: image/png"}],
    }


async def test_extract_one_bad_url_does_not_fail_others(ctx, site, registry, allow_private):
    async def handler(request):
        return aiohttp_web.Response(text="ok")

    url = await site(handler)
    bad = "file:///etc/passwd"
    first, second = (await dispatch(registry, ctx, "web_extract", urls=[bad, url]))["results"]
    assert first["url"] == bad and first["error"]
    assert second["url"] == url and second["content"] == "ok"


async def test_extract_at_most_five_urls(ctx, site, registry, allow_private):
    requested = []

    async def handler(request):
        requested.append(request.path)
        return aiohttp_web.Response(text="ok")

    base = await site(handler)
    urls = [f"{base}/{i}" for i in range(6)]
    results = (await dispatch(registry, ctx, "web_extract", urls=urls))["results"]
    assert [entry["url"] for entry in results] == urls[:5]
    assert sorted(requested) == [f"/{i}" for i in range(5)]


async def test_extract_stops_reading_at_max_bytes(ctx, site, allow_private):
    release = asyncio.Event()

    async def handler(request):
        response = aiohttp_web.StreamResponse()
        await response.prepare(request)
        await response.write(b"abcdef")
        await release.wait()
        return response

    try:
        result = await web.safe_fetch(await site(handler), ctx, max_bytes=4, timeout=2)
        assert result.body == b"abcd"
    finally:
        release.set()


def test_search_unavailable_without_config(ctx, registry):
    allowed = toolsets_for(ctx.turn.role, ctx.config, registry)
    assert [item["function"]["name"] for item in registry.schemas(ctx, allowed)] == ["web_extract"]
    ctx.config = replace(ctx.config, web_search=WebSearchConfig("brave", None, "SEARCH_KEY"))
    assert [item["function"]["name"] for item in registry.schemas(ctx, allowed)] == ["web_extract"]


async def test_search_searxng(ctx, site, registry):
    async def handler(request):
        assert request.path == "/search"
        assert dict(request.query) == {"q": "你好 a&b", "format": "json"}
        return aiohttp_web.json_response({
            "results": [{"title": "标题", "url": "https://example.org", "content": "正文"}],
        })

    ctx.config = replace(ctx.config, web_search=WebSearchConfig("searxng", await site(handler), None))
    assert await dispatch(registry, ctx, "web_search", query="你好 a&b") == {
        "results": [{"title": "标题", "url": "https://example.org", "description": "正文"}],
    }


@pytest.fixture
async def brave_site(ctx, site, monkeypatch):
    async def configure(handler):
        local = httpx.URL(await site(handler))
        original = httpx.AsyncHTTPTransport.handle_async_request

        async def route(transport, request):
            assert str(request.url.copy_with(query=None)) == (
                "https://api.search.brave.com/res/v1/web/search"
            )
            request.url = request.url.copy_with(scheme="http", host=local.host, port=local.port)
            return await original(transport, request)

        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", route)
        ctx.config = replace(ctx.config, web_search=WebSearchConfig("brave", None, "SEARCH_KEY"))
        ctx.secrets["SEARCH_KEY"] = "private-test-token"

    return configure


async def test_search_brave_uses_configured_base_url(ctx, registry, site):
    async def handler(request):
        assert request.path == "/proxy/res/v1/web/search"
        assert dict(request.query) == {"q": "你好 a&b", "count": "3"}
        assert request.headers["X-Subscription-Token"] == "private-test-token"
        return aiohttp_web.json_response({"web": {"results": [
            {"title": "Title", "url": "https://example.org", "description": "Body"},
        ]}})

    base = await site(handler)
    update_config(ctx.home, "web.search", {
        "provider": "brave", "base_url": f"{base}/proxy/", "api_key_env": "SEARCH_KEY",
    })
    ctx.config = load_config(ctx.home)
    ctx.secrets["SEARCH_KEY"] = "private-test-token"

    assert await dispatch(registry, ctx, "web_search", query="你好 a&b", limit=3) == {
        "results": [{"title": "Title", "url": "https://example.org", "description": "Body"}],
    }


@pytest.mark.parametrize("provider", ["brave", "searxng"])
@pytest.mark.parametrize("base_url", [
    "ftp://example.org", "/relative", "https:///search", "https://example.org:abc",
    "https://user:private-test-token@example.org", "https://example.org/?q=x",
    "https://example.org/#fragment",
])
def test_search_config_rejects_invalid_base_url(home, provider, base_url):
    update_config(home, "web.search", {"provider": provider, "base_url": base_url})
    with pytest.raises(UserFacingError, match=r"web\.search\.base_url") as error:
        load_config(home)
    assert "private-test-token" not in str(error.value)


async def test_searxng_ignores_api_key_env_and_never_sends_it(home, ctx, site, registry):
    update_config(home, "web.search", {
        "provider": "searxng", "base_url": "https://example.org", "api_key_env": "SEARCH_KEY",
    })
    assert load_config(home).web_search.provider == "searxng"

    async def handler(request):
        assert "private-test-token" not in str(request.headers) + request.path_qs
        return aiohttp_web.json_response({"results": []})

    ctx.config = replace(
        ctx.config, web_search=WebSearchConfig("searxng", await site(handler), "SEARCH_KEY"),
    )
    ctx.secrets["SEARCH_KEY"] = "private-test-token"
    assert await dispatch(registry, ctx, "web_search", query="pion") == {"results": []}


async def test_search_brave_sends_token_header(ctx, registry, brave_site):
    async def handler(request):
        assert request.headers["X-Subscription-Token"] == ctx.secrets["SEARCH_KEY"]
        assert dict(request.query) == {"q": "pion", "count": "5"}
        return aiohttp_web.json_response({"web": {"results": [
            {"title": "Title", "url": "https://example.org", "description": "Body"},
        ]}})

    await brave_site(handler)
    assert await dispatch(registry, ctx, "web_search", query="pion") == {
        "results": [{"title": "Title", "url": "https://example.org", "description": "Body"}],
    }


async def test_search_error_does_not_leak_key(ctx, registry, brave_site, caplog):
    async def handler(request):
        return aiohttp_web.Response(status=503, text=request.headers["X-Subscription-Token"])

    await brave_site(handler)
    result = await dispatch(registry, ctx, "web_search", query="pion")
    assert "503" in result["error"]
    assert ctx.secrets["SEARCH_KEY"] not in str(result)
    assert ctx.secrets["SEARCH_KEY"] not in caplog.text


async def test_search_limit_is_clamped(ctx, registry, brave_site):
    counts = []

    async def handler(request):
        counts.append(request.query["count"])
        return aiohttp_web.json_response({"web": {"results": [
            {"title": str(i), "url": "https://example.org", "description": ""} for i in range(25)
        ]}})

    await brave_site(handler)
    for provided, expected in [(99, 20), (0, 1)]:
        result = await dispatch(registry, ctx, "web_search", query="pion", limit=provided)
        assert len(result["results"]) == expected
    assert counts == ["20", "1"]


def test_ipv4_mapped_ipv6_uses_embedded_address():
    assert web._is_public(ipaddress.ip_address("::ffff:8.8.8.8"))
    assert not web._is_public(ipaddress.ip_address("::ffff:10.0.0.1"))


async def test_https_uses_original_hostname_for_tls(ctx, site, allow_test_ip, monkeypatch):
    import ssl

    from anyio.streams.tls import TLSStream

    tls_hosts = []

    async def handler(request):
        pytest.fail("TLS 测试不应发送明文 HTTP")

    async def inspect_tls(stream, *, ssl_context, hostname, **kwargs):
        assert ssl_context.check_hostname
        assert ssl_context.verify_mode == ssl.CERT_REQUIRED
        tls_hosts.append(hostname)
        raise ssl.SSLError("测试在握手前结束")

    monkeypatch.setattr(TLSStream, "wrap", staticmethod(inspect_tls))
    server = await site(handler)
    url = server.replace("http://127.0.0.1", "https://public.example")
    with pytest.raises(httpx.ConnectError, match="测试在握手前结束"):
        await web.safe_fetch(url, ctx, max_bytes=32, resolver=dns("127.0.0.1"))
    assert tls_hosts == ["public.example"]
