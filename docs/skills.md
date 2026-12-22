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
