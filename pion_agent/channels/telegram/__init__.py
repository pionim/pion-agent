"""Telegram 渠道的 Bot API 接口事实。

来源：https://core.telegram.org/bots/api 与 https://core.telegram.org/bots/faq 。

- API 方法地址为 /bot<Token>/<method>；JSON 请求的响应含 ok、result，
  失败响应可含 error_code、description、parameters。上传用 multipart/form-data。
- getMe 验证身份；getUpdates 用 timeout 长轮询，offset 大于某条更新的
  update_id 即确认该更新。setWebhook 与 getUpdates 互斥，deleteWebhook
  可恢复轮询。Webhook 的 secret_token 通过 X-Telegram-Bot-Api-Secret-Token
  请求头返回。更新最多保留 24 小时，无更新满一周后新 update_id 可能随机生成。
- sendMessage / editMessageText 文字上限是解析实体后 4096 字符，可用
  parse_mode=HTML；内联键盘按钮的 callback_data 为 1–64 字节。
  sendChatAction 设置输入状态，setMyCommands 设置菜单，
  answerCallbackQuery 确认按钮事件。
- sendPhoto 的云端 API 上传上限为 10 MB，sendDocument 为 50 MB，
  两者的 caption 最多 1024 字符。getFile 返回 file_path，
  从 /file/bot<Token>/<file_path> 下载；云端 API 下载上限为 20 MB。
- 429 的 parameters.retry_after 指示重试前等待的秒数。401 表示未通过鉴权，
  409 可由并行轮询或 Webhook 与轮询冲突引起。重复编辑相同内容可返回
  400，description 含 message is not modified。
- 群消息的 entities（说明文字用 caption_entities）可含 mention、
  text_mention、bot_command。offset 和 length 按 UTF-16 码元计数。
  默认隐私模式限制群消息投递，例如机器人收到明确发给它的命令、
  对其消息的回复等；机器人为管理员或关闭隐私模式时可收到更多群消息。
- 动画和实况照片可能分别附带兼容用的 document 和 photo 字段。
"""

from pion_agent.channels.registry import register_channel
from pion_agent.channels.telegram.channel import (
    _MISSING_WEBHOOK_SECRET,
    TelegramChannel,
)
from pion_agent.channels.telegram.client import TelegramClient
from pion_agent.config import Config
from pion_agent.errors import UserFacingError
from pion_agent.i18n import resolve_language
from pion_agent.paths import Home


def factory(home: Home, config: Config, secrets: dict[str, str]) -> TelegramChannel | None:
    telegram = config.telegram
    if not telegram.enabled:
        return None
    token = secrets.get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        raise UserFacingError("Telegram 渠道缺少 TELEGRAM_BOT_TOKEN，请运行 pion-agent setup")
    webhook_secret = secrets.get("TELEGRAM_WEBHOOK_SECRET", "")
    if telegram.mode == "webhook" and not webhook_secret:
        raise UserFacingError(_MISSING_WEBHOOK_SECRET)
    client = TelegramClient(token, api_base=telegram.api_base)
    channel = TelegramChannel(home, telegram, client, webhook_secret=webhook_secret)
    channel.language = resolve_language(config.language)
    return channel


register_channel("telegram", factory)
