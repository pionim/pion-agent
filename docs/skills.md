# 技能市场

技能保存在当前 profile 的 `skills/<名字>/`。`SKILL.md` 的 YAML 头须含 `name` 和 `description`。建议目录名与 `name` 一致。两者不一致时，扫描器按 YAML 的 `name` 加载，`skills list` 会显示警告。市场安装会记录来源、提交和文件哈希，供后续检查与更新。

## 搜索和安装

```sh
pion-agent skills sources list
pion-agent skills sources add owner/repo --name team
pion-agent skills search 周报
pion-agent skills search 周报 --refresh
pion-agent skills install source:team --path skills/weekly-report --name weekly-report
pion-agent skills list
```

把示例中的仓库和技能替换为自己的来源。缺省源为 `anthropics/skills`，用 `skills sources remove <名字>` 移除。目标可写成 `owner/repo[/子路径][@引用]` 或 Git 地址，也可用 `--path` 与 `--ref` 指定位置和版本。搜索按名字和描述匹配所有关键词，结果附有可直接执行的安装命令。多个技能在同一目标目录下时，用 `--name` 指定所需技能。

`skills list` 按主人本机私聊的权限和当前配置检查 `requires_toolsets`。工具集已登记但未对主人启用时，可用 `pion-agent toolsets enable <工具集>` 启用。工具集不存在时，检查网关所需插件或 MCP 服务器的配置。列表在本机运行，不加载插件，也不连接 MCP 服务器。对 `mcp:<服务器名>`，列表检查服务器是否已配置、已启用且获准供主人使用。实际工具需要等网关连接并登记后才可用。

技能包含 Agent 会遵循的指令，也可能包含 Agent 会执行的脚本。只从信任的来源安装。确认前查看来源、提交号、脚本清单和风险提示。结构检查会拒绝符号链接等不安全内容，内容提示只能识别部分风险。Agent 以主人身份通过 `skill_manage` 请求安装或更新时，仍需主人批准。命令行确认提示为 `[y/N]`，输入 `y` 或 `yes` 同意，输入 `n`、`no` 或直接回车取消，字母大小写均可。非交互环境需显式给出 `--yes`。

## 更新和删除

```sh
pion-agent skills update --check
pion-agent skills update weekly-report
pion-agent skills remove weekly-report
```

省略技能名会检查所有市场安装的技能。更新检测到本地修改会停下，核对差异后可明确使用 `--force`，旧版本会保存在 `skills/.trash/`。删除也会移入该回收目录。手工添加的技能可列出和删除。用 `/reset` 开始新会话以刷新技能索引。

市场功能需要本机 Git。搜索、安装和检查技能更新会按需获取仓库；列出技能和启动网关只读本机数据。当前只支持 Git 来源，暂无签名校验、依赖解析和自动更新。

## 会话技能授权

授权决定哪些技能会出现在会话索引中，以及 `skills_list`、`skill_view` 和 `skill_manage` 能访问哪些技能。清单外和不存在的技能都返回 `Unknown skill`，包括读取支持文件或更新市场技能时。市场安装仍可提交给主人批准。创建的技能若不在当前清单内，须先授权才能在该会话使用。

每个会话取第一份已设置的清单。

| 会话 | 从高到低的优先级 | 全部省略时 |
|---|---|---|
| 已批准的群（含群里的主人） | `groups.<渠道:chat_id>.skills` → `group_defaults.skills` → `skills.allow` | 有 `group_defaults` 段时为空，否则为全部 |
| 受限私聊 | `dms.<渠道:chat_id>.skills` → `skills.allow` | 全部 |
| 主人私聊 | `dms.<渠道:chat_id>.skills` | 全部 |

`[]` 表示空清单，`["*"]` 表示全部。省略键会继承下一层。空的 `group_defaults: {}` 或 YAML null 也算已设置该段。首次设置群默认工具集时，仍无技能清单覆盖的群可能因此失去技能。群默认值也会自动应用到以后批准的新群。

委派子会话和看板工作进程还会与 `skills.subagent` 取交集。委派使用父会话的基础清单，看板使用主人基础清单。省略 `skills.subagent` 时沿用基础清单。定时任务按创建会话的清单检查和预载技能，每次运行读取当前配置。撤销授权后，下一次运行会标记对应技能不可用。

通过 `cronjob` 创建任务或更新其技能列表时，工具会拒绝创建会话未授权的技能。`pion-agent cron add --skill` 则按本机 `local:local` 会话的授权检查，遇到未授权技能会提示并保存任务。定时任务即使投递到其他会话，授权归属仍是创建会话。

```sh
pion-agent skills grant list
pion-agent skills grant show --group feishu:oc_example
pion-agent skills grant set --group-default weekly-report
pion-agent skills grant add --group feishu:oc_example release-notes
pion-agent skills grant remove --group feishu:oc_example release-notes
pion-agent skills grant set --dm feishu:oc_private.1
pion-agent skills grant unset --group feishu:oc_example
```

`show` 和写操作选择一个范围，可用 `--global`、`--subagent`、`--group-default`、`--group 渠道:chat_id` 或 `--dm 渠道:chat_id`。使用 `pion-agent --profile <名字> skills grant …` 修改指定 profile。无技能名的 `set` 写入空清单，`unset` 删除该层设置并恢复继承。若群默认段删完后为空，`unset --group-default` 会移除整个 `group_defaults` 段。若该层未设置，`add` 和 `remove` 先复制继承到的有限清单再修改。生效清单为全部时，两者都要求先用 `set` 指定清单。

CLI 写入后会请求当前 profile 的运行中网关热加载。若提示尚未生效，请重启该网关。生效清单变化时，下一轮会新建会话、刷新技能索引并从新上下文开始。已有会话在授权未变化时继续使用。旧会话已经保存的技能内容仍可能通过 `session_search` 找到。

授权按技能 YAML 中的名字匹配。删除技能后安装同名技能会沿用原授权，`skills update` 也会改变已授权技能的内容。

使用技能工具还需启用 `skills`，技能声明的 `requires_toolsets` 也须满足。用 `skills grant show` 或 `pion-agent doctor` 检查缺失条件和无法强制授权的工具集。群消息对全体成员可见，回复可能复述技能正文。授权前应移除正文中的密钥和内部地址。[工具与安全边界](tools.md#技能路径和授权边界)
