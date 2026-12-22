"""飞书/Lark 开放平台接口约定。

REST 路径以 /open-apis 开头，平台域名由配置选择。自建应用用
POST /auth/v3/tenant_access_token/internal，JSON 传 app_id、app_secret；
响应的 tenant_access_token 与 expire（秒）在顶层。其余接口用 Bearer
令牌。JSON 响应以 code=0 表示成功。通用频控码 99991400 和发消息
频控码 230020 需要退避，x-ogw-ratelimit-reset 的单位为秒。

GET /bot/v3/info 返回顶层 bot，其中有 open_id、app_name。发消息用
POST /im/v1/messages?receive_id_type=chat_id，JSON 传 receive_id、msg_type
以及序列化为字符串的 content，返回 data.message_id。PATCH
/im/v1/messages/{message_id} 用同样的 content 字段更新卡片。发送
与更新时均需声明 config.update_multi=true。卡片用 JSON 1.0，发送
请求体应在 30 KB 以内。

POST /im/v1/images 用 multipart 传 image_type=message 与 image，
返回 data.image_key。POST /im/v1/files 传 file_type=stream、file_name
与 file，返回 data.file_key。GET /im/v1/messages/{message_id}/resources/
{file_key}?type=image|file 成功时返回二进制，语音使用 type=file。

事件 im.message.receive_v1 使用 schema 2.0 信封。header.event_id
标识投递；event.sender 含 sender_id.open_id 和 sender_type；
event.message 含 message_id、chat_id、chat_type、message_type、
JSON 字符串 content 及 mentions。mentions 条目含 key、id.open_id
和 name。新版卡片回调 card.action.trigger 使用同样的信封，
event 含 operator.open_id、token、action.value，以及
context.open_message_id 和 context.open_chat_id。回调可在 3 秒
内应答 toast，字段为 type 和 content。发送接口的 230099 表示卡片
创建失败，可回退为纯文本。

已核对 lark-oapi 1.9.0：长连接客户端是 lark_oapi.ws.Client，
start() 阻塞运行，使用 lark_oapi.ws.client.loop，没有公开的 stop()。
停止时结束专用循环的阻塞等待，取消 SDK 任务，由同一循环调用
异步 _disconnect() 关闭连接，再退出线程。EventDispatcherHandler
使用 builder("", "") 构建，分别用 register_p2_im_message_receive_v1
和 register_p2_card_action_trigger 注册同步处理器，卡片处理器返回
P2CardActionTriggerResponse。普通消息交回主循环异步处理，卡片
处理器从主循环取回限时应答。

Webhook 签名是 timestamp + nonce + Encrypt Key 的 UTF-8 字节与
原始 HTTP 正文拼接后的 SHA-256 十六进制摘要。加密正文的 encrypt
是 Base64 编码的 IV 与密文，AES-256-CBC 的密钥为 Encrypt Key 的
SHA-256 摘要，明文使用 PKCS#7 填充。URL 验证可不带签名头，只
回显通过 Verification Token 验证的 challenge。普通事件与回调用
header.token 校验 Verification Token。

依据：飞书开放平台的访问凭证、消息、卡片及回调文档，以及官方
Python SDK larksuite/oapi-sdk-python 的 auth/v3、im/v1 与事件模型。
"""

from pion_agent.channels.feishu.channel import FeishuChannel
from pion_agent.channels.feishu.client import FeishuClient
from pion_agent.channels.feishu.source import WebhookSource, WebsocketSource
from pion_agent.channels.registry import register_channel
from pion_agent.config import Config
from pion_agent.errors import UserFacingError
from pion_agent.i18n import resolve_language
from pion_agent.paths import Home


def factory(home: Home, config: Config, secrets: dict[str, str]) -> FeishuChannel | None:
    feishu = config.feishu
    if not feishu.enabled:
        return None
    required = ["FEISHU_APP_ID", "FEISHU_APP_SECRET"]
    if feishu.mode == "webhook":
        required.append("FEISHU_VERIFICATION_TOKEN")
    for name in required:
        if not secrets.get(name):
            raise UserFacingError(f"飞书渠道已启用，但 .env 里缺少 {name}，请运行 pion-agent setup")
    app_id, app_secret = secrets["FEISHU_APP_ID"], secrets["FEISHU_APP_SECRET"]
    source: WebhookSource | WebsocketSource
    if feishu.mode == "webhook":
        source = WebhookSource(
            feishu.webhook_host, feishu.webhook_port, feishu.webhook_path,
            verification_token=secrets["FEISHU_VERIFICATION_TOKEN"],
            encrypt_key=secrets.get("FEISHU_ENCRYPT_KEY", ""),
        )
    else:
        source = WebsocketSource(app_id, app_secret, domain=feishu.base_url)
    client = FeishuClient(app_id, app_secret, base_url=feishu.base_url)
    channel = FeishuChannel(home, feishu, client, source)
    channel.language = resolve_language(config.language)
    return channel


register_channel("feishu", factory)
