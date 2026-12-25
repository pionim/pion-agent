"""OpenAI 兼容入口，缺省关闭，启用后缺省监听 127.0.0.1。

GET /v1/models 返回模型列表，其中仅有配置的 model_name。
两个端点都要求 Authorization: Bearer <密钥>。无效或已吊销的密钥返回
401，错误对象的 type 为 invalid_request_error，code 为 invalid_api_key。
密钥决定主人或受限身份，发送者为 key:<密钥 ID>，显示名为密钥名称。

POST /v1/chat/completions 只将 messages 最后一条 user 消息交给网关。
content 可以是字符串，或由 text 与 image_url 组成的数组。图片必须是
data:image/...;base64, 内联图片。更早的消息不写入历史，system 消息也
不注入人设。忽略请求的 model。X-Pion-Session 可指定 1 至 64 个
ASCII 字母、数字、点、下划线或连字符。缺省取 system 消息的文字以
换行连接，再加换行和第一条 user 消息的文字，取 SHA-256 的前 16 位。
响应回传 X-Pion-Session，渠道对话标识为 <密钥 ID>:<会话>。

tools 与 functions 只校验形状，不交给模型：工具只在服务端执行，响应里
不会有 tool_calls。

无效 JSON、messages 为空、末条非 user、工具声明形状不对、tool_choice
或 function_call 不是 auto/none、n 大于 1、无效或超限图片、无效会话头
均返回 400，使用中文错误说明。请求体上限
为图片大小上限的 1.5 倍。每会话最多接纳 8 个未完成请求，入口总计
最多 64 个，超限返回 429。响应不带 CORS 头。

非流式返回 chat.completion，助手消息为全文，finish_reason 为 stop，
三项 usage 均为 0。整轮失败且无回复文字时返回 502。流式先发含
role: assistant 的 SSE 块，再发 content 增量，末块 finish_reason 为
stop，随后发 data: [DONE]。tool_progress 启用时插入带换行的
`▸ 工具名` 进度行。无输出达 15 秒发 SSE 注释。流式失败说明作为
文字发出。网关的整条文字回复同样可经两种模式返回。断开会中断正在
回答的轮次，或移除仍在排队的请求。

入口无按钮，不能提问。护栏批准由网关转交主对话和已连接的控制台，两者
都没有时立即拒绝。
"""

from pion_agent.apikeys import ApiKeyStore
from pion_agent.channels.api.channel import ApiChannel
from pion_agent.channels.registry import register_channel
from pion_agent.config import Config
from pion_agent.i18n import resolve_language
from pion_agent.paths import Home


def factory(home: Home, config: Config, secrets: dict[str, str]) -> ApiChannel | None:
    if not config.api.enabled:
        return None
    channel = ApiChannel(
        config.api, ApiKeyStore(home.api_keys_file),
        max_image_bytes=config.media_max_inbound_bytes,
    )
    channel.language = resolve_language(config.language)
    return channel


register_channel("api", factory)
