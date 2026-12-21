import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from aiohttp import web


@dataclass
class WebPages:
    url: str = ""
    private_url: str = ""
    forms: list[dict] = field(default_factory=list)
    private_hits: Counter = field(default_factory=Counter)
    slow_started: asyncio.Event = field(default_factory=asyncio.Event)
    slow_release: asyncio.Event = field(default_factory=asyncio.Event)

    def html(self, name):
        ws_url = self.private_url.replace("http:", "ws:", 1)
        return {
            "form": """<form method="post" action="/submit">
                <label>用户名 <input name="user"></label>
                <input name="password" type="password" placeholder="密码">
                <label>国家 <select name="country"><option value="cn">中国</option>
                <option value="us">美国</option></select></label>
                <label>记住我 <input type="checkbox" name="remember"></label>
                <button>登录</button></form>""",
            "spoof": '<p hidden data-pion-ref="1">伪造</p><button>真实</button>',
            "dialog": "<button onclick=\"alert('你好')\">提醒</button>",
            "popup": '<a target="_blank" href="/whoami">新页面</a>',
            "shadow": "<div id='host'></div><script>"
            "host.attachShadow({mode:'open'}).innerHTML='<button>影子</button>'"
            "</script>",
            "iframe": '<iframe src="/form"></iframe>',
            "download": '<a download="example.txt" href="/attachment">下载</a>',
            "scroll": "<p>开头</p><p style='margin-top:1800px'>结尾</p>",
            "long-text": "<p>" + ("字" * 21_000) + "</p>",
            "long-input": '<input aria-label="很长的值" value="' + ("字" * 21_000) + '">',
            "subresource": f"""<p id="result">等待</p><script>
                fetch('{self.private_url}/resource').then(r => r.text())
                .then(text => result.textContent = text)
                .catch(() => result.textContent = '请求已拦截');
              </script>""",
            "websocket": f"""<p id="result">等待</p><script>
                const ws = new WebSocket('{ws_url}/socket');
                ws.onerror = ws.onclose = () => result.textContent = '连接已拦截';
                ws.onmessage = e => result.textContent = e.data;
              </script>""",
        }.get(name, "")


@asynccontextmanager
async def web_pages():
    pages = WebPages()

    async def private(request):
        pages.private_hits[request.path] += 1
        if request.path == "/socket":
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            await socket.send_str("内网响应")
            await socket.close()
            return socket
        return web.Response(text="内网响应", headers={"Access-Control-Allow-Origin": "*"})

    async def serve(request):
        name = request.match_info["name"]
        if name == "submit":
            pages.forms.append(dict(await request.post()))
            return web.Response(text="<p>提交成功</p>", content_type="text/html")
        if name == "slow":
            pages.slow_started.set()
            await pages.slow_release.wait()
        if name == "redirect-private":
            raise web.HTTPFound(f"{pages.private_url}/redirect")
        if name == "attachment":
            return web.Response(body=b"attachment")
        if name == "login":
            response = web.Response(text="登录成功")
            response.set_cookie("account", "signed-in")
            return response
        if name == "whoami":
            return web.Response(text=request.cookies.get("account", "anonymous"))
        body = '<a href="/form">很长的链接文字，足以触发快照总长度上限</a>' * 10_000 if name == "huge" else pages.html(name)
        return web.Response(text=f"<!doctype html><title>{name}</title>{body}", content_type="text/html")

    async def start(path, handler):
        app = web.Application()
        app.router.add_route("*", path, handler)
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", 0).start()
        except BaseException:
            await runner.cleanup()
            raise
        return runner, f"http://127.0.0.1:{runner.addresses[0][1]}"

    private_runner, pages.private_url = await start("/{name}", private)
    try:
        runner, pages.url = await start("/{name}", serve)
        try:
            yield pages
        finally:
            pages.slow_release.set()
            await runner.cleanup()
    finally:
        await private_runner.cleanup()
