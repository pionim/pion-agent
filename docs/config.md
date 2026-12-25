# 配置参考

每个 profile 从主目录读取 UTF-8 的 `config.yaml` 和 `.env`。没有配置文件时使用下列默认值。表中「未设」表示省略该项，必填项只在其所属条目存在时要求提供。用 `<名字>` 表示自行命名的映射键；群键的格式为 `渠道:会话 ID`。时间单位为秒，除表中另有说明。用引号保护字符串 `"on"`、`"off"` 和数字形式的 ID，避免 YAML 转换类型。

`pion-agent setup` 确认语言后会立即写入 `language`。该字段仅供设置向导使用。省略时，预选项取有效的 `PION_AGENT_LANG`，否则依次查看 `LC_ALL`、`LC_MESSAGES` 和 `LANG` 的第一个非空值。locale 以 `zh` 开头时预选中文，其余情况预选英文。

未识别的配置键会被忽略，运行 `pion-agent doctor` 或用 `pion-agent run` 启动时会逐条提醒。MCP 服务器设置中已有严格校验的未知键仍会报错。

## 模型、会话与权限

`/model` 的可选列表包含当前对话模型、候补模型和各服务商已登记的模型，每个选项只显示一次。`model set`、`model fallback` 和 `model use` 会把所选模型登记到对应服务商的模型表，并保留已登记模型的属性。
| 键 | 类型 | 默认值 | 用途 |
| --- | --- | --- | --- |
| `providers.<名字>.base_url` | 字符串 | 必填 | 模型服务地址 |
| `providers.<名字>.api_key_env` | 字符串 | 必填 | 密钥变量名 |
| `providers.<名字>.read_timeout` | 正整数（秒） | 900 | 对话流等待下一批网络数据的最长时间。连接超时为 5 秒，请求总时长可以超过此值 |
| `providers.<名字>.models.<名字>.context_window` | 正整数 | 128000 | 模型上下文窗口 |
| `providers.<名字>.models.<名字>.vision` | 布尔 | false | 声明模型支持视觉 |
| `models.chat.provider` | 字符串 | 未设 | 主用对话服务商 |
| `models.chat.model` | 字符串 | 未设 | 主用对话模型 |
| `models.fallback.provider` | 字符串 | 未设 | 候补对话服务商 |
| `models.fallback.model` | 字符串 | 未设 | 候补对话模型 |
| `models.auxiliary.provider` | 字符串 | 未设 | 辅助服务商 |
| `models.auxiliary.model` | 字符串 | 未设 | 辅助模型，未配时压缩使用对话模型 |
| `models.image.provider` | 字符串 | 未设 | 生图服务商 |
| `models.image.model` | 字符串 | 未设 | 生图模型 |
| `models.transcription.provider` | 字符串 | 未设 | 语音转写服务商 |
| `models.transcription.model` | 字符串 | 未设 | 语音转写模型 |
| `models.speech.provider` | 字符串 | 未设 | 语音合成服务商 |
| `models.speech.model` | 字符串 | 未设 | 语音合成模型 |
| `agent.max_iterations` | 正整数 | 90 | 每轮模型迭代上限 |
| `agent.show_reasoning` | 布尔 | false | 展示推理文本 |
| `home_chat.channel` | 字符串 | 未设 | 主对话所在渠道 |
| `home_chat.chat_id` | 字符串 | 未设 | 主对话 ID |
| `tools.owner` | 字符串列表 | 全部已登记工具集 | 主人私聊的工具集 |
| `tools.restricted` | 字符串列表 | [web] | 受限私聊的工具集，也是群工具集的最后一级默认值 |
| `group_defaults.toolsets` | 字符串列表 | 同 `tools.restricted` | 已批准群的默认工具集 |
| `group_defaults.skills` | 字符串列表 | 未设 | 已批准群的默认技能清单 |
| `groups.<名字>.toolsets` | 字符串列表 | 同 `group_defaults.toolsets` | 指定群的工具集 |
| `groups.<名字>.skills` | 字符串列表 | 未设 | 指定群的技能清单 |
| `dms.<名字>.skills` | 字符串列表 | 未设 | 指定私聊的技能清单 |
| `approvals.mode` | on / off 或布尔 | on | 是否启用护栏 |
| `approvals.timeout_seconds` | 正整数 | 300 | 等待主人批准的时限 |
| `approvals.always_allow` | 字符串列表 | [] | 始终允许的风险键 |
| `memory.memory_char_limit` | 正整数 | 2200 | MEMORY.md 字符限额 |
| `memory.user_char_limit` | 正整数 | 1375 | USER.md 字符限额 |
| `compression.enabled` | 布尔或 on / off | true | 是否自动压缩 |
| `compression.threshold` | 数值 0.3–0.95 | 0.75 | 触发压缩的窗口占比 |
| `compression.tail_ratio` | 数值 0.05–0.5 | 0.2 | 压缩时保留尾部的窗口占比 |
| `compression.prepare` | 布尔 | false | 在成功回合结束后预备下次压缩的摘要 |
| `timezone` | IANA 时区名 | 系统时区 | 时间解释使用的时区 |
| `language` | `en` / `zh` | 未设 | setup 向导的语言偏好，分别表示英语和中文 |

