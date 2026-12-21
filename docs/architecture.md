# 架构

一个 profile 由一个运行时持有配置、身份、会话库、工具表和渠道。命令行入口创建运行时，网关处理渠道事件，Agent 执行一轮对话。

```text
渠道：验证平台事件，适配成 InboundMessage
  ↓
网关：事件去重 → 群寻址 → 群批准 / 私聊配对 → 身份和命令 → 对话队列
  ↓
对话循环：会话系统提示和历史 → 压缩检查 → 流式调用模型
  ↓                                            ↑
工具：工具集和可用性检查 → 钩子 / 按需批准 → 结果入库 → 继续迭代
  ↓
网关与渠道：打开流式句柄 → 逐段追加，或在本轮结束时经 pre_send 过滤后追加 → 结束发送
```

每个对话的消息按队列顺序执行，不同对话可以并行。`/stop` 中断当前轮并清理待处理队列，`/reset` 创建新会话。
系统提示在新会话创建时组装并保存，更新人设、记忆和技能后可开新会话查看效果。
当上下文达到阈值，压缩会保存摘要检查点，并在发给模型的上下文中保留系统提示和近期消息；会话库仍保留原始消息。
一批工具都声明只读时可并行，其他批次顺序执行。需要批准的工具调用会暂停等待决定。

## 模块地图

| 路径 | 职责 |
| --- | --- |
| `pion_agent/__init__.py` | 版本与仓库地址常量。 |
| `pion_agent/__main__.py` | 模块执行入口。 |
| `pion_agent/admin.py` | 管理命令的参数处理与输出适配。 |
| `pion_agent/agent.py` | 会话初始化、轮次执行、模型迭代和工具批处理。 |
| `pion_agent/apikeys.py` | 兼容 API 客户端令牌签发、验证及撤销。 |
| `pion_agent/approval.py` | 终端风险匹配、批准路由和审计。 |
| `pion_agent/browser/` | Chromium 上下文、浏览器会话与访问策略。 |
| `pion_agent/channels/` | 渠道契约、工厂注册与各平台适配。 |
| `pion_agent/cli/` | 命令解析、运行时装配、管理与诊断。 |
| `pion_agent/compaction.py` | 上下文估算与压缩摘要。 |
| `pion_agent/config.py` | YAML 与密钥加载、校验、原子写入和模型解析。 |
| `pion_agent/console/` | 本地终端渠道和 Unix 套接字控制台。 |
| `pion_agent/cron/` | 定时任务定义、排程和投递。 |
| `pion_agent/errors.py` | 可展示给用户的错误类型。 |
| `pion_agent/gateway.py` | 入站路由、对话队列、交互提示与出站回复。 |
| `pion_agent/gitio.py` | Git 子进程运行和环境过滤。 |
| `pion_agent/hooks.py` | 插件钩子的事件、分发、限时与故障记录。 |
| `pion_agent/identity.py` | 用户和群配对、允许名单与主人身份。 |
| `pion_agent/kanban/` | 看板库、任务认领和工作进程、评审与通知。 |
| `pion_agent/llm.py` | 对话模型流式适配、重试和候补。 |
| `pion_agent/lock.py` | 同一 profile 的网关进程锁。 |
| `pion_agent/mcp/` | MCP 配置、连接与工具注册。 |
| `pion_agent/media_models.py` | 媒体模型解析与图像、音频请求。 |
| `pion_agent/memory.py` | 记忆文件读取与更新。 |
| `pion_agent/paths.py` | profile 主目录解析、安全目录和派生路径。 |
| `pion_agent/plugins/` | 插件清单、发现、加载与登记接口。 |
| `pion_agent/profiles.py` | profile 的列出、创建、克隆和删除。 |
| `pion_agent/prompt.py` | 会话系统提示组装。 |
| `pion_agent/prompts_io.py` | 按钮和文本提示、多目标等待与应答。 |
| `pion_agent/selfupdate.py` | 手动 Git 更新与更新记录。 |
| `pion_agent/service.py` | launchd、systemd 服务描述及管理。 |
| `pion_agent/skillhub/` | 技能来源解析、获取、审查及安装。 |
| `pion_agent/skills.py` | 本地技能扫描、可用性和修改。 |
| `pion_agent/store.py` | SQLite 会话、消息、压缩检查点、全文搜索与去重。 |
| `pion_agent/tools/` | 工具注册表和内置工具。 |
| `pion_agent/tui/` | Textual 全屏界面、会话及看板视图。 |

## 主目录与文件权限

