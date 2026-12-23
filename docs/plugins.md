# 插件

目录插件放在当前主目录的 `plugins/<名字>/`。从 [hello 示例](../examples/plugins/hello/) 开始即可试用。

```text
plugins/hello/
  plugin.yaml
  plugin.py
  data/          # 首次访问 ctx.data_dir 时创建
```

| 清单字段 | 规则 |
| --- | --- |
| `name` | 必填，匹配 `[a-z][a-z0-9_-]{0,31}`，与目录名或包的入口点名字一致。 |
| `version` | 必填，非空字符串，例如 `"1.0.0"`。 |
| `description` | 必填，非空单行字符串，最多 200 字符。 |
| `api_version` | 必填，整数 `1`。 |
| `entry` | 目录插件的相对 `.py` 路径，默认 `plugin.py`，指向目录内的普通文件。已安装包省略此字段。 |
| `provides.tools` | 可选，工具名列表。工具名只能用小写字母、数字和下划线，以小写字母开头，最长 48 字符。内置名字和 `mcp__` 前缀保留。 |
| `provides.commands` | 可选，命令名列表，省略 `/`，格式与工具名相同。内置命令名保留。 |
| `provides.channels` | 可选，渠道名列表，匹配 `[a-z][a-z0-9_]{0,31}`。内置渠道名保留。 |
| `provides.hooks` | 可选，声明下表中的钩子点。 |
| `requires.env` | 可选，声明密钥变量名，匹配 `[A-Z_][A-Z0-9_]*`。把值写入主目录的 `.env`。 |

各列表中的名字须唯一。清单使用 UTF-8，大小上限 64 KiB，禁止 YAML 锚点及别名。正式安装时，`plugins/`、插件目录、入口文件及其所在目录须拒绝组和其他用户写入。

目录入口定义同步函数 `register(ctx: PluginContext) -> None`。从 `pion_agent.plugins.api` 导入接口类型。上下文提供以下属性。

| 属性 | 用途 |
| --- | --- |
| `ctx.name` | 插件名。 |
| `ctx.config` | `config.yaml` 中 `plugins.config.<名字>` 的只读映射，默认空。 |
| `ctx.secrets` | 仅含 `requires.env` 已声明且存在的变量的只读映射。 |
| `ctx.logger` | 名为 `pion_agent.plugins.<名字>` 的 Python logger。 |
| `ctx.data_dir` | 当前主目录的 `plugins/<名字>/data/`，类型为 `Path`。 |

在 `register` 中调用下列方法。每个名字或钩子点须先在清单声明，未登记的声明项会给出日志提醒。

**登记工具**。异步处理函数接收参数字典和 `ToolContext`，返回字符串或字典。`Tool` 的 `toolset` 由加载器改为 `plugin:<名字>`。

```python
from pion_agent.plugins.api import Tool

async def hello(args, tool_ctx):
    return f"你好，{args['name']}！"

def register(ctx):
    ctx.register_tool(Tool(
        name="hello", toolset="plugin:hello", description="Greet the named person",
        parameters={"type": "object", "properties": {"name": {"type": "string"}},
                    "required": ["name"]},
        handler=hello, read_only=True,
    ))
```

**登记钩子**。处理函数接收一个事件，可同步或异步。

```python
from pion_agent.plugins.api import Deny

def check_tool(event):
    if event.name == "mcp__files__write_file":
        return Deny("禁止通过此服务器写文件")

def register(ctx):
    ctx.register_hook("pre_tool_call", check_tool)
```

| 钩子点 | 事件类型 | 字段 |
| --- | --- | --- |
| `session_start` | `SessionStart` | `turn`、`session_id` |
| `turn_start` | `TurnStart` | `turn`、`session_id`、`text`（用户输入） |
| `turn_end` | `TurnEnd` | `turn`、`session_id`、`status`、`text`（轮次回复） |
| `pre_tool_call` | `PreToolCall` | `turn`、`session_id`、`call_id`、`name`、`arguments`（JSON 字符串） |
| `post_tool_call` | `PostToolCall` | `turn`、`session_id`、`call_id`、`name`、`arguments`、`result`、`ok`、`seconds` |
| `pre_send` | `PreSend` | `channel`、`chat_id`、`text`（待发文字，含整段聊天回复） |

登记任意 `pre_send` 钩子后，网关会缓冲整轮聊天回复，等回复结束后统一过滤，再一次性发出保留的正文。没有登记该钩子时，聊天回复照常逐段发送。

`turn` 是 `TurnContext`。`pre_tool_call` 返回 `Deny(reason)` 可阻止本次调用。`pre_send` 返回字符串可替换文字，返回 `DROP` 或空字符串可丢弃。`Deny` 和 `DROP` 从 `pion_agent.plugins.api` 导入。其他钩子仅用于观察事件。每个处理函数的等待上限由 `hooks.timeout` 配置，默认 5 秒。异常和超时会记入最近故障，主流程继续。同步钩子超时后可能继续执行，编写钩子时应给外部操作设置时限。

**登记斜杠命令**。异步处理函数接收 `CommandContext`，含 `name`、`args`、`turn` 和 `sender_role`，返回字符串作为回复，或返回 `None`。`owner_only` 默认为 `True`。

```python
async def hello_command(command_ctx):
    return f"你好，{command_ctx.args or '朋友'}！"

def register(ctx):
    ctx.register_command("hello", "打招呼", hello_command, owner_only=True)
```

**登记渠道**。同步工厂接收 `home, config, secrets`，返回同名的 `Channel` 实例或 `None`。在自己的模块中继承 `pion_agent.plugins.api.Channel`，实现 `start`、`stop`、`send_text`、`start_stream`、`check`，启动时用传入的消息处理器接收事件。

