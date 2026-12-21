import asyncio

from pion_agent.console import BackendError


def status(**overrides):
    return {
        "mode": "gateway", "profile": "default", "busy": False,
        "session_id": 12, "model": "测试/gpt-x", "fallback": None,
        "media": {"image": None, "transcription": None, "speech": None, "auto_reply": "off"},
        "browser": {"installed": False, "running": False, "contexts": 0, "persist_login": False},
        "providers": [{"name": "测试", "models": ["gpt-x"]}],
        "toolsets": [{"name": "web", "owner": True, "restricted": True}],
        "channels": [
            {"name": "pion", "label": "Pion IM", "state": "ok", "detail": ""},
            {"name": "telegram", "label": "Telegram", "state": "off", "detail": ""},
            {"name": "feishu", "label": "飞书", "state": "error", "detail": "连接失败"},
        ],
        "pending": [{"kind": "user", "channel": "pion", "code": "ABCD",
                     "id": "u1", "name": "访客"}],
        "approved": [],
    } | overrides


class FakeBackend:
    def __init__(self, **responses):
        self.requests = []
        self.responses = {
            "status": status(), "history": {"session_id": 12, "messages": []},
            "admin": {"code": 0, "output": ""}, "send": {}, "answer": {},
        } | responses
        self.closed = asyncio.Event()
        self.closed.set()
        self._on_event = None

    async def connect(self, on_event):
        self._on_event = on_event
        self.closed.clear()

    async def request(self, op, **params):
        if self.closed.is_set():
            raise BackendError("网关已断开")
        self.requests.append((op, params))
        response = self.responses[op]
        if callable(response):
            response = response(params)
        if isinstance(response, BackendError):
            raise response
        return response

    async def close(self):
        self.drop()
        self._on_event = None

    async def emit(self, event):
        assert not self.closed.is_set()
        await self._on_event(event)

    def drop(self):
        self.closed.set()