缺省主目录为 `~/.pion-agent/`，可用 `PION_AGENT_HOME` 指定其他根。
用全局 `--profile` 或 `PION_AGENT_PROFILE` 选择 profile。非默认 profile 使用根目录下的 `profiles/<名字>/`，各自存放配置、密钥、身份、会话和网关锁。
看板始终写根目录的 `kanban/`，所有 profile 共用看板库、任务工作区、运行日志与调度锁。默认由 default profile 调度，多个网关同时启用调度时只有持锁的网关派工。
程序新建的主目录及基础子目录请求权限 `0700`，已有目录不会由 `Home.ensure()` 重新设权。下列按写入者列出文件权限，手工复制的文件由复制者负责。

| 位置 | 内容、写入者和权限 |
| --- | --- |
| `config.yaml`、`.env` | 设置和密钥，由设置及管理命令原子写入，`0600`。 |
| `SOUL.md` | 开发者写的人设。手写时使用 `0600`。 |
| `state.db` | 网关或本地会话的 SQLite 数据，`0600`。SQLite 同目录维护日志或辅助文件。 |
| `pairing/` | 身份模块记录待批准和批准状态，`identity.json` 为 `0600`，目录锁协调并发更新。 |
| `api_keys.json` | `api-keys` 管理命令保存令牌的校验摘要，`0600`。 |
| `inbox/`、`outbox/` | 网关接收附件，工具生成待发送媒体；入站日期目录用 `0700`，文件用 `0600`。出站文件由各写入者创建，存放于私有目录。 |
| `memories/` | `MEMORY.md`、`USER.md` 由记忆服务写入，`0600`。 |
| `skills/` | 开发者或技能工具写入技能。安装器新建目录和可执行文件请求 `0700`，普通文件请求 `0600`。 |
| `plugins/` | 开发者安装清单与代码，插件上下文按需创建 `<名字>/data/`，数据目录为 `0700`。 |
| `cron/` | 定时任务服务维护 `jobs.json` 与 `runs/` 下的运行记录，原子写入的文件为 `0600`。 |
| `platforms/` | 渠道写自己的运行状态，Pion IM和 Telegram 以私有临时文件替换轮询状态。 |
| `browser/` | 启用持久登录时，浏览器工具在 `0700` 目录保存 `0600` 的状态文件。 |
| `cache/` | 技能获取器缓存来源仓库，锁文件请求 `0600`，缓存目录使用私有目录。 |
| `run/`、`gateway.lock` | 控制台套接字为 `0600`，路径过长时移到私有临时目录。网关锁文件以 `0600` 创建。 |
| `logs/`、`approvals.log` | 服务管理器设置服务日志，批准管理器写主目录下的审批日志，审批日志为 `0600`。 |
| `kanban/` | 看板与调度器管理共享数据库、工作区和日志，私有目录为 `0700`，数据库与工作进程日志用 `0600`。 |
| `update.json` | 更新命令写共享更新状态文件，`0600`。 |
| `profiles/` | profile 管理器创建独立主目录，目录以 `0700` 创建。 |

## 权限模型

- 本地渠道视为主人。远端渠道可返回已认证的角色。渠道返回空值时，网关检查运行时的主人渠道名单，再查询该渠道的配对身份。未知私聊用户只能开始配对，批准后默认为受限用户。主人身份由主机管理。
- 群需要预批准或群配对批准，且只处理指向机器人的消息。即使发送者是主人，群的对话轮仍使用群权限。只有允许 `memory` 工具集的主人私聊才会在新会话提示中注入主人记忆。一些群管理命令另检查真实发送者身份。
- 工具集按主人、受限用户或群配置选取，再交集本轮允许集并扣除模式排除项，最后由各工具的可用性判定过滤。危险操作的批准另由护栏负责，见 [工具参考](tools.md)。

| 轮次模式 | 排除的工具集 |
| --- | --- |
| `chat` | 无额外排除 |
| `cron` | `cron`、`clarify`、`kanban` |
| `delegate` | `delegation`、`cron`、`memory`、`messaging`、`clarify`、`kanban` |
| `kanban` | `cron`、`clarify`、`messaging` |

主对话可以明确配置。缺省从已登记主人中寻找有私聊地址的身份，用于出站通知和批准路由。看板工作进程和网关可以利用本地控制台套接字协调。

## 安静启动

项目不发送遥测，不要求绑定统一账号，未配置渠道和可选服务时不联网。渠道凭据与模型服务凭据分别由使用者配置。
`tests/test_quiet_start.py` 记录套接字连接，分别验证空主目录的管理命令，以及配置了回环假模型但没有渠道的网关在初始化、启动、停止期间没有发出请求。它还检查显式关闭的渠道，即使配置了凭据也不连接。