启用 `compression.prepare: true` 后，交互聊天的成功回合结束时，若上下文估算达到压缩触发值的 90%，代理会尝试在后台预备一份摘要。只有预备摘要已完成，且实际切点、历史及压缩参数匹配时，才会在压缩时复用。每批模型配置最多同时运行一个预备请求，单次预备上限为 30 秒。缓存仅保存在内存中，重启或重载配置后失效，退出时会取消在途预备请求。只要同一检查点的成功摘要仍在缓存中，切点变化也不会触发重新预备。长追问或工具输出可能改变实际切点，此时使用同步压缩，先前的预备请求仍可能产生模型用量。预备失败后，后续符合条件的回合可以重试。

用 `python -m pytest -qs tests/benchmark_compaction.py` 可以在本地假模型上复现等待时间对比。基准为预备请求留出完成时间，测量命中时触发压缩的下一回合耗时。

## 渠道
| 键 | 类型 | 默认值 | 用途 |
| --- | --- | --- | --- |
| `channels.pion.enabled` | 布尔 | false | 启用Pion IM |
| `channels.pion.mode` | poll / webhook | poll | 收件方式 |
| `channels.pion.webhook.host` | 字符串 | 127.0.0.1 | 监听地址 |
| `channels.pion.webhook.port` | 正整数 | 8644 | 监听端口 |
| `channels.pion.webhook.path` | 字符串 | /pion/webhook | 接收路径 |
| `channels.pion.allow_users` | 字符串列表 | [] | 预批准的用户 |
| `channels.pion.allow_groups` | 字符串列表 | [] | 预批准的群 |
| `channels.telegram.enabled` | 布尔 | false | 启用 Telegram |
| `channels.telegram.mode` | poll / webhook | poll | 收件方式 |
| `channels.telegram.api_base` | 字符串 | Telegram 官方 Bot API | API 地址 |
| `channels.telegram.webhook.host` | 字符串 | 127.0.0.1 | 监听地址 |
| `channels.telegram.webhook.port` | 正整数 | 8645 | 监听端口 |
| `channels.telegram.webhook.path` | 字符串 | /telegram/webhook | 接收路径 |
| `channels.telegram.webhook.public_url` | 字符串 | 未设 | webhook 模式必填，供平台投递 |
| `channels.telegram.allow_users` | 字符串列表 | [] | 预批准的用户 |
| `channels.telegram.allow_groups` | 字符串列表 | [] | 预批准的群 |
| `channels.feishu.enabled` | 布尔 | false | 启用飞书或 Lark |
| `channels.feishu.domain` | feishu / lark | feishu | 决定默认 API 地址 |
| `channels.feishu.mode` | ws / webhook | ws | 收件方式 |
| `channels.feishu.api_base` | 字符串 | 所选域的官方 API | 覆盖 API 地址 |
| `channels.feishu.webhook.host` | 字符串 | 127.0.0.1 | 监听地址 |
| `channels.feishu.webhook.port` | 正整数 | 8646 | 监听端口 |
| `channels.feishu.webhook.path` | 字符串 | /feishu/webhook | 接收路径 |
| `channels.feishu.allow_users` | 字符串列表 | [] | 预批准的用户 |
| `channels.feishu.allow_groups` | 字符串列表 | [] | 预批准的群 |
| `channels.api.enabled` | 布尔 | false | 启用 OpenAI 兼容入口 |
| `channels.api.host` | 字符串 | 127.0.0.1 | 监听地址 |
| `channels.api.port` | 整数 0–65535 | 8642 | 监听端口，0 由系统分配 |
| `channels.api.model_name` | 字符串 | pion-agent | API 公布的模型名 |
| `channels.api.tool_progress` | 布尔 | true | 在流式响应中发送工具进度 |

