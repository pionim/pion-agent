import re
from collections.abc import Mapping
from typing import Literal

Lang = Literal["en", "zh"]

MESSAGES: dict[str, dict[Lang, str]] = {
    "welcome": {"en": "Welcome, {name}!", "zh": "欢迎，{name}！"},
    "setup.language_invalid": {"en": "Choose English or Chinese", "zh": "请选择英语或中文"},
    "setup.language": {"en": 'Select language', "zh": '选择语言'},
    "setup.finished": {"en": 'Setup finished', "zh": '设置已结束'},
    "setup.help": {"en": 'Configure a model and choose a channel', "zh": '配置模型并选择渠道'},
    "setup.secret_default": {"en": ' [set, press Enter to keep it]', "zh": ' [已设置，回车保留]'},
    "setup.required": {"en": '{prompt} is required', "zh": '{prompt}不能为空'},
    "setup.provider_name": {"en": 'Provider name', "zh": '服务商名字'},
    "setup.provider_select": {"en": "Select a model provider", "zh": "选择服务商"},
    "setup.model_select": {"en": "Select a model", "zh": "选择模型"},
    "setup.model_manual": {"en": "Enter a model name manually", "zh": "手动输入模型名"},
    "setup.model_list_fetching": {"en": "Fetching model list…", "zh": "正在获取模型列表……"},
    "setup.model_list_unavailable": {
        "en": "No model list is available. Enter the model name manually.",
        "zh": "未能取得模型列表，请手动输入模型名。",
    },
    "setup.window_source_api": {"en": "model API", "zh": "模型 API"},
    "setup.window_source_table": {"en": "built-in table", "zh": "内置表"},
    "setup.window_source_saved": {"en": "saved configuration", "zh": "已有配置"},
    "setup.window_source_default": {"en": "default", "zh": "默认值"},
    "setup.window_resolved": {
        "en": "Context window: {value} tokens (source: {source})",
        "zh": "已自动取得上下文窗口：{value} tokens（来源：{source}）",
    },
    "setup.window_confirm": {
        "en": "Context window: {value} tokens (source: {source}). Keep this value or enter a new size {choice}",
        "zh": "上下文窗口：{value} tokens（来源：{source}）。保留此值或输入新的数值 {choice}",
    },
    "setup.window_fallback": {
        "en": "Invalid input. Keeping the context window at {value} tokens.",
        "zh": "输入无效，保留上下文窗口 {value} tokens。",
    },
    "setup.base_url": {"en": 'Model API URL (base_url)', "zh": '模型 API 地址（base_url）'},
    "setup.model_key": {"en": 'Model API key', "zh": '模型密钥'},
    "setup.model_name": {"en": 'Model name', "zh": '模型名'},
    "setup.context_window": {"en": 'Context window', "zh": '上下文窗口'},
    "setup.invalid_window": {"en": 'The context window must be a positive integer', "zh": '上下文窗口必须是正整数'},
    "setup.probe_message": {"en": 'Hello', "zh": '你好'},
    "setup.save_anyway": {"en": 'Save anyway?', "zh": '仍然保存？'},
    "setup.pion_url": {"en": 'Pion IM API URL', "zh": 'Pion IM API 地址'},
    "setup.pion_confirm_url": {"en": 'Confirmation link: {url}', "zh": '确认链接：{url}'},
    "setup.pion_pair_code": {"en": 'Pairing code: {code}', "zh": '配对码：{code}'},
    "setup.pion_pair_failed": {"en": 'Pion IM rejected pairing or pairing did not finish', "zh": 'Pion IM拒绝或未完成配对'},
    "setup.pion_skipped": {"en": 'Skipped connecting to Pion IM: {reason}', "zh": '已跳过Pion IM连接：{reason}'},
    "setup.pion_clear_failed": {
        "en": 'Could not clear the old Pion IM inbox state. Check your home directory permissions.',
        "zh": '无法清除Pion IM旧收件进度，请检查主目录权限',
    },
    "setup.owner_hint": {
        "en": 'No owner is configured. Send the bot a message in {channel} to get a pairing code, then run pion-agent pairing approve {channel_id} <pairing-code> --owner',
        "zh": '还没有指定主人：在 {channel} 里给机器人发一条消息取得配对码，然后运行 pion-agent pairing approve {channel_id} <配对码> --owner',
    },
    "setup.telegram_token": {"en": 'Telegram bot token', "zh": 'Telegram 机器人 Token'},
    "setup.telegram_invalid_name": {
        "en": 'Telegram did not return a valid bot username',
        "zh": 'Telegram 未返回有效的机器人用户名',
    },
    "setup.telegram_failed": {"en": 'Telegram verification failed: {reason}', "zh": 'Telegram 验证失败：{reason}'},
    "setup.telegram_pair": {
        "en": 'Send @{name} a message in Telegram to get a pairing code, then run pion-agent pairing approve telegram <pairing-code> --owner',
        "zh": '在 Telegram 里给 @{name} 发一条消息取得配对码，然后执行 pion-agent pairing approve telegram <配对码> --owner',
    },
    "setup.telegram_group": {
        "en": 'Send /help@{name} in the group to get a pairing code. After approval, reply to the bot or use /command@{name}.',
        "zh": '在群里发 /help@{name} 取得群配对码；获批后回复机器人的消息或使用 /命令@{name} 与它对话。',
    },
    "setup.telegram_privacy": {
        "en": 'Privacy mode is enabled. The bot does not receive ordinary @mentions in groups. Use /help@{name} or reply to the bot. To use @mentions, disable privacy mode with /setprivacy in BotFather, then remove and re-add the bot.',
        "zh": '隐私模式已开启，群里普通的 @ 消息收不到，请用 /help@{name} 或回复机器人的消息。要直接 @ 提问，在 BotFather 用 /setprivacy 关闭隐私模式，再把机器人移出群后重新拉进来。',
    },
    "setup.telegram_username": {"en": 'bot username', "zh": '机器人用户名'},
    "setup.install_no_checkout": {
        "en": 'This installation is not a Git checkout. Automatic component installation is unavailable.',
        "zh": '当前不是从 Git 检出安装，无法自动安装组件。',
    },
    "setup.install_timeout": {"en": 'operation timed out', "zh": '操作超时'},
    "setup.install_spawn_failed": {
        "en": 'Installation failed because the Python subprocess could not start',
        "zh": '安装失败，无法启动 Python 子进程',
    },
    "setup.install_exit_code": {"en": 'exit code {code}', "zh": '退出码 {code}'},
    "setup.install_failed": {"en": 'Installation failed ({reason})', "zh": '安装失败（{reason}）'},
    "setup.feishu_install_confirm": {
        "en": 'Feishu WebSocket mode requires an extra component. Install it now?',
        "zh": '飞书长连接需要额外组件，现在安装吗？',
    },
    "setup.feishu_installing": {
        "en": 'Installing the Feishu WebSocket component. This may take a few minutes…',
        "zh": '正在安装飞书长连接组件，可能需要几分钟……',
    },
    "setup.feishu_installed": {"en": 'The Feishu WebSocket component is installed.', "zh": '飞书长连接组件已安装。'},
    "setup.feishu_install_hint": {
        "en": "Feishu WebSocket mode needs an extra dependency. Run: pip install 'pion-agent[feishu]'",
        "zh": "飞书长连接需要额外的依赖，请执行：pip install 'pion-agent[feishu]'",
    },
    "setup.feishu_domain": {"en": 'Domain? 1. Feishu 2. Lark', "zh": '域名？1. 飞书 2. Lark'},
    "setup.feishu_invalid_domain": {"en": 'Choose Feishu (1) or Lark (2)', "zh": '域名请选择飞书（1）或 Lark（2）'},
    "setup.app_id": {"en": 'App ID', "zh": 'App ID'},
    "setup.app_secret": {"en": 'App Secret', "zh": 'App Secret'},
    "setup.feishu_failed": {"en": 'Feishu/Lark verification failed: {reason}', "zh": '飞书/Lark 验证失败：{reason}'},
    "setup.feishu_events": {
        "en": 'Enable the bot in the developer console, subscribe to im.message.receive_v1, add the card.action.trigger callback, and publish the app. Events and callbacks use a WebSocket connection by default.',
        "zh": '在开放平台开启机器人，订阅接收消息事件 im.message.receive_v1，添加卡片回调 card.action.trigger，并发布应用。默认通过长连接接收事件和回调。',
    },
    "setup.feishu_scopes": {
        "en": 'Enable im:message.p2p_msg:readonly, im:message.group_at_msg:readonly, and im:message:send_as_bot. Images and files also require im:resource.',
        "zh": '开通 im:message.p2p_msg:readonly、im:message.group_at_msg:readonly、im:message:send_as_bot；收发图片或文件还需 im:resource。',
    },
    "setup.feishu_pair": {
        "en": 'Send the bot a message in Feishu/Lark to get a pairing code, then run pion-agent pairing approve feishu <pairing-code> --owner',
        "zh": '在飞书/Lark 里给机器人发一条消息取得配对码，然后执行 pion-agent pairing approve feishu <配对码> --owner',
    },
    "setup.transcribe_confirm": {
        "en": 'Enable local transcription (faster-whisper small, about 500 MB on first use)?',
        "zh": '启用本地语音转写（faster-whisper small，首次约下载 500 MB）？',
    },
    "setup.transcribe_downloading": {
        "en": 'Downloading and loading the local transcription model…',
        "zh": '正在下载并加载本地转写模型……',
    },
    "setup.transcribe_failed": {"en": 'Local transcription was not enabled: {reason}', "zh": '本地转写没有启用：{reason}'},
    "setup.transcribe_enabled": {"en": 'Local transcription is enabled.', "zh": '已启用本地语音转写。'},
    "setup.api_confirm": {"en": 'Enable the OpenAI-compatible endpoint?', "zh": '是否启用 OpenAI 兼容入口'},
    "setup.api_port": {"en": 'OpenAI-compatible endpoint port', "zh": 'OpenAI 兼容入口端口'},
    "setup.api_invalid_port": {
        "en": 'The OpenAI-compatible endpoint port must be an integer from 0 to 65535',
        "zh": 'OpenAI 兼容入口端口必须是 0 至 65535 之间的整数',
    },
    "setup.api_key_hint": {
        "en": 'Run pion-agent api-keys create <name> to create an access key.',
        "zh": '请运行 pion-agent api-keys create <名字> 创建访问密钥。',
    },
    "setup.service_confirm": {
        "en": 'Install as a background service that starts automatically?',
        "zh": '要安装为后台服务、开机自动运行吗？',
    },
    "setup.service_failed": {"en": 'The background service was not installed: {reason}', "zh": '后台服务没有安装：{reason}'},
    "setup.service_started": {
        "en": 'The background service is running. You can now message the bot in Pion IM or a connected channel.',
        "zh": '后台服务已启动，现在可以去Pion IM或已连接的渠道里给机器人发消息。',
    },
    "setup.service_log": {"en": 'Logs: {target}', "zh": '日志：{target}'},
    "setup.service_linger": {
        "en": 'To run while logged out, run loginctl enable-linger {user}',
        "zh": '如需在未登录时运行，请自行执行 loginctl enable-linger {user}',
    },
    "setup.service_status": {"en": 'To check status, run {command}', "zh": '查看状态请运行 {command}'},
    "setup.channel": {
        "en": 'Which channel would you like to connect? 1. Pion IM (default) 2. Telegram 3. Feishu/Lark 4. Skip for now',
        "zh": '要连接哪个渠道？1. Pion IM（缺省） 2. Telegram 3. 飞书/Lark 4. 先不连接',
    },
    "setup.channel_invalid": {"en": 'Choose 1, 2, 3, or 4', "zh": '请选择 1、2、3 或 4'},
    "setup.next_run": {"en": 'Next, run pion-agent run.', "zh": '下一步运行 pion-agent run。'},
    "setup.next_chat": {
        "en": 'Next, run pion-agent chat to chat locally. Run pion-agent setup again whenever you want to connect a channel.',
        "zh": '下一步运行 pion-agent chat 在本机对话。以后可再次运行 pion-agent setup 连接渠道。',
    },
    "setup.media_hint": {
        "en": 'Use pion-agent model use to configure image and audio models. For local transcription, see docs/media.md.',
        "zh": '配置图像与语音模型可用 pion-agent model use，没有转写服务时可用本地转写，参见 docs/media.md。',
    },
    "prompts.invalid_yes_no": {"en": 'Please enter Y or N.', "zh": '请输入 Y 或 N。'},
    "prompts.confirm_default": {"en": 'Invalid input. Using the default.', "zh": '输入无效，使用默认选项。'},
    "prompts.narrow": {"en": 'Type to filter the options.', "zh": '输入关键字缩小范围。'},
    "prompts.option_default": {"en": ' (default)', "zh": '（默认）'},
    "prompts.choose": {"en": 'Choose: ', "zh": '请选择：'},
    "prompts.invalid_number": {"en": 'Enter a valid number.', "zh": '请输入有效编号。'},
    "prompts.no_match": {"en": 'No matching options.', "zh": '没有匹配项。'},
    "prompts.filter": {"en": 'Filter: ', "zh": '过滤：'},
    "prompts.controls": {
        "en": '↑/↓ Move · Type to filter · Enter Select · Ctrl+C Cancel',
        "zh": '↑/↓ 移动 · 输入过滤 · Enter 确认 · Ctrl+C 取消',
    },
    "prompts.hidden": {"en": '{count} more · {help}', "zh": '另有 {count} 项，可输入关键字过滤 · {help}'},
    "prompts.fallback": {
        "en": 'Interactive selection is unavailable. Using the numbered menu.',
        "zh": '交互选择不可用，改用编号菜单。',
    },
}


