"""Pion IM Bot API 协议依据。

接口统一用 POST /bot/v1/<method>，除配对外带 Authorization: Bearer <Key>。
JSON 成功信封为 {ok: true, result}，失败为 {ok: false, error: {code, message}}。
限流时另有 error.retry_after 和 Retry-After，单位为秒。

- me.get 无参数，返回 id、username、name、is_personal。
- events.poll 接受 cursor（默认 0）、limit（1–100，默认 100）和 timeout
  （0–30 秒，服务端默认 0）。返回事件数组，按 seq 升序，含 seq >= cursor。
  下一批用已处理的最大 seq + 1。无事件时返回空数组。
- messages.send 接受 chat_id、content（文字为 type=text、text、可选 format）
  及可选 reply_markup。format 为 plain 或 markdown，默认 markdown。
  多段上传的第一段为 JSON payload，content.source 为 {"attach": "file"}，
  第二段为带文件名的 file，正文说明用 content.caption。支持 image（10 MiB）
  和 file（20 MiB），没有独立的 voice 发送类型。
- reply_markup.inline_keyboard 是按钮二维数组，最多 8 行且每行 1–8 个按钮。
  回调按钮含 text 和 callback_data，callback_data 占 1–64 个 UTF-8 字节。
- messages.edit 接受 chat_id、整数 message_id、text 和可选 reply_markup。
  省略 reply_markup 会清除键盘。messages.editMarkup 只替换或清除键盘。
- interactions.answer 接受 interaction_id、可选 text 和 show_alert，返回 true。
- files.get 接受 file_id，返回 file_id、size 和一小时有效的签名 URL。
  签名地址通过 GET 下载，自带鉴权。
- messages.startStream 接受 chat_id、可选 format、reply_markup，建立空消息。
- messages.appendStream 接受 chat_id、message_id、seq（从 1 递增的正 int32）、
  chunk（type=text_delta、text），返回 message_id、seq。
- messages.finishStream 接受 chat_id、message_id、可选 reply_markup。
- send、startStream、finishStream 都返回消息对象，含 message_id、chat、
  from、date、content，以及可选 status、reply_markup、edit_date。
- chats.sendAction 接受 chat_id、action（如 typing）和可选 text，返回 true。
- commands.set 接受 commands（各项含 command、description），返回 true。
- pair 无 Bearer，接受 source、name 和可选 host_label、agent_version。
  返回 verification_url、user_code（XXXX-XXXX）、device_code、interval、
  expires_in，后两者以秒计，通常为 5 和 600。
- pair/token 无 Bearer，接受 device_code，成功返回 token、bot_id、api_root。
  Key 以 bcn_bot_ 开头，只能领取一次。PAIRING_PENDING 为 428，
  PAIRING_SLOW_DOWN 为 429，PAIRING_EXPIRED 为 410，PAIRING_DENIED 为 403。

事件信封含 schema（"1"）、event_id、seq、event_type、create_time（Unix
毫秒）、bot_id 和 event。message.created 的 event 含 message 和可选
start_param。message.chat 含匿名 id 与 type="private"。message.from 为
{id, first_name, is_bot, 可选 avatar_url}，机器人自己的消息可为 null。
message.date 是 Unix 秒。content.type 区分 text、image、file 等，文字用
text、format 及可选 entities。图片和文件用 file（含 file_id、size、可选
name、mime_type、width、height）和可选 caption。当前服务端没有独立的
语音 Bot API 附件结构，客户端可读取沿用相同 file 结构的 voice 事件。
interaction.created 的 event 含 id、source.type（键盘为 keyboard_button）、
from、message（含整数 message_id 和 chat）及回调字符串 data。

普通正文上限 16000 个 Unicode 码点，流式追加单片 4000，累计 64000。
INVALID_TOKEN 为 401，POLL_PREEMPTED 和 WEBHOOK_ACTIVE 为 409，
INTERNAL 为 500，RATE_LIMITED 为 429。正文校验可返回 TEXT_EMPTY、
TEXT_TOO_LONG，流式还可返回 INVALID_SEQ、UNSUPPORTED_CHUNK_TYPE、
STREAM_SEQ_GAP、STREAM_ENDED、STREAM_LOST、STREAM_TOO_LONG。

每机器人每秒 30 次（events.poll、appendStream 除外）。send 和 startStream
等写操作另受每机器人每会话每秒 1 次限制。appendStream 每条消息每秒 20 次，
finishStream 和 sendAction 不占会话写额度。pair 和 pair/token 分别每 IP
每分钟 10 和 120 次，配对轮询另受 interval 限制。
"""

from pion_agent.channels.pion.channel import _MISSING_WEBHOOK_SECRET, PionChannel
from pion_agent.channels.pion.client import BotClient
from pion_agent.channels.registry import register_channel
from pion_agent.config import Config
from pion_agent.errors import UserFacingError
from pion_agent.i18n import resolve_language
from pion_agent.paths import Home


def factory(home: Home, config: Config, secrets: dict[str, str]) -> PionChannel | None:
    if not config.pion.enabled:
        return None
    webhook_secret = secrets.get("PION_WEBHOOK_SECRET", "")
    if config.pion.mode == "webhook" and not webhook_secret:
        raise UserFacingError(_MISSING_WEBHOOK_SECRET)
    for name in ("PION_BOT_TOKEN", "PION_API_ROOT"):
        if not secrets.get(name):
            raise UserFacingError(f"Pion IM渠道已启用，但 .env 里缺少 {name}，请运行 pion-agent setup")
    client = BotClient(secrets["PION_API_ROOT"], secrets["PION_BOT_TOKEN"])
    channel = PionChannel(home, config.pion, client, webhook_secret=webhook_secret)
    channel.language = resolve_language(config.language)
    return channel


register_channel("pion", factory)
