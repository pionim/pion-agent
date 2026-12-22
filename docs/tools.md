# 工具参考

内置工具、插件工具和 MCP 工具共用 `ToolRegistry`。内置工具从 `pion_agent.tools.build_registry` 登记。扩展工具的登记方式见 [插件参考](plugins.md) 和 [MCP 参考](mcp.md)。

## Tool 和 ToolContext

`Tool` 定义在 `pion_agent.tools.registry`。工具的说明与参数描述用英文，方便模型选择工具和构造参数。

| 字段 | 类型与约定 |
| --- | --- |
| `name` | 字符串，注册表内唯一；重复登记抛出 `ValueError`。 |
| `toolset` | 字符串，用于按角色、群和运行模式筛选整组工具。 |
| `description` | 字符串，说明用途和适用条件。 |
| `parameters` | 字典，给模型的 JSON Schema。对象参数应列出 `properties` 与 `required`。 |
| `handler` | 异步可调用对象，签名为 `(dict, ToolContext) -> dict \| str`。 |
| `read_only` | 布尔，默认 `False`。一批调用全部标为只读时才可并行。 |
| `available` | 可选的同步谓词 `(ToolContext) -> bool`，默认 `None`，可根据服务、模型和身份进一步隐藏并拒绝工具。 |

| 上下文字段 | 提供的数据 |
| --- | --- |
| `turn` | 对话键、渠道、对话 ID、角色、发送者、私聊或群、运行模式和可选工具集限制。 |
| `session_id` | 当前 SQLite 会话 ID。 |
| `home` | 当前 profile 的主目录和派生路径。 |
| `config` | 本轮配置。 |
| `secrets` | 配置所用密钥映射；读取所需的单个值。 |
| `cancel` | `asyncio.Event`，网关可用它通知工具本轮已中断。 |
| `services` | 运行时注入的服务，例如存储、批准管理器、网关。按功能检查服务是否已提供。 |

## 调用与结果

注册表先按工具集与 `available` 过滤给模型的 schema，执行时再次检查。
参数必须是 JSON 对象，缺少必填项会报错，未在 `properties` 声明的项会被丢弃。
处理函数要自行检查参数类型、范围、路径和跨字段约束。