def detect_language(env: Mapping[str, str]) -> Lang:
    locale = env.get("LC_ALL") or env.get("LC_MESSAGES") or env.get("LANG") or ""
    return "zh" if locale.lower().startswith("zh") else "en"


def t(lang: Lang, key: str, **fmt: object) -> str:
    return MESSAGES[key][lang].format(**fmt)


_ERROR_MESSAGES = {
    "模型服务地址无效，请检查 base_url": "The model URL is invalid. Check base_url.",
    "模型请求超时": "The model request timed out.",
    "模型服务返回了无效的回复": "The model service returned an invalid reply.",
    "Pion IM返回了无效的配对信息": "Pion IM returned invalid pairing information.",
    "Pion IM返回了无效的 Bot Key": "Pion IM returned an invalid Bot Key.",
    "配对被拒绝": "Pairing was denied.",
    "配对超时，请重新运行 pion-agent setup": "Pairing timed out. Run pion-agent setup again.",
    "Telegram 的机器人 Token 无效，请重新运行 pion-agent setup":
        "The Telegram bot token is invalid. Run pion-agent setup again.",
    "另一个程序正在用同一个 Token 收消息，或这个机器人设置了 Webhook":
        "Another program is receiving messages with this token, or the bot has a webhook configured.",
    "无法连接 Telegram，请检查网络与 Bot API 地址": "Could not reach Telegram. Check the network and Bot API URL.",
    "飞书返回了无效的响应": "Feishu returned an invalid response.",
    "飞书返回了无效的访问令牌": "Feishu returned an invalid access token.",
    "飞书应用的 App ID 或 App Secret 无效，请重新运行 pion-agent setup":
        "The Feishu app ID or secret is invalid. Run pion-agent setup again.",
    "飞书网络请求失败": "The Feishu network request failed.",
    "这个系统不支持安装后台服务": "Background service installation is unavailable on this system.",
    "无法检查网关进程锁，请检查主目录权限": "Could not check the gateway lock. Check home directory permissions.",
    "请先停止前台运行的网关，再安装后台服务":
        "Stop the foreground gateway before installing the background service.",
    "无法写入或删除后台服务单元文件，请检查文件权限":
        "Could not write or remove the service unit. Check file permissions.",
}