`channels.api.host` 缺省只接受本机连接。改为非回环地址（如 `0.0.0.0`）并重启网关后其他主机才能访问，请求仍需访问密钥；HTTP 不加密，应限制网络访问或使用 TLS 代理。详见 README 的“OpenAI 兼容入口”。

非流式响应的 `usage` 累加本次请求中模型服务返回的对话用量（含工具循环和上下文压缩），流式请求设置 `stream_options.include_usage: true` 后会在 `[DONE]` 前收到一个 `choices` 为空的用量块。

## 工具与媒体
| 键 | 类型 | 默认值 | 用途 |
| --- | --- | --- | --- |
| `terminal.cwd` | 字符串 | 未设 | 终端、文件和代码执行工具的默认工作目录。省略时，本机 `chat` 使用启动目录，网关等入口使用系统用户主目录或由任务指定 |
| `terminal.timeout` | 正整数 | 180 | 终端命令默认时限 |
| `terminal.max_timeout` | 正整数 | 600 | 终端命令时限上限 |
| `web.search.provider` | searxng / brave | 未设 | 搜索服务，未配则隐藏搜索工具 |
| `web.search.base_url` | 字符串 | Brave 为 `https://api.search.brave.com`，SearXNG 未设 | 搜索服务地址，可为私有地址。须为带主机名的 HTTP 或 HTTPS 地址，不含认证信息、查询参数或片段。Brave 追加 `/res/v1/web/search`，SearXNG 追加 `/search` |
| `web.search.api_key_env` | 字符串 | 未设 | Brave 搜索密钥变量名；SearXNG 不使用，设了也不会发送 |
| `web.allow_private_hosts` | 布尔 | false | 允许网页抓取和浏览器访问私有地址 |
| `media.max_inbound_bytes` | 正整数 | 20971520 | 入站媒体大小上限（字节） |
| `image.size` | 字符串 | 1024x1024 | 默认生图尺寸 |
| `image.timeout` | 正整数 | 180 | 生图时限 |
| `voice.speech_voice` | 字符串 | alloy | 合成语音音色 |
| `voice.speech_format` | mp3 / opus / wav | mp3 | 合成语音格式 |
| `voice.auto_reply` | off / on / voice 或布尔 | off | 聊天私聊中关闭、自动语音、仅语音入站时自动语音 |
| `voice.max_speech_chars` | 正整数 | 4000 | 合成文本字符上限 |
| `voice.language` | 字符串 | 未设 | 转写语言提示 |
| `voice.timeout` | 正整数 | 120 | 音频模型请求时限 |
| `browser.headless` | 布尔 | true | 无界面运行 |
| `browser.idle_timeout` | 正整数 | 600 | 浏览器上下文闲置回收时限 |
| `browser.max_contexts` | 正整数 | 3 | 浏览器上下文数量上限 |
| `browser.persist_login` | 布尔 | false | 持久化浏览器登录状态 |
| `browser.navigation_timeout` | 正整数 | 30 | 浏览器导航时限 |
| `browser.executable_path` | 字符串 | 未设 | 指定 Chromium 可执行文件 |
## 后台运行与扩展
| 键 | 类型 | 默认值 | 用途 |
| --- | --- | --- | --- |
| `cron.enabled` | 布尔 | true | 网关启动时启用调度器 |
| `cron.tick_seconds` | 正整数 | 30 | 定时任务扫描间隔 |
| `cron.stagger_seconds` | 非负整数 | 0 | 重复任务的最大错峰秒数，设为 0 关闭 |
| `cron.max_parallel` | 正整数 | 3 | 定时任务并行上限 |
| `cron.max_jobs` | 正整数 | 200 | 定时任务数上限 |
| `delegation.max_concurrent` | 正整数 | 3 | 每批子代理并行上限 |
| `delegation.max_iterations` | 正整数 | 50 | 子代理的迭代上限 |
| `delegation.timeout` | 正整数 | 900 | 委派时限 |
| `code_execution.timeout` | 正整数 | 300 | 代码执行时限 |
| `code_execution.max_tool_calls` | 正整数 | 50 | 每次代码执行的工具调用上限 |
| `code_execution.max_output_chars` | 正整数 | 50000 | 代码执行捕获输出的字符上限 |
| `hooks.timeout` | 有限正数 | 5.0 | 单个插件钩子的等待时限 |
| `plugins.enabled` | 字符串列表 | [] | 启用的插件名 |
| `plugins.config.<名字>.<名字>` | 由插件决定 | 未设 | 插件自定义设置，示例使用 room 的 enabled 与 port |
| `skills.sources.name` | 字符串 | 映射条目必填 | 技能源的唯一名称 |
| `skills.sources.repo` | 字符串 | 映射条目必填 | 技能源仓库 |
| `skills.sources.path` | 字符串 | 仓库根目录 | 仓库内子目录 |
| `skills.sources.ref` | 字符串 | 未设 | 指定 Git 引用 |
| `skills.allow` | 字符串列表 | 未设 | 群和受限私聊的全局技能清单 |
| `skills.subagent` | 字符串列表 | 未设 | 子 agent 的额外技能限制 |
| `mcp_servers.<名字>.transport` | stdio / http / sse | 随 command / url 推断 | 传输类型 |
| `mcp_servers.<名字>.command` | 字符串 | 未设 | stdio 命令，与 url 二选一 |
| `mcp_servers.<名字>.args` | 字符串列表 | [] | stdio 命令参数 |
| `mcp_servers.<名字>.env.<名字>` | 字符串 | 未设 | stdio 环境变量，可引用 .env |
| `mcp_servers.<名字>.url` | HTTP(S) 地址 | 未设 | 远程 MCP 地址，与 command 二选一 |
| `mcp_servers.<名字>.headers.<名字>` | 字符串 | 未设 | 请求头，可引用 .env |
| `mcp_servers.<名字>.timeout` | 有限正数 | 120 | 调用时限 |
| `mcp_servers.<名字>.connect_timeout` | 有限正数 | 60 | 连接时限 |
| `mcp_servers.<名字>.enabled` | 布尔 | true | 是否连接该服务 |
| `mcp_servers.<名字>.tools.include` | 字符串列表 | 全部 | 保留的工具名 |
| `mcp_servers.<名字>.tools.exclude` | 字符串列表 | [] | 排除的工具名 |
| `kanban.dispatch_in_gateway` | 布尔 | 仅 default 为 true | 网关启动看板调度 |
| `kanban.dispatch_interval` | 正整数 | 30 | 看板派工轮询间隔 |
| `kanban.max_workers` | 正整数 | 3 | 看板并行进程上限 |
| `kanban.failure_limit` | 正整数 | 3 | 连续失败后暂停任务的阈值 |
| `kanban.heartbeat_timeout` | 正整数 | 300 | 心跳过期阈值 |
| `kanban.max_runtime` | 正整数 | 3600 | 工作进程运行上限 |
| `kanban.auto_review` | 布尔 | false | 自动发起评审 |
| `kanban.reviewer` | profile 名 | 未设 | 自动评审的 profile |
| `kanban.subscribe_mode` | notify / wake / both | notify | 默认订阅方式 |
| `kanban.notify_interval` | 正整数 | 10 | 通知轮询间隔 |