- 字典以 JSON 字符串交回模型，字符串直接交回。
- 可预期的失败返回含 `error` 的字典，说明原因和可恢复方式。普通异常由注册表转成错误结果并记录日志，异常按[密钥遮蔽规则](config.md#密钥)处理。
- 中断时尽快退出，清理临时文件和运行中的资源。需要捕获取消来清理时，清理完继续传播 `CancelledError`。对话循环会为未执行或被中断的调用保存中断结果。
- 注册表最多保留输出的前 100000 个字符，截断后追加提示。主动返回简明摘要和必要字段，避免大段原始响应。
- 网络和子进程操作设定期限。设计写入操作时考虑重试，尽量使用稳定的目标或请求标识，避免重复创建。
- 密钥、令牌以及含凭据的 URL 不应出现在返回值、日志或子进程环境里。普通成功结果由工具负责脱敏。

## 护栏与风险

注册表没有风险等级字段。`Risk(key, reason)` 用字符串键标识一类操作，并提供给主人看的原因。
`read_only` 控制批处理调度。具备副作用的内置工具在触发风险的路径显式调用批准管理器。
终端会检查命令是否命中危险模式，技能网络安装和修改 Agent 自身配置或身份有强制批准路径。
终端也检查控制结构、包裹命令、嵌套 shell 命令字符串和命令替换中执行的命令。嵌套超出检查深度时需要单次批准。
为执行高风险操作编写工具时，应先调用 `ApprovalManager.check(ctx, action=..., risk=...)`，只在得到 `True` 后继续。

- 一般风险可按键放行。可交互的主人私聊支持本次、当前会话、持久批准与拒绝。
- 受限用户或群的批准转到主对话等主人可处理的位置，只支持允许一次或拒绝。
- 定时任务的批准请求按投递目标路由，群任务和受限用户的任务也通知主对话。`deliver: "none"` 的任务只记录运行结果，批准请求仍可送到主对话或可接收提问的本地控制台。超时、拒绝或无法送达不会批准操作。
- `approvals.mode: "off"`、`approvals.always_allow` 和会话批准只豁免一般风险。强制批准仅允许一次。

系统级软件安装和升级默认需要主人批准，属于一般风险 `pkg_install`。这包括系统包管理器的安装和升级、全局语言包安装，以及 `playwright install-deps`。项目内安装可以直接执行，例如普通的 `npm install` 和不带 `--system` 的 `uv pip install`。

`pip install` 和 `python -m pip install` 默认按系统级处理。通过系统目录之外的显式路径调用 pip 或 Python（如 `.venv/bin/pip`、`venv/bin/python -m pip`）时按项目内安装处理。同一条命令行中，先用 `source` 或 `.` 从以 `/activate` 结尾的路径激活虚拟环境，再通过命令名调用 pip 或 Python，也按项目内安装处理。显式调用 `/usr/bin`、`/usr/local/bin`、`/opt/homebrew/bin` 等系统目录中的程序仍需批准。

护栏基于命令文本判断，不能替代沙箱。护栏由调用方接入，工具的 schema 和可见性本身无法限制处理函数的主机权限。

## 内置工具集

默认列表示工具集的角色许可。已批准的群依次查找 `groups.<渠道:chat_id>.toolsets`、`group_defaults.toolsets` 和 `tools.restricted`，采用第一份已设置的列表。主人私聊默认允许全部已登记工具集。运行模式和工具自己的可用性条件还会继续收窄范围。

| 工具集 | 工具 | 默认许可 |
| --- | --- | --- |
| `browser` | `browser_navigate`、`browser_snapshot`、`browser_click`、`browser_type`、`browser_scroll`、`browser_press`、`browser_back`、`browser_screenshot`、`browser_close` | 主人 |
| `clarify` | `clarify` | 主人，需可交互渠道 |
| `code_execution` | `execute_code` | 主人 |
| `cron` | `cronjob` | 主人，需调度任务服务与聊天模式 |
| `delegation` | `delegate_task` | 主人 |
| `file` | `read_file`、`write_file`、`patch`、`search_files` | 主人 |
| `image` | `image_generate` | 主人，需生图模型 |
| `kanban` | `kanban_list`、`kanban_show`、`kanban_create`、`kanban_link`、`kanban_assign`、`kanban_comment`、`kanban_block`、`kanban_unblock`、`kanban_complete`、`kanban_request_review`、`kanban_request_changes` | 主人，按看板运行上下文再筛选 |
| `memory` | `memory` | 主人私聊 |
| `messaging` | `send_message` | 主人 |
| `session_search` | `session_search` | 主人，需会话存储 |
| `skills` | `skills_list`、`skill_view`、`skill_manage` | 主人，管理操作限主人私聊 |
| `terminal` | `terminal`、`process_manage` | 主人 |
| `todo` | `todo_list` | 主人 |
| `tts` | `text_to_speech` | 主人，需语音合成模型 |
| `vision` | `vision_analyze` | 主人，需支持视觉的模型 |
| `web` | `web_extract`、`web_search` | 主人、受限用户和已批准的群，搜索需配置服务 |

## 查看和配置工具集

```sh
pion-agent toolsets list
pion-agent toolsets disable terminal
pion-agent toolsets enable session_search --restricted
pion-agent toolsets enable skills --group-default
pion-agent toolsets disable terminal --group-default
```

`toolsets list` 显示主人、受限用户和群默认的工具集状态。首次写入 `group_defaults.toolsets` 时以 `tools.restricted` 为起点，并提示将失去技能的已配置或已批准群。`--group-default` 与 `--restricted` 分别修改不同的范围，每次只能选一个。批准群配对码后，命令会显示该群生效的工具集和技能清单。

空列表禁用目标范围的所有工具集。运行时的插件和 MCP 工具集可在配置中用实际工具集名声明。[工具集配置](config.md)

各运行模式的排除项见 [架构](architecture.md)。

## 技能路径和授权边界

技能清单有限时，`read_file`、`search_files`、`vision_analyze` 和 `send_message` 附件在访问技能文件时，只允许读取当前 profile 中获授权的技能目录。搜索跳过清单外技能路径，`write_file` 和 `patch` 拒绝写入技能目录。其他 profile 的 `skills/` 和回收目录 `skills/.trash/` 也受保护。各 profile 的 `cache/skill-sources/` 保存技能源副本，清单有限的会话无法访问。路径检查同时考虑原路径、解析结果和文件身份。

带 `terminal`、`code_execution`、`browser`、插件或 MCP 工具的会话可能通过独立路径读取技能，技能清单无法强制约束这些工具。终端对自我修改命令的批准依靠静态文本识别，属于尽力拦截。Agent 经终端执行匹配到的 `skills grant` 或 `toolsets` 写操作时，仍须主人批准。

技能目录以外的现有硬链接，以及单独绑定挂载到别处的技能子目录，其中的文件仍可能被读取。主人使用 `dir:` 将看板工作区设在技能目录或其父目录时，`save_artifacts` 可能复制技能文件。[技能授权和继承规则](skills.md#会话技能授权)