```python
from .room import RoomChannel

def register(ctx):
    settings = ctx.config
    token = ctx.secrets.get("ROOM_TOKEN")

    def factory(home, config, secrets):
        if settings.get("enabled") and token:
            return RoomChannel(settings, token)  # RoomChannel.name = "room"

    ctx.register_channel("room", factory)
```

**平台合同**。新渠道可用 `ctx.register_platform("room", factory)` 登记。清单用
`provides.channels` 声明渠道名、顶层 `settings: [room_id]` 声明配置键、
`requires.env` 声明环境变量。工厂只接收一个公开的 `PlatformSettings`，
其中 `config` 和 `secrets` 分别提供已配置的声明项，均为只读映射。
设置缺失时，工厂可以返回 `None` 来跳过启动。
平台合同是 API v1 的新增功能。使用 `settings` 或 `register_platform`
的插件需要包含此功能的宿主版本。较早版本会以未知字段拒绝包含 `settings` 的清单。

工厂返回同名的 `PluginChannel`。复用 `Channel` 的启动、收事件和流式回复接口，
并实现 `deliver(chat_id, parts)`。每个 `DeliveryPart` 是文字、文件、图片或语音。
按请求顺序返回 `DeliveryReceipt`，例如 `DeliveryReceipt((True, False, True))`
表示第二项投递失败。遇到单项失败时保留其他项的结果，网关会按项反馈。
普通单条或单附件发送也会调用此方法，流式回复仍使用 `start_stream`。
如果批次中途抛错，且已确认部分项目成功，可抛出
`PartialDeliveryError(receipt)`，回执仍须覆盖全部项目，未确认项填 `False`。
普通异常或格式无效的回执无法确认各项投递状态，请先核实接收情况再重发。

```sh
pion-agent plugins list
pion-agent plugins info hello
pion-agent plugins enable hello
pion-agent plugins disable hello
```

插件默认停用。启停写入 `plugins.enabled`，重启网关或重新启动独立聊天后生效。上述管理命令仅检查清单。`doctor` 会加载配置中已启用的插件进行诊断。**只启用信任的代码。** 插件与 Agent 在同一进程中运行，拥有该进程的主机权限，能读取文件、访问网络。工具登记的权限规则控制模型可用的工具，插件本身拥有进程权限。导入、登记失败或存在重名冲突时，该插件加载失败并撤回登记，其他扩展和内置功能继续工作。

已安装包在顶层 Python 包内包含 `plugin.yaml`，并在发行包中包含该文件。清单的 `name` 与入口点名一致，省略 `entry`。例如，将清单放在 `hello_package/plugin.yaml`，在 `pyproject.toml` 添加以下入口点，并让 `hello_package/plugin.py` 提供 `register(ctx)`。

```toml
[project.entry-points."pion_agent.plugins"]
hello = "hello_package.plugin:register"

[tool.setuptools.package-data]
hello_package = ["plugin.yaml"]
```

## 从其他 Agent 框架的插件移植

pion-agent 使用自己的插件接口，兼容范围以 `pion_agent.plugins.api` 为准。其他框架的插件需要适配后运行。

| 原插件中的功能 | pion-agent 中的写法 |
| --- | --- |
| 登记工具 | 在 `provides.tools` 声明名字，调用 `ctx.register_tool(Tool(...))`。 |
| 登记钩子 | 在 `provides.hooks` 声明钩子点，调用 `ctx.register_hook(point, handler)`，按上表读取事件字段。 |
| 登记命令 | 在 `provides.commands` 声明名字，调用 `ctx.register_command(name, description, handler, owner_only=True)`。 |
| 读取配置和密钥 | 从 `ctx.config` 读取 `plugins.config.<名字>`，在 `requires.env` 声明变量后用 `ctx.secrets` 取值。 |

## 给插件写测试

从 `pion_agent.plugins.testing` 导入 `load_plugin`，指定插件目录与 pytest 提供的临时主目录。辅助函数允许开发源目录组可写，仍拒绝受检查的源路径对其他用户开放写入。复制到临时主目录后，辅助函数移除副本文件和目录的组及其他用户写权限，再通过正式加载器检查清单和登记，加载失败时抛出 `UserFacingError`。使用新的临时主目录可以避免同名安装冲突。可用 `config` 传入该插件的配置映射，用 `secrets` 传入测试密钥。插件上下文只接收清单已声明的密钥。

在仓库根目录用 pytest 运行下面的 [hello 示例](../examples/plugins/hello/)测试。辅助函数返回 `PluginHarness`，其 `tools`、`commands`、`hooks` 和 `channels` 可用于检查登记结果，`data_dir` 是临时主目录下的插件数据目录。

```python
from pathlib import Path

import pytest

from pion_agent.plugins.testing import load_plugin


@pytest.mark.asyncio
async def test_hello_plugin(tmp_path):
    harness = load_plugin(Path("examples/plugins/hello"), home=tmp_path)
    assert set(harness.tools) == {"hello"}
    assert "turn_end" in harness.hooks
    assert await harness.call_tool("hello", {"name": "小王"}) == "你好，小王！"
    assert await harness.run_command("hello", "小李") == "你好，小李！"
```

`call_tool` 走正式工具分派器，返回模型可见的结果字符串，未知工具名抛出 `KeyError`。`run_command` 执行登记的命令处理函数，返回其回复或 `None`。两种调用默认以主人身份执行，可以通过 `role` 传入 `pion_agent.identity.Role`。需要测试网关或钩子触发时机时，使用对应的集成测试。

用 `async with harness.platform("room") as fixture` 启停平台。通过
`fixture.messages` 和 `fixture.interactions` 检查入站事件，通过
`await fixture.deliver(chat_id, parts)` 发出测试批次并断言回执。
夹具校验渠道名和回执项数，网络依赖由插件测试替换。