省略 `skills.sources` 使用内置来源列表，空列表清除来源。条目也可写成仓库目标字符串。MCP 的环境变量和请求头用 `${变量名}` 从密钥映射取值。插件可以自行定义多层配置。
## 完整示例

用于展示键和类型。地址和变量名均为占位，渠道与 MCP 连接关闭。示例为展示非默认值而关闭一般护栏并允许网页访问私有地址，实际配置应保留这两项的默认值。渠道和模型服务未在真实环境验证。

```yaml
# 完整示例
providers: {sample: {base_url: 'https://example.com/v1', api_key_env: SAMPLE_API_KEY, read_timeout: 900, models: {sample-chat: {context_window: 64000, vision: true}}}}
models:
  chat: {provider: sample, model: sample-chat}
  fallback: {provider: sample, model: sample-fallback}
  auxiliary: {provider: sample, model: sample-small}
  image: {provider: sample, model: sample-image}
  transcription: {provider: sample, model: sample-transcription}
  speech: {provider: sample, model: sample-speech}
agent: {max_iterations: 60, show_reasoning: true}
home_chat: {channel: pion, chat_id: 'example-dm'}
tools: {owner: [file, web], restricted: []}
group_defaults: {toolsets: [web, skills], skills: []}
groups: {'pion:example-group': {toolsets: [web, skills], skills: [sample-skill]}}
dms: {'pion:example-dm': {skills: ['*']}}
approvals: {mode: 'off', timeout_seconds: 120, always_allow: [example-rule]}
memory: {memory_char_limit: 3000, user_char_limit: 1600}
compression: {enabled: false, threshold: 0.8, tail_ratio: 0.25, prepare: true}
timezone: Asia/Shanghai
language: zh
channels:
  pion: {enabled: false, mode: webhook, webhook: {host: 127.0.0.1, port: 9644, path: /hooks/pion}, allow_users: [sample-user], allow_groups: [sample-group]}
  telegram: {enabled: false, mode: webhook, api_base: 'https://example.com', webhook: {host: 127.0.0.1, port: 9645, path: /hooks/telegram, public_url: 'https://example.com/hooks/telegram'}, allow_users: [sample-user], allow_groups: [sample-group]}
  feishu: {enabled: false, domain: lark, mode: webhook, api_base: 'https://example.com', webhook: {host: 127.0.0.1, port: 9646, path: /hooks/feishu}, allow_users: [sample-user], allow_groups: [sample-group]}
  api: {enabled: false, host: 127.0.0.1, port: 9642, model_name: sample-agent, tool_progress: false}
terminal: {cwd: '.', timeout: 90, max_timeout: 300}
web: {allow_private_hosts: true, search: {provider: brave, base_url: 'https://example.com/brave-proxy', api_key_env: SAMPLE_SEARCH_KEY}}
media: {max_inbound_bytes: 1048576}
image: {size: 512x512, timeout: 60}
voice: {speech_voice: nova, speech_format: wav, auto_reply: voice, max_speech_chars: 1000, language: zh, timeout: 60}
browser: {headless: false, idle_timeout: 120, max_contexts: 1, persist_login: true, navigation_timeout: 15, executable_path: './chromium'}
cron: {enabled: false, tick_seconds: 60, stagger_seconds: 45, max_parallel: 1, max_jobs: 20}
delegation: {max_concurrent: 2, max_iterations: 20, timeout: 120}
code_execution: {timeout: 60, max_tool_calls: 10, max_output_chars: 10000}
hooks: {timeout: 2.0}
plugins: {enabled: [room], config: {room: {enabled: false, port: 9876}}}
skills:
  sources: [{name: sample, repo: 'https://example.com/sample/skills.git', path: skills, ref: main}]
  allow: [sample-skill]
  subagent: []
mcp_servers:
  local: {enabled: false, transport: stdio, command: python, args: [notes_server.py], env: {NOTES_KEY: '${SAMPLE_NOTES_KEY}'}, timeout: 20, connect_timeout: 10, tools: {include: [list_notes], exclude: [delete_note]}}
  remote: {enabled: false, transport: http, url: 'https://example.com/mcp', headers: {Authorization: 'Bearer ${SAMPLE_MCP_KEY}'}}
kanban: {dispatch_in_gateway: false, dispatch_interval: 60, max_workers: 2, failure_limit: 2, heartbeat_timeout: 180, max_runtime: 1800, auto_review: true, reviewer: review, subscribe_mode: both, notify_interval: 20}
```
## 密钥