_ERROR_PATTERNS = (
    (r"模型回复超时（(.+)）", r"The model reply timed out (\1)."),
    (r"模型回复中途中断：对端断开（(.+)）", r"The model server disconnected during the reply (\1)."),
    (r"模型回复中途中断（(.+)）", r"The model reply was interrupted (\1)."),
    (r"模型服务拒绝了密钥（(.+)）", r"The model service rejected the API key (\1)."),
    (r"模型不存在：(.+)（(.+)）", r"Model not found: \1 (\2)."),
    (r"模型服务限流（(.+)）", r"The model service rate-limited the request (\1)."),
    (r"模型服务出错（(.+)，HTTP (\d+)）", r"The model service returned an error (\1, HTTP \2)."),
    (r"模型请求失败（(.+)，HTTP (\d+)）", r"The model request failed (\1, HTTP \2)."),
    (r"连不上模型服务（(.+)）", r"Could not reach the model service (\1)."),
    (r"模型服务返回了无效的回复（(.+)）", r"The model service returned an invalid reply (\1)."),
    (r"Pion IM请求失败（(.+)）", r"The Pion IM request failed (\1)."),
    (r"Telegram 请求失败（错误码 (\d+)）", r"The Telegram request failed (error code \1)."),
    (r"飞书访问令牌无效（错误码 (-?\d+)）", r"The Feishu access token is invalid (error code \1)."),
    (r"飞书接口请求过于频繁（错误码 (-?\d+)）", r"Feishu rate-limited the request (error code \1)."),
    (r"飞书接口请求失败（错误码 (-?\d+)）", r"The Feishu API request failed (error code \1)."),
    (r"本地转写模型 (.+) 加载失败，请检查模型名和网络",
     r"Could not load the local transcription model \1. Check its name and your connection."),
    (r"无法写入 (.+)，请检查目录权限、磁盘空间和编码",
     r"Could not write \1. Check directory permissions, disk space, and encoding."),
)


def localize_error(lang: Lang, error: BaseException | str) -> str:
    message = str(error)
    if lang == "zh":
        return message
    if translated := _ERROR_MESSAGES.get(message):
        return translated
    for pattern, template in _ERROR_PATTERNS:
        if match := re.fullmatch(pattern, message):
            return match.expand(template)
    return message
