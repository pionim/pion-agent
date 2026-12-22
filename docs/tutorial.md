# 自定义 Agent 教程

## 1. 你将做出什么

你将做出一个能从对话记账的 Agent。插件 `ledger` 提供记账和汇总两个工具，把账目逐行存成 JSON。你也可以用 `/ledger` 直接查合计，跳过模型。

> - 主人：记一笔午饭 12.5
> - Agent：已记账 12.5 元。
> - 主人：/ledger
> - Agent：合计 12.5 元

## 2. 准备主目录与模型

按 [安装说明](../README.md#安装与设置)安装 pion-agent。在当前终端指定一个全新的主目录，避免影响已有配置。

```sh
export PION_AGENT_HOME="$HOME/.pion-ledger"
export PION_AGENT_PROFILE=default
pion-agent setup
```

这一步需要支持工具调用的 OpenAI 兼容模型。按以下顺序回答向导：

1. 在语言菜单选择「中文」，然后在服务商菜单选择「自定义（OpenAI 兼容）」。
2. 输入服务商名称（例如 `ledger`）、模型 API 地址和密钥。地址要包含服务要求的路径前缀，例如 `/v1`。
3. 从列表选择模型。可使用方向键和关键词过滤，编号菜单则输入对应的编号。列表不可用时，直接输入模型名。
4. 窗口来自模型 API 或内置表时，向导会显示数值与来源并继续。出现 `128000 tokens` 的 `[Y/n]` 提示时，可回车接受，或输入模型支持的正整数窗口值。
5. 模型验证通过后，在渠道菜单输入 `4` 暂不连接。若出现本地转写的 `[Y/n]` 提示，输入 `n` 跳过。询问是否启用 OpenAI 兼容入口时，回车接受 `[y/N]` 的默认否。

回车采用提示中大写字母表示的默认值。也可输入 `y`、`yes`、`n`、`no`，大小写均可。向导会在主目录生成 `config.yaml` 和保存密钥的 `.env`。完成后用 `pion-agent chat` 在本机对话，或以后再运行 `pion-agent setup` 连接渠道。

## 3. 写人设

在主目录创建 `SOUL.md`，让模型知道如何处理记账请求。

```markdown file=SOUL.md
你是一本认真核对的午饭账本。
用人民币元记账。主人要求记录支出时，用 ledger_add 保存金额和备注；询问总支出时，用 ledger_total 查询已有账目，再用中文回答。
```

确认文件位于 `$PION_AGENT_HOME/SOUL.md`。稍后从本机对话验证工具是否被调用。

## 4. 写插件清单

在主目录下创建 `plugins/ledger/`，把完整清单保存为 `plugins/ledger/plugin.yaml`。清单先声明最终会登记的两个工具和一个命令。

```yaml file=plugins/ledger/plugin.yaml
name: ledger
version: "1.0.0"
description: 记账与汇总
api_version: 1
entry: plugin.py
provides:
  tools: [ledger_add, ledger_total]
  commands: [ledger]
```

核对入口名是 `plugin.py`，工具名和命令名与下面的登记代码一致。插件目录和入口文件应只有当前用户可写，具体要求见 [插件参考](plugins.md)。

## 5. 写两个工具

把下面的完整文件存为 `plugins/ledger/plugin.py`。记账工具检查金额和备注，成功时向 `ctx.data_dir / "ledger.jsonl"` 追加一行。汇总工具从头读账本，跳过无法读取为有效账目的行并报告行数。账本还不存在时，合计为零。

```python file=plugins/ledger/plugin.py
import json
from decimal import Decimal

from pion_agent.plugins.api import PluginContext, Tool, ToolContext


def valid_amount(amount: object) -> bool:
    return type(amount) in (int, float) and 0 < amount < float("inf")


def summarize(ledger) -> str:
    total = Decimal(0)
    skipped = 0
    if ledger.exists():
        with ledger.open(encoding="utf-8", errors="replace") as book:
            for line in book:
                try:
                    row = json.loads(line)
                except ValueError:
                    row = None
                if not isinstance(row, dict) or not valid_amount(row.get("amount")):
                    skipped += 1
                    continue
                total += Decimal(str(row["amount"]))
    suffix = f"，跳过了 {skipped} 行" if skipped else ""
    return f"合计 {total.normalize():f} 元{suffix}"


def register(ctx: PluginContext) -> None:
    ledger = ctx.data_dir / "ledger.jsonl"
    async def ledger_add(args: dict, _ctx: ToolContext) -> str | dict:
        amount, note = args["amount"], args["note"]
        if not valid_amount(amount):
            return {"error": "金额必须是有限的正数。"}
        if not isinstance(note, str) or not note.strip():
            return {"error": "备注不能为空。"}
        row = json.dumps({"amount": amount, "note": note}, ensure_ascii=False)
        with ledger.open("a", encoding="utf-8") as book:
            book.write(row + "\n")
        return f"已记账 {amount} 元：{note}"

    async def ledger_total(_args: dict, _ctx: ToolContext) -> str:
        return summarize(ledger)

    ctx.register_tool(Tool(
        name="ledger_add", toolset="plugin:ledger", description="Record an expense in yuan.",
        parameters={
            "type": "object",
            "properties": {"amount": {"type": "number"}, "note": {"type": "string"}},
            "required": ["amount", "note"],
        },
        handler=ledger_add,
    ))
    ctx.register_tool(Tool(
        name="ledger_total", toolset="plugin:ledger", description="Sum expenses in yuan.",
        parameters={"type": "object", "properties": {}},
        handler=ledger_total, read_only=True,
    ))
```

## 6. 加斜杠命令

用下面的完整版本替换 `plugins/ledger/plugin.py`。新登记的 `/ledger` 仅主人可用，与工具共用同一个汇总函数。

```python file=plugins/ledger/plugin.py
import json
from decimal import Decimal

from pion_agent.plugins.api import CommandContext, PluginContext, Tool, ToolContext


def valid_amount(amount: object) -> bool:
    return type(amount) in (int, float) and 0 < amount < float("inf")


def summarize(ledger) -> str:
    total = Decimal(0)
    skipped = 0
    if ledger.exists():
        with ledger.open(encoding="utf-8", errors="replace") as book:
            for line in book:
                try:
                    row = json.loads(line)
                except ValueError:
                    row = None
                if not isinstance(row, dict) or not valid_amount(row.get("amount")):
                    skipped += 1
                    continue
                total += Decimal(str(row["amount"]))
    suffix = f"，跳过了 {skipped} 行" if skipped else ""
    return f"合计 {total.normalize():f} 元{suffix}"


def register(ctx: PluginContext) -> None:
    ledger = ctx.data_dir / "ledger.jsonl"
    async def ledger_add(args: dict, _ctx: ToolContext) -> str | dict:
        amount, note = args["amount"], args["note"]
        if not valid_amount(amount):
            return {"error": "金额必须是有限的正数。"}
        if not isinstance(note, str) or not note.strip():
            return {"error": "备注不能为空。"}
        row = json.dumps({"amount": amount, "note": note}, ensure_ascii=False)
        with ledger.open("a", encoding="utf-8") as book:
            book.write(row + "\n")
        return f"已记账 {amount} 元：{note}"

    async def ledger_total(_args: dict, _ctx: ToolContext) -> str:
        return summarize(ledger)

    async def ledger_command(_ctx: CommandContext) -> str:
        return summarize(ledger)

    ctx.register_tool(Tool(
        name="ledger_add", toolset="plugin:ledger", description="Record an expense in yuan.",
        parameters={
            "type": "object",
            "properties": {"amount": {"type": "number"}, "note": {"type": "string"}},
            "required": ["amount", "note"],
        },
        handler=ledger_add,
    ))
    ctx.register_tool(Tool(
        name="ledger_total", toolset="plugin:ledger", description="Sum expenses in yuan.",
        parameters={"type": "object", "properties": {}},
        handler=ledger_total, read_only=True,
    ))
    ctx.register_command("ledger", "查看账目合计", ledger_command, owner_only=True)
```

## 7. 启用并在本机试用

运行下面的命令。看到「已启用插件 ledger」后，在逐行对话中输入「记一笔午饭 12.5」，再输入 `/ledger`。

```sh run
pion-agent plugins enable ledger
pion-agent chat --plain
```

记账轮应出现 `ledger_add` 的调用，`/ledger` 应直接回复「合计 12.5 元」。输入 `/exit` 退出。检查主目录的 `plugins/ledger/data/ledger.jsonl`，首次试用应只有一行午饭账目。

## 8. 给插件写测试

把测试保存为 `plugins/ledger/test_ledger.py`。`load_plugin` 把插件代码装进一个临时主目录再用正式加载器加载，试用时记下的账本不会被带进测试。

```python file=plugins/ledger/test_ledger.py
from pathlib import Path

import pytest

from pion_agent.plugins.testing import load_plugin


@pytest.mark.asyncio
async def test_ledger(tmp_path):
    ledger = load_plugin(Path(__file__).parent, home=tmp_path)
    assert await ledger.call_tool("ledger_total", {}) == "合计 0 元"
    assert await ledger.call_tool("ledger_add", {"amount": 12.5, "note": "午饭"}) == (
        "已记账 12.5 元：午饭"
    )
    assert await ledger.run_command("ledger") == "合计 12.5 元"
```

用已安装仓库开发依赖的 Python 环境运行，从主目录执行。预期看到 `1 passed`。更多辅助接口见 [给插件写测试](plugins.md#给插件写测试)。

```sh
cd "$PION_AGENT_HOME"
python -m pytest -q plugins/ledger/test_ledger.py
```

## 9. 只开放需要的工具集

把下面的 `tools` 段合并到主目录的 `config.yaml`，保留向导和启用插件命令写入的其他配置。主人只用记账工具集，受限用户只用待办工具集。

```yaml
tools:
  owner: ["plugin:ledger"]
  restricted: [todo]
```

重新启动本机逐行对话，确认主人可以继续用 `ledger_add` 和 `ledger_total`。配置聊天渠道后，重启网关并以受限用户身份对话，该身份的模型工具列表不包含记账工具。角色和群的工具集覆盖见 [配置参考](config.md)。

## 10. 接下来

- 按 [Pion IM接入说明](../README.md#在pion-im中对话) 配对后，从Pion IM私聊记账。
- 按 [定时任务说明](../README.md#定时任务) 创建任务，让它定时查询并发送汇总。使用本节工具集配置时，先按需为主人加入 `cron` 工具集，才能在聊天里管理定时任务。
- 照 [MCP 示例](../examples/mcp/) 接入自带的 [便笺服务器](../examples/mcp/notes_server.py)。
- 参考 [本机渠道示例](../examples/plugins/room/) 编写自己的渠道。