在主目录 `.env` 按 `变量名=值` 每行填写一项。进程环境中的同名变量优先。模型服务商、Brave、MCP 和插件的变量名由配置或清单指定，示例中的 SAMPLE 系列仅为占位。兼容 API 的客户端令牌通过 `api-keys` CLI 管理，保存在 `api_keys.json`。

审批提示、运行日志和工具报错等会遮蔽主目录 `.env` 中的值，以及模型、网页搜索、渠道、MCP 和已启用插件声明的密钥环境变量值。按值匹配的最小长度为 6 个字符，普通进程环境变量如 `PATH`、`HOME` 和 `SHLVL` 不参与。审批、工具报错和 `cron show` 还会遮蔽 `bak_` 访问密钥和 HTTPS URL 中的凭据。

`model add-provider` 检查 `--api-key-env` 指定的变量。进程环境或主目录 `.env` 中有非空值时，命令提示已找到密钥。两处都没有非空值时，命令提示将密钥写入 `.env`。提示只显示变量名和必要的文件路径。

| 固定变量名 | 用途 |
| --- | --- |
| `PION_API_ROOT` | Pion IM API 地址 |
| `PION_BOT_TOKEN` | Pion IM机器人令牌 |
| `PION_WEBHOOK_SECRET` | Pion IM webhook 密钥 |
| `TELEGRAM_BOT_TOKEN` | Telegram 机器人令牌 |
| `TELEGRAM_WEBHOOK_SECRET` | Telegram webhook 密钥 |
| `FEISHU_APP_ID` | 飞书应用 ID |
| `FEISHU_APP_SECRET` | 飞书应用密钥 |
| `FEISHU_VERIFICATION_TOKEN` | 飞书 webhook 校验令牌 |
| `FEISHU_ENCRYPT_KEY` | 飞书 webhook 可选加密密钥 |
## 生效时机
手动编辑后重启网关可应用整份配置。渠道启停、监听、凭据与允许名单、插件启停和配置、定时任务数量上限，以及在未创建调度器时启动定时任务或看板调度，需要重建运行实例。运行中的主人私聊 `/model` 切换会触发重载，重建模型客户端，并更新 Agent、网关和批准管理器的配置及 MCP 连接。

`skills grant` 写操作和 `toolsets enable|disable --group-default` 会通知对应 profile 的网关热加载。会话原有系统提示保留到重置。技能授权另有自动更新规则，生效清单变化后下一轮会创建新会话并重新生成索引。原先不限且仍不限的会话继续沿用已有上下文。

群的工具集依次继承 `groups.<渠道:chat_id>.toolsets`、`group_defaults.toolsets` 和 `tools.restricted`。私聊工具集仍由主人或受限角色设置决定。技能清单用 `[]` 表示空，`["*"]` 表示全部。省略清单时按会话类型查找下一层，空的 `group_defaults: {}` 或 YAML null 仍算存在。[技能授权优先级和命令](skills.md#会话技能授权)
