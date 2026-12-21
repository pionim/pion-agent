# 人设与技能示例

把 Agent 设为项目助理，并给它一套整理项目周报的步骤。

## 安装

从仓库根目录运行以下命令。命令使用缺省 profile 的缺省主目录。如果设置了 `PION_AGENT_HOME` 或使用其他 profile，请把目标路径换成该 profile 的实际主目录。复制会覆盖同名文件，请先备份已有的 `SOUL.md` 和 `weekly-report` 技能目录。

```sh
mkdir -p "$HOME/.pion-agent/skills"
cp examples/persona/SOUL.md "$HOME/.pion-agent/SOUL.md"
cp -R examples/persona/skills/weekly-report "$HOME/.pion-agent/skills/"
pion-agent skills list
```

列表应显示 `weekly-report`。

## 试用

在已配置模型、主人可用 `skills` 工具集的会话里，以主人身份发送 `/reset` 开始新会话，重新读取人设和技能索引。然后发一条消息试试。

> 请用周报技能整理「设备盘点」项目 12 月 7 日至 13 日的周报。本周已核对 20 台设备，还有 3 台缺序列号。下周李明负责向仓库核对序列号。

要保存自己的操作流程，可以用主人身份对 Agent 说「请把我刚才确认的步骤用 `skill_manage` 创建成一个名为 `my-workflow` 的技能，写清输入和输出。」保存后发送 `/reset`，让新会话载入更新后的技能索引。

模型按示例指令生成周报的效果未在真实环境验证。

## 卸载

在安装时使用的 profile 下运行以下命令。按终端提示确认后，技能会移入回收目录。

```sh
pion-agent skills remove weekly-report
```

恢复原来的 `SOUL.md`。如果之前没有该文件，删除示例复制的 `SOUL.md`。发送 `/reset` 载入变更。

更多操作见[技能市场](../../docs/skills.md)。
