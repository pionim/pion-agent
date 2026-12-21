# Profile 管理

每个 profile 独立保存配置、密钥、记忆、技能、主人身份和会话。缺省 profile 是 `default`，对应 `~/.pion-agent/`；其他 profile 在根目录的 `profiles/<名字>/` 下。用 `PION_AGENT_HOME` 指定根目录，用 `--profile <名字>` 或 `PION_AGENT_PROFILE` 选择命令使用的 profile。

## 创建和运行

```sh
pion-agent profile create work
pion-agent --profile work setup
pion-agent --profile work run
```

在另一个终端运行 `pion-agent --profile work chat` 连接该 profile 的本机控制台。用 `pion-agent profile list` 查看路径、配置与运行状态，用 `pion-agent profile show work` 查看模型、启用的渠道、技能数和数据库大小。

可以同时运行多个 profile。为每个网关启用至少一个渠道或 OpenAI 兼容入口。不同网关应使用独立的机器人凭据和监听端口。`pion-agent --profile work doctor` 会提示不同 profile 之间重复配置的 Webhook 或 API 监听端口。

## 克隆和删除

```sh
pion-agent profile clone work staging
pion-agent profile show staging
pion-agent profile delete staging
```

克隆会复制 `config.yaml`、密钥文件 `.env`、人设、技能和插件。请按密钥文件的要求保管副本。加 `--with-memory` 可同时复制记忆。新 profile 没有旧会话或已批准的身份，需要重新指定主人。内置渠道和 API 入口会关闭。插件及其配置会复制，请在启动前检查插件渠道使用的凭据与监听设置。

删除会永久移除整个 profile，交互式终端要求输入完整名字，非交互终端需显式使用 `--yes`。先停止网关，若已安装后台服务则先运行 `pion-agent --profile staging service uninstall`。`default` 保留。当前暂无改名、导入导出或跨 profile 共享技能和记忆的命令。
