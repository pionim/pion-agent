"""控制台协议。

每行传输一个 UTF-8 JSON 对象，单行上限 8 MiB，超出即断开该连接。
请求为 {"id": 整数, "op": 名字, ...参数}。成功应答为
{"id": 同一个, "ok": true, ...结果}，失败为
{"id": 同一个, "ok": false, "error": "中文说明"}。无法解析编号时 id 为 null。
事件为 {"event": 名字, ...字段}，没有 id。
套接字客户端发出首个普通请求后注册事件订阅。仅探测连接或请求 reload
的客户端不接收事件。

请求及结果
    status：无参数，返回下述状态快照。
    reload：无参数，重读配置，返回空对象，失败时附原因。
    send：text 作为主人的一条消息交给网关，返回空对象。
        可选 cwd 是启动本机对话时的绝对路径，仅用于这条消息触发的对话工具。
        /stop、/reset、/compress、/model 也按此方式交给网关。
    answer：message_id 和 value 来自提问卡片，返回空对象。
    history：limit 缺省 200。返回 session_id（可为 null）、
        messages（按时间排序，每项含 role 为 user/assistant/tool、text）。
        tool 项的 text 为空，另含 name、arguments 和 ok（布尔值）。
        隐去系统提示和压缩摘要。
    sessions：可选 query，limit 缺省 20。返回 sessions 列表，每项含
        id、created_at、count、preview、current（布尔值），搜索结果另含 snippet。
    switch：session_id 必须属于本地会话，且本地轮次须空闲，返回空对象。
    admin：argv 只允许 pairing、owner、model、toolsets、cron、plugins、mcp。返回 code、output。
        修改配置后自动热加载，失败原因附在 output 末尾。

事件字段
    text：delta。
    reasoning：text，当前思考时长的临时状态。
    tool_start：call_id、name、arguments。
    tool_result：call_id、output（超过 4000 字符截断并注明总长度）。
    tool_end：call_id、ok、seconds。
    finish：note（可为 null）。
    message：text。
    prompt：message_id、text、options（每项含 label、value）。
    prompt_closed：message_id、text。

状态快照
    mode 为 gateway 或 standalone，profile 为字符串，busy 为布尔值，
    session_id 为整数或 null，model、fallback 为「服务商/模型」或 null。
    providers 每项含 name、models（字符串列表）。
    toolsets 每项含 name、owner、restricted（后两者为布尔值）。
    channels 每项含 name、label、state（ok/error/off）、detail。
        包含启用的渠道和 api。standalone 下均为 off，detail 为「网关未运行」。
    plugins 每项含 name、version、source、state、detail。
        source 为 directory、package 或空字符串，state 为 loaded、failed、disabled 或 missing。
    mcp 每项含 name、state（disabled/connecting/connected/failed）、detail、tools（工具数）。
    hook_failures 为最近五条钩子失败记录，每项为 [来源, 钩子点, 原因]。
    pending 每项含 kind（user/group）、channel、code、id、name。
    approved 每项含 kind（user/group）、channel、id、name、owner（布尔值）。
    cron 每项含 id、name、schedule、state、next_run_at、last_status、deliver。
        next_run_at 为 ISO 8601 字符串或 null，deliver 为「渠道:种类:对话标识」或「不投递」。
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Protocol

from pion_agent.errors import UserFacingError


class BackendError(UserFacingError):
    """控制台请求或连接失败。"""


class Backend(Protocol):
    async def connect(self, on_event: Callable[[dict], Awaitable[None]]) -> None: ...

    async def request(self, op: str, **params) -> dict: ...

    async def close(self) -> None: ...

    closed: asyncio.Event
