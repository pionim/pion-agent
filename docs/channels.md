# 渠道参考

渠道把外部平台的事件转成 `InboundMessage` 或 `Interaction`，把网关的输出转换成平台操作。
基类、数据类和协议位于 `pion_agent.channels.base`。登记插件工厂的入口见 [插件参考](plugins.md)。

## 生命周期与发送方法

渠道的 `name` 须与工厂登记名一致，`local` 留给本地终端。
`supports_buttons` 默认 `False`，`can_prompt` 默认 `True`。只提供单向转发或无法接收交互回答时，应关闭 `can_prompt`。

| 方法 | 调用时机与默认行为 |
| --- | --- |
| `set_commands(commands)` | 网关在启动渠道前设置命令菜单。默认空操作。完整菜单失败且含插件命令时，网关会用内置菜单再试一次。 |
| `start(handler)` | 必须实现。保留 handler 并准备收件，轮询任务应在后台运行，启动准备完成后返回。 |
| `stop()` | 必须实现。停止收件，关闭监听器、任务和客户端。插件启动失败后也可能收到清理调用。 |
| `check()` | 必须实现。诊断命令调用，返回诊断文本；平台连接或配置失败可抛用户可读异常。 |
| `health()` | 控制台查询状态时同步读取运行健康状态。默认返回 `None`，有故障时返回一条说明。 |
| `role_of(user_id)` | 同步查询适配器已经验证的角色。默认 `None`，让网关查配对身份。 |
| `send_text(chat_id, text)` | 必须实现。用于提示、命令结果、配对和非流式消息。 |
| `start_stream(chat_id)` | 必须实现。打开一条回复的输出句柄。 |
| `send_typing(chat_id)` | 工具开始等时机提示进度。默认空操作，工具进度通知失败不会中断工具。 |
| `send_buttons(chat_id, text, rows)` | 发送若干行按钮并返回消息 ID。默认经 `send_text` 发送编号选项，返回空字符串。 |
| `answer_interaction(interaction_id, text=None)` | 确认按钮交互。默认空操作。 |
| `close_buttons(chat_id, message_id, text)` | 提示结束时更新消息或关掉按钮。默认空操作。 |
| `download(attachment, dest, *, max_bytes)` | 下载入站附件到网关指定文件。默认抛 `UserFacingError`。 |
| `send_image(chat_id, path, caption=None)` | 发送本地图片。默认发带路径和说明的文本。 |
| `send_file(chat_id, path, caption=None)` | 发送本地文件。默认发带路径和说明的文本。 |
| `send_voice(chat_id, path, caption=None)` | 发送本地语音。默认调用 `send_file`，继承该渠道的文件发送实现。 |

网络、启动和媒体操作可以传播异常。内置渠道启动异常会上报给启动方，插件渠道启动异常由网关隔离并尝试清理。停机时网关尝试停止所有渠道，再传播停机异常。网关会隔离对话工作循环中的单条消息故障。建议适配器对网络操作设置时限，取消时清理资源并继续传播取消。

## 入站消息

将已验证来源的消息交给 `await handler.on_message(message)`。渠道负责验证传输来源和构造规范化字段。

| 字段 | 填写方式 |
| --- | --- |
| `channel` | 渠道登记名。 |
| `event_id` | 平台事件的稳定标识，平台重投要沿用。网关按 `(channel, event_id)` 在 SQLite 中去重。 |
| `chat_id` | 发回复时可用的对话 ID。 |
| `chat_kind` | `dm` 是私聊，`group` 是群聊。 |
| `sender` | `Sender(user_id, display_name)`，配对基于稳定用户 ID。 |
| `text` | 清理后的用户文本或附件说明；可为空。 |
| `kind` | `text`、`image`、`file`、`voice` 或 `other`，默认 `text`。 |
| `attachments` | `Attachment` 元组，默认空。 |
| `addressed` | 默认 `True`。适配群消息时按平台的提及、回复等信号填写，网关忽略未指向机器人的群消息。 |
| `chat_title` | 群标题，供配对提示和记录使用。默认空字符串。 |
| `local_cwd` | 本机 `chat` 的启动目录，默认 `None`。仅本机消息可用，提供当轮工具的备用工作目录。 |

网关在入队前做去重、身份检查、配对处理和群批准。未知私聊用户只会进入配对流程。群要先获批准，获批准的群按群权限运行。受限会话可发送文字，配置了可用转写模型时也可发送语音。网关使用的身份来源和顺序见 [架构](architecture.md)。

## 流式回复

一次正常回复由 `start_stream` 创建句柄，网关依次调用零次或多次 `append(delta)`，最后调用 `finish(note=...)`。
`delta` 是新追加的文本片段，`note` 是可选的结束说明。渠道可把增量累积到同一条平台消息，也可在结束时一次性发送。
登记了 `pre_send` 钩子时，网关缓冲正文到本轮结束。过滤后有正文则追加一次，正文被丢弃时直接结束句柄。
`StreamHandle` 只要求这两个方法，一些渠道还实现可选的 `on_tool_start`、`on_tool_result` 和 `on_tool_end`。

## 按钮与交互

原生按钮通过按行组织的 `Button(label, data)` 值发送。保持 `data` 原样，网关用它关联在途请求及选项。
点击后把 `Interaction(channel, interaction_id, chat_id, message_id, sender, data)` 交给 `await handler.on_interaction(interaction)`。
网关校验请求状态、目标对话、消息 ID、选项、受邀用户及主人权限，再让渠道确认交互。
使用编号回退时，用户的数字回复按普通 `InboundMessage` 传入。等待和关闭提示由网关的提示服务处理。

## 附件与文件

`Attachment(kind, file_id, name, mime=None, size=None)` 的 `kind` 取 `image`、`file` 或 `voice`，`file_id` 供渠道查询实际文件，`size` 用字节表示。
网关检查声明大小、准备随机命名的目标文件，并把 `media.max_inbound_bytes` 作为 `max_bytes` 传给下载方法。
下载过程中也要累计字节，越界立即结束并抛出可识别的过大错误。网关下载后再次查文件大小，附件准备失败时会清理已保存的文件。
出站方法接收已有本地文件路径和可选说明。可通过平台上传替换默认的文本回退。

## 从 room 示例读调用链

从 [room 示例](../examples/plugins/room/README.md) 的插件工厂看起。下面的顺序也适用于接入其他 HTTP 渠道。

1. 在工厂中读取插件配置，创建命名一致的渠道。启动时绑定数字回环地址 `127.0.0.1`，停机时释放监听器。
2. 请求通过令牌认证后，再提取发送者、对话 ID、事件 ID 和文本交给网关。令牌验证用于保护入口，用户的配对与授权仍由网关负责。
3. 先发送一条新用户消息观察配对提示，再从主机批准并发送新事件。room 给每次收到的 POST 生成入站 ID。测试网关去重时，用同一个 `event_id` 重投渠道事件。
4. 对照回复的文本和流式句柄结果检查平台呈现。需要按钮或媒体时，再实现相应的可选方法。

Pion IM、Telegram、飞书接入使用离线假服务验证，未在真实环境验证。
