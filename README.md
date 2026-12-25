# pion-agent

pion-agent 通过Pion IM、Telegram、飞书/Lark 或本机终端使用你配置的 OpenAI 兼容模型，支持多轮流式对话。重启后可以继续已有会话。Agent 可以按权限使用终端、文件和网页等工具。

- 从 Git 来源搜索、安装和更新技能。 [技能市场](docs/skills.md)
- 用多个独立 profile 保存配置与会话，并行运行网关。 [Profile 管理](docs/profiles.md)
- 在共享看板上指派任务、安排评审并接收结果通知。 [多 Agent 看板](docs/kanban.md)
- 检查、应用和回退 Git 安装的程序更新，用 launchd 或 systemd 运行用户级后台服务。 [程序更新与后台服务](docs/update-and-service.md)

## 安装与设置

在 macOS 或 Linux 上运行一行命令（需要已安装 git 和 curl）：

```sh
curl -fsSL https://agent.pion.im/install.sh | bash
```

脚本会检查系统和 Git，通过 uv 准备 Python 3.11。缺少 uv 时会将它安装到用户目录。脚本把程序克隆到 `~/.pion-agent/src` 并安装到 `~/.pion-agent/venv`。自检通过后，脚本将命令链接到 `~/.local/bin/pion-agent`，再进入[设置向导](#设置向导)。全程不使用 sudo。脚本会在支持的用户级 shell 启动文件中配置 `~/.local/bin`，供新会话使用。安装后可在新会话运行 `pion-agent --version` 查看版本。

终端中会显示步骤进度条。重定向输出或使用 `TERM=dumb` 时，每步显示一行纯文本状态。安装提示优先使用有效的 `PION_AGENT_LANG`（`en` 或 `zh`），否则按 `LC_ALL`、`LC_MESSAGES`、`LANG` 的顺序选择语言，以第一个非空值为准。以 `zh` 开头时显示中文，其余情况显示英文。

安装和升级的详细输出追加到 `~/.pion-agent/install.log`，每次运行带 UTC 时间戳。指定 `PION_AGENT_INSTALL_DIR` 时，日志位于该目录的 `install.log`。失败时脚本会显示实际日志路径和最后 20 行，命中凭据规则的行会脱敏。安装目录尚未创建时，失败提示会指向临时日志。

没有可交互的终端或设置了 `PION_AGENT_NO_SETUP` 时，安装后可手动运行 `pion-agent setup`。向导中断后可以重新运行该命令，已安装的程序和已选语言会保留。

已有安装时再次运行同一条命令即升级，等同于 `pion-agent update --yes`，并会补上缺失的命令链接。上次安装中途失败、留下了检出但没有可用的虚拟环境时，再次运行会接着安装，不会走升级。`~/.pion-agent/src` 存在但不是 Git 检出时，脚本会报错退出。

可用的环境变量：

| 变量 | 作用 |
| --- | --- |
| `PION_AGENT_INSTALL_DIR` | 安装根目录，必须是绝对路径，默认 `~/.pion-agent`。`src` 与 `venv` 在其下。命令链接始终是 `~/.local/bin/pion-agent` |
| `PION_AGENT_REPO` | 首次克隆的仓库地址，只影响首次安装。升级始终从程序内置的仓库地址拉取 |
| `PION_AGENT_NO_SETUP` | 非空时安装后不进入 setup 引导 |
| `NO_COLOR` | 非空时关闭安装进度状态的颜色 |

例如：`curl -fsSL https://agent.pion.im/install.sh | PION_AGENT_NO_SETUP=1 bash`。

需要 `[voice]` 本地转写时，在安装后另行安装：

```sh
~/.pion-agent/venv/bin/python -m pip install -e "$HOME/.pion-agent/src[voice]"
```

飞书长连接所需的组件由 setup 在选择长连接时按需安装，也可以手动把上面命令里的 `[voice]` 换成 `[feishu]` 安装。

### 手动卸载

1. 对每个装过后台服务的 profile 先运行 `pion-agent --profile <名字> service uninstall`（默认 profile 省略 `--profile`），并停止仍在前台运行的网关。
2. 只卸载程序：删除 `~/.pion-agent/src`、`~/.pion-agent/venv` 和 `~/.local/bin/pion-agent`。
3. 默认 profile 的配置和数据（`config.yaml`、`.env`、日志、记忆、`profiles/` 等）也在 `~/.pion-agent` 里，与 `src`、`venv` 相邻。删除整个 `~/.pion-agent` 会同时删掉全部配置和数据，不可恢复。

### 从源码开发安装

在仓库目录使用 Python 3.11 或更高版本：

```sh
pip install -e .
pion-agent setup
```

### 设置向导

1. 选择 English 或中文。向导立即保存语言。重跑时，语言预选依次取已保存的值、`PION_AGENT_LANG`（`en` 或 `zh`）、系统 locale，最后回退到英文。一键安装会把安装语言传给向导作为预选。 CLI 帮助、后台服务提示和聊天中的内置提示也使用这一优先级。
2. 在服务商列表中选择「自定义（OpenAI 兼容）」，然后输入服务商名称、模型 API 地址和密钥。地址应包含服务要求的路径前缀，例如 `/v1`。
3. 从获取的模型列表中选择，或选「手动输入模型名」。列表不可用时，向导会直接询问模型名。交互终端可用方向键和关键词过滤，其他环境使用编号菜单。
4. 查看向导显示的上下文窗口及其来源。先取模型 API 的有效字段，再查内置表。两者都缺失时，向导才会要求确认，可保留已设置的窗口或默认的 128,000 token，也可输入新的正整数。
5. 向导发送简短问候来验证模型，然后用方向键选择 Pion IM（首次运行默认）、Telegram、飞书/Lark 或先不连接。重跑时按菜单顺序默认选中第一个已启用的聊天渠道。非 TTY 环境使用编号菜单。连接 Pion IM 时，打开确认链接，核对配对码并确认。启用渠道或 API 入口后，向导还会询问是否安装后台服务。

确认提示用 `[Y/n]` 或 `[y/N]` 标记默认选项，回车采用大写字母所示的答案。两种界面语言都接受 `y`、`yes`、`n`、`no`，忽略字母大小写。配置保存在主目录的 `config.yaml`，密钥保存在权限为 `0600` 的 `.env`。

启用渠道或 API 入口后，可由向导安装并启动后台服务，也可手动运行 `pion-agent run`。如果暂时跳过渠道并关闭 API 入口，可用 `pion-agent chat` 在本机对话，以后再运行 `pion-agent setup` 连接渠道。

## 在Pion IM中对话

```sh
pion-agent run
```

在Pion IM里给机器人发一条消息，取得用于批准聊天的配对码。回到主机终端，把下列命令中的 `<配对码>` 换成收到的值：

```sh
pion-agent pairing approve pion <配对码> --owner
```

再发一条消息即可开始对话。批准其他用户时省略 `--owner`，他们会成为受限用户，只获得聊天资格。主人身份由主机管理员指定，本机终端对话始终以主人身份运行。用 `pion-agent pairing list` 查看配对，用 `pion-agent owner list` 查看主人。按 Ctrl+C 停止网关。

## 在 Telegram 中对话

1. 在 [BotFather](https://core.telegram.org/bots/features#botfather) 创建机器人并取得 Token。
2. 运行 `pion-agent setup`，选择 `2. Telegram` 并输入 Token。向导会验证机器人身份并将 Token 保存到 `.env` 的 `TELEGRAM_BOT_TOKEN`。
3. 启动 `pion-agent run`，在 Telegram 私聊机器人取得配对码，然后在主机运行 `pion-agent pairing approve telegram <配对码> --owner`。

默认通过长轮询接收消息。Telegram 机器人默认开启群隐私模式，这时群里普通的 @ 消息不会投递给机器人，只能回复机器人发的消息，或使用 `/help@机器人用户名` 这类定向命令。要直接 @ 提问，在 BotFather 用 `/setprivacy` 关闭隐私模式，再把机器人移出群后重新拉进来。`pion-agent setup` 和 `pion-agent doctor` 会提示当前机器人是否开着隐私模式。网关仍按下文的群规则处理消息。

## 在飞书/Lark 中对话

1. 在飞书或 Lark 开放平台创建自建应用并开启机器人能力。订阅 `im.message.receive_v1`，添加 `card.action.trigger` 卡片回调，配置应用可用范围并发布。
2. 开通 `im:message.p2p_msg:readonly`（接收私聊）、`im:message.group_at_msg:readonly`（接收群 @）和 `im:message:send_as_bot`（发送消息）。收发图片和文件还需 `im:resource`。默认使用长连接接收事件和回调。参见 [飞书交互机器人指南](https://open.feishu.cn/document/uAjLw4CM/ukzMukzMukzM/feishu-cards/quick-start)。
3. 使用长连接时，一键安装的用户在引导中按提示安装组件即可；源码安装在仓库运行 `pip install -e '.[feishu]'`。然后在开放平台选择长连接。平台要求验证连接时，先启动网关，再保存订阅和回调设置。
4. 运行 `pion-agent setup`，选择「飞书/Lark」，再用方向键选择「飞书」或「Lark」。非 TTY 环境使用编号菜单，重跑时默认选中已保存的域名。随后填写 App ID 与 App Secret。凭据保存到 `.env` 的 `FEISHU_APP_ID` 与 `FEISHU_APP_SECRET`。
5. 启动 `pion-agent run`，私聊机器人取得配对码，然后在主机运行 `pion-agent pairing approve feishu <配对码> --owner`。

## Telegram 与飞书/Lark 配置

| 配置键 | 默认值与用途 |
| --- | --- |
| `channels.telegram.enabled`、`channels.feishu.enabled` | 默认 `false`。向导验证凭据后启用所选渠道。 |
| `channels.telegram.mode` | `poll`，也可用 `webhook`。 |
| `channels.telegram.api_base` | `https://api.telegram.org`，可指定自建 Bot API 服务。 |
| `channels.feishu.domain` | `feishu`，Lark 应用使用 `lark`。 |
| `channels.feishu.mode` | `ws`，也可用 `webhook`。仅长连接模式需要可选依赖。 |
| `channels.feishu.api_base` | 默认由 `domain` 决定。可指定自定义开放平台 API 地址。 |
| `channels.<渠道>.allow_users` | 直接批准的私聊用户 ID 列表。 |
| `channels.<渠道>.allow_groups` | 直接批准的群 ID 列表。 |

使用 Webhook 时，将对应渠道的 `mode` 改为 `webhook`。在 `channels.<渠道>.webhook` 下可设置 `host`、`port` 和 `path`。两个渠道默认监听 `127.0.0.1`，Telegram 使用端口 `8645` 和路径 `/telegram/webhook`，飞书使用端口 `8646` 和路径 `/feishu/webhook`。

- Telegram 还需设置 `channels.telegram.webhook.public_url`，该地址必须是平台可访问的 HTTPS 回调地址。在 `.env` 设置 `TELEGRAM_WEBHOOK_SECRET`，网关启动时会向 Telegram 注册回调。
- 飞书/Lark 在开放平台为事件订阅和卡片回调配置指向本机监听器的可达 HTTPS 地址。在 `.env` 填写 `FEISHU_VERIFICATION_TOKEN`。平台启用加密时，同时填写 `FEISHU_ENCRYPT_KEY`。使用代理时保留原始请求正文和签名请求头。

## 在群里对话

先把机器人加到群里，取得群配对码：飞书里 @ 机器人；Telegram 里发 `/help@机器人用户名`（隐私模式下普通 @ 收不到，见上文）。然后在主机上运行 `pion-agent pairing approve telegram <配对码>` 或 `pion-agent pairing approve feishu <配对码>`。获批后，任何成员都能向机器人提问：飞书里 @ 它；Telegram 里回复它的消息或使用定向命令，关闭隐私模式后也可以直接 @ 它。用 `pion-agent pairing list` 查看群 ID，用 `pion-agent pairing revoke <渠道> --group -- <群 ID>` 撤销批准。通过 `allow_groups` 放行的群需要从配置中移除并重启网关。

每个群有独立会话。每轮都按受限用户处理，包括主人在群里发的消息。普通群消息不会进入会话或触发回复。群会话无法读取或修改主人的记忆，也无法创建或修改技能。主人在两个渠道的私聊身份共享当前 profile 的记忆，各自保有独立的会话上下文。

可在 `config.yaml` 按渠道和群 ID 覆盖 `tools.restricted`。以下配置允许指定 Telegram 群维护任务清单：

```yaml
groups:
  "telegram:-1001234567890":
    toolsets: [web, todo]
```

群中所有成员都能触发已放开的工具，回复也对全群可见。启用 `terminal` 或 `file` 会赋予群成员主机操作能力。命中护栏的操作会发到主人的主对话审批，缺少主对话时会拒绝执行。

### 真机冒烟

为测试机器人配置独立 profile，先停止该 profile 的网关。使用对应平台的实际聊天 ID 运行：

```sh
.venv/bin/python scripts/smoke_telegram.py --profile test --chat 123456
.venv/bin/python scripts/smoke_feishu.py --profile test --chat oc_实际聊天ID
```

脚本检查机器人身份、文字发送、连续三次消息编辑、按钮点击和图片发送。按钮出现后，请在 60 秒内点击。脚本使用所选 profile 的收件方式，Webhook 模式须保证平台能访问回调。

## 全屏界面

在交互式终端运行 `pion-agent chat`。全屏界面始终以主人身份使用本机会话，与逐行模式共享历史。网关运行时，界面通过当前 profile 的 Unix 套接字连接网关，可查看渠道状态并收到护栏批准请求。连接中断后，界面会尝试重连。启动界面时若网关未运行，界面会在自己进程内运行 Agent，这时只有本机对话。管道、重定向等非终端环境，以及 `TERM=dumb`，会自动使用逐行模式。

全屏和逐行模式都优先使用配置中的 `terminal.cwd`。省略该项时，终端、文件和代码执行工具默认在启动 `pion-agent chat` 的目录工作。

| 按键 | 操作 |
| --- | --- |
| Enter | 提交当前消息 |
| Ctrl+J | 在输入中换行 |
| ↑ / ↓ | 浏览已提交的输入 |
| Esc | 主屏上中断当前回复，在面板中返回 |
| Ctrl+C | 回复中按一次中断，空闲时两秒内连按两次退出 |
| Ctrl+D | 退出 |
| F2 / F3 | 打开管理面板 / 历史会话 |
| Ctrl+K | 打开任务看板 |
| Tab、Enter、空格 | Tab 移动焦点，实时工具行获得焦点后按 Enter 或空格展开、折叠 |
| 方向键、Enter | 提问卡片获得焦点后，用方向键移动选择并按 Enter 确认 |

重开全屏界面或用 F3 切换历史会话时，工具调用只显示工具名、按实时规则截断的参数摘要和成功或失败标记。

`/help` 显示命令，`/exit` 退出；`/manage` 打开管理面板，可处理配对、主人身份、模型和工具集；`/sessions [关键词]` 打开历史会话，可搜索或切换。也可直接输入 `/pairing list`、`/owner list`、`/toolsets list` 及相应管理子命令。「模型」标签页还会显示图像与语音模型及自动语音设置。「扩展」标签页按行显示浏览器、插件与 MCP 服务器的状态，也可输入 `/plugins list`、`/mcp list` 或其他扩展管理子命令。

对话命令包括 `/start`、`/reset`（也可用 `/new`）、`/stop`、`/compress`、`/model`。用 `/model` 查看当前与可选模型，用 `/model 服务商/模型` 切换。

## 本机逐行对话

```sh
pion-agent chat --plain
```

每输入一行并回车，就发送一条消息。用 `/reset` 或 `/new` 开始新会话，用 `/help` 查看命令。

各渠道的对话消息以 `/` 开头、后接由字母、数字、下划线或连字符组成的名字，且名字后是消息结尾或空白时，按斜杠命令处理。未登记的命令会直接收到提示，请用 `/help` 查看可用命令。`/usr/bin/python 是什么` 和 `/ 之后怎么写` 按普通消息处理。Telegram 群仍支持用 `/命令@机器人用户名` 寻址。

## OpenAI 兼容入口

入口缺省关闭。可在 `pion-agent setup` 里选择启用并填写端口，或在当前 profile 的 `config.yaml` 中设置：

```yaml
channels:
  api:
    enabled: true
    host: 127.0.0.1
    port: 8642
    model_name: pion-agent
    tool_progress: true
```

上例使用缺省监听地址、端口和对外模型名。修改后启动或重启 `pion-agent run`。用 `pion-agent api-keys create 客户端` 创建访问密钥，缺省授予受限权限，只有指定 `--owner` 才会授予主人权限。密钥以 `bak_` 开头，创建时显示一次，磁盘仅保存摘要。把密钥保存在客户端配置或环境变量 `PION_AGENT_API_KEY` 中。

```sh
curl http://127.0.0.1:8642/v1/chat/completions \
  -H "Authorization: Bearer $PION_AGENT_API_KEY" \
  -H 'Content-Type: application/json' \
  -H 'X-Pion-Session: my-chat' \
  -d '{"model":"pion-agent","messages":[{"role":"user","content":"你好"}]}'
```

```python
import os

from openai import OpenAI

with OpenAI(base_url="http://127.0.0.1:8642/v1", api_key=os.environ["PION_AGENT_API_KEY"]) as client:
    print([model.id for model in client.models.list().data])
    reply = client.chat.completions.create(
        model="pion-agent",
        messages=[{"role": "user", "content": "再说一句"}],
        extra_headers={"X-Pion-Session": "my-chat"},
    )
    print(reply.choices[0].message.content)
```

`X-Pion-Session` 允许 1 至 64 个 ASCII 字母、数字、点、下划线或连字符。复用同一访问密钥和会话头即可续聊。省略时，入口根据 system 消息与第一条 user 消息推导标识，并在响应头回传。每次请求只将最后一条 user 消息交给 Agent，已有历史由网关维护。

- 提供 `GET /v1/models` 和 `POST /v1/chat/completions`，后者支持 `stream: true`。所有请求都需要 Bearer 密钥。入口忽略请求里的 `model`，使用网关当前的对话模型。
- 工具由 Agent 执行。流式响应默认在文字中插入工具进度，可用 `channels.api.tool_progress` 关闭。请求里声明的客户端工具不会被使用，见下文“自带工具的客户端”。
- 人设来自 `SOUL.md`。客户端的 system 消息不注入人设。图片只接受 `data:image/...;base64,...` 内联数据。
- 当前提供上述两个端点，未实现 `/v1/responses`、CORS 和 TLS。入口不提供提问按钮，护栏批准发给主对话和可接收的控制台，无处投递时按拒绝处理。入口会话无法使用 `clarify`。
- 监听非回环地址会使其他主机能够访问入口，HTTP 会明文传输访问密钥和对话。需要远程访问时，应限制网络访问并使用提供 TLS 的代理。主人密钥可触发主机上的操作。

### 从其他主机访问

缺省只有本机能连接。要让其他主机访问，把监听地址改成主机的内网地址，或用 `0.0.0.0` 监听全部网卡，然后重启网关：

```yaml
channels:
  api:
    enabled: true
    host: 0.0.0.0
    port: 8642
```

客户端的基地址写 `http://<主机地址>:8642/v1`，密钥仍是必需的。`pion-agent doctor` 会显示监听配置和密钥数量，并对非回环地址给出警告。

### 受限密钥与主人密钥

| | 受限密钥（缺省） | 主人密钥（`--owner`） |
| --- | --- | --- |
| 终端、文件等主机工具 | 没有 | 有，在网关主机上以网关进程的系统用户执行 |
| 记忆等主人工具 | 没有 | 有 |

已有密钥的身份不能修改。需要主人权限时新建一个，把客户端换成新密钥，确认可用后按需吊销旧密钥；新建和吊销都即时生效，不需要重启网关：

```sh
pion-agent api-keys create 客户端主人 --owner
pion-agent api-keys list
pion-agent api-keys revoke <旧密钥 ID>
```

**主人密钥加对外监听的风险**：持有者可以让 Agent 在主机上执行命令。网关以 root 运行时就是 root 权限。HTTP 明文传输，同一链路上的人可以截获密钥。用防火墙或安全组把来源限制到需要的地址，或只监听回环地址并经 SSH 隧道（`ssh -L 8642:127.0.0.1:8642 <主机>`）或 TLS 代理访问。

### 护栏批准与长时间运行

经入口的请求无法在客户端里批准。命中护栏时：

- 有主对话或已连接的 `pion-agent tui` 时，批准请求发到那里，请求保持等待；超过 `approvals.timeout_seconds`（缺省 300 秒）按拒绝处理。
- 两者都没有时立即拒绝，不会挂起。工具结果仍写作“被主人拒绝”，实际是无处投递，`approvals.log` 记为 `undeliverable`。

拒绝后回复照常返回。工具运行或等待批准期间，流式响应每 15 秒发一行 SSE 注释保活，客户端的空闲超时不会因此断开连接；非流式请求没有这种保活。

### 自带工具的客户端

编码助手一类客户端会在请求里声明自己的工具。入口接受这些声明（`tools`、`functions`），对话可以正常进行，但**不会使用它们**：响应里没有 `tool_calls`，客户端本机的读写文件、执行命令等工具不会被调用。

- 用到的工具都是 Agent 在网关主机上的工具，看到的是网关主机的文件，不是客户端电脑的文件。
- 受限密钥没有终端和文件工具。主人密钥让命令在网关主机上执行。
- 客户端的 system 消息（包括项目说明）不会交给模型。
- 会话历史以网关保存的为准。客户端压缩、编辑或回退自己的历史不会改变网关里的会话；需要重新开始时发送 `/reset`。
- 如果客户端可以关闭工具声明，建议关闭，避免误以为它们在生效。
- `tool_choice` 或 `function_call` 要求必须调用某个工具时返回 400。

运行中的入口可用以下命令检查非流式和流式对话：

```sh
.venv/bin/python scripts/smoke_api.py --base-url http://127.0.0.1:8642/v1 \
  --api-key "$PION_AGENT_API_KEY" --session smoke
```

## 管理命令与生效时间

| 命令 | 用途 |
| --- | --- |
| `pion-agent model set <服务商> <模型>` | 切换对话模型 |
| `pion-agent toolsets list` | 查看主人与受限用户的工具集 |
| `pion-agent toolsets enable <名字>` / `disable <名字>` | 启停工具集，加 `--restricted` 用于受限用户 |
| `pion-agent pairing list` / `owner list` | 查看配对与主人 |
| `pion-agent api-keys create <名字>` / `list` / `revoke <ID>` | 创建、列出、吊销入口访问密钥 |
| `pion-agent cron list` / `show <ID>` | 查看定时任务及运行记录 |
| `pion-agent kanban list` / `show <ID>` / `create <标题>` | 查看或创建看板任务 |
| `pion-agent plugins list` / `info <名字>` / `enable <名字>` / `disable <名字>` | 查看、启用或停用插件，启停需重启 |
| `pion-agent mcp list` / `add` / `test <名字>` / `enable <名字>` / `disable <名字>` / `remove <名字>` | 配置或检查 MCP 服务器 |
| `pion-agent skills search` / `install` / `update` / `remove` / `list` / `sources` | 搜索、安装、更新、删除和查看技能，管理技能源 |
| `pion-agent profile list` / `create` / `clone` / `show` / `delete` | 查看和管理独立的 profile |
| `pion-agent update` / `update --check` / `update --rollback` | 应用、检查或回退 Git 安装的程序更新 |
| `pion-agent --profile <名字> service install\|uninstall\|status\|start\|stop\|restart` | 管理指定 profile 的用户级后台服务 |
| `pion-agent doctor [--check-update] [--rebuild-search-index]` | 诊断配置、运行状态和会话全文索引 |

模型和工具集命令保存配置后会通知运行中的网关，成功后对后续轮次生效。热加载失败时，CLI 给出原因，网关维持原运行配置，磁盘上保留已保存的配置。配对、主人身份与密钥吊销即时生效。渠道配置、入口启用状态和监听端口的修改需重启网关。

## 多 profile

缺省主目录为 `~/.pion-agent/`，可用环境变量 `PION_AGENT_HOME` 指定根目录。命名 profile 使用该根目录下的 `profiles/<名字>/`，分别保存配置、密钥、身份和会话。每个 profile 可运行一个网关。

```sh
pion-agent --profile work setup
pion-agent --profile work run
```

也可设定 `PION_AGENT_PROFILE=work`。批准配对、查看主人和运行诊断时使用同一个 profile。

## Webhook 模式

Pion IM缺省使用长轮询。改用 Webhook 时，在对应 profile 的 `config.yaml` 设置：

```yaml
channels:
  pion:
    enabled: true
    mode: webhook
    webhook:
      host: 127.0.0.1
      port: 8644
      path: /pion/webhook
```

在该 profile 的 `.env` 设置 `PION_WEBHOOK_SECRET`，使其与Pion IM端的签名密钥一致。启动网关，在Pion IM端配置指向该路径的可达 HTTPS 地址。使用反向代理时，将请求转发到上述本机监听地址，并保留原请求正文和签名请求头。

验签优先使用 `X-Pion-Timestamp` 和 `X-Pion-Signature`。只要收到其中一个新头，就要求两个新头齐全且验签通过。两个新头都缺少时，过渡期仍接受 `X-Beacon-Timestamp` 和 `X-Beacon-Signature`。URL 探测也使用这套规则。

## 排查

运行 `pion-agent doctor`，查看主目录、配置、模型连通性、启用的渠道、主人状态、工具可用性、护栏模式、OpenAI 兼容入口配置、定时任务、插件加载与钩子故障、MCP 连通性和网关运行状态。
诊断也显示技能市场安装数量、各 profile 的运行状态和重复监听端口、当前 profile 的后台服务状态及程序版本。加 `--check-update` 检查可用的程序更新。

普通 `pion-agent doctor` 通过只读快照检查全文索引，会话写入可继续进行。运行 `pion-agent doctor --rebuild-search-index` 可从当前 profile 的原始消息重建全文索引。重建在单个事务中完成，保留原始消息，期间会占用会话数据库的写锁，并发写入可能等待或超时。重建中断后可重新运行同一命令。

如果所有对外渠道（含 OpenAI 兼容入口）均启动失败，`pion-agent run` 会以非零状态退出并提示运行 `pion-agent doctor`。如果部分渠道启动成功，网关会继续运行并另行列出失败的渠道及原因。

| Pion IM错误码 | 处理方法 |
| --- | --- |
| `INVALID_TOKEN` | 停止网关，运行 `pion-agent setup` 重新配对，再启动网关。 |
| `POLL_PREEMPTED` | 停止正在使用同一把 Bot Key 轮询的另一个进程。 |
| `WEBHOOK_ACTIVE` | 把 `channels.pion.mode` 改成 `webhook` 并配置签名密钥，或在Pion IM端取消 Webhook 后使用轮询。 |

## 工具与权限

主人默认可用所有已就绪的工具集。配对获批的受限用户默认只能使用 `web`。Agent 每轮按发送者身份选定权限。本机逐行对话始终以主人身份运行。

| 工具集 | 用途 |
| --- | --- |
| `terminal` | 执行终端命令，查看、等待或停止后台进程。 |
| `file` | 读取、写入、修改和搜索本机文件。 |
| `web` | 提取网页正文，通过已配置的搜索服务检索网页。 |
| `browser` | 用本机 Chromium 浏览网页、操作表单和截图。 |
| `image` | 用已配置的 Images 模型生成图片并发回对话。 |
| `tts` | 用已配置的 Audio speech 模型合成语音并发回对话。 |
| `todo` | 管理当前会话的任务清单。 |
| `clarify` | 向对话中的人提问，等待选择或文字回复。 |
| `vision` | 使用声明支持视觉的辅助模型或对话模型分析图片。 |
| `messaging` | 在当前对话中发送文字、图片或文件。 |
| `cron` | 通过 `cronjob` 管理定时任务。 |
| `delegation` | 通过 `delegate_task` 并行委派子任务。 |
| `code_execution` | 通过 `execute_code` 在 Python 脚本中组合工具调用。 |
| `plugin:<名字>` | 对应插件登记的工具。 |
| `mcp:<名字>` | 对应 MCP 服务器登记的工具。 |

受限用户和群缺省都无法使用 `cron`、`delegation` 和 `code_execution`。

在对应 profile 的 `config.yaml` 设置受限用户的工具集。例如，在网页工具之外允许维护任务清单：

```yaml
tools:
  restricted: [web, todo]
```

用空列表 `[]` 禁用受限用户的所有工具。给受限用户加入 `terminal` 或 `file` 会授予主机操作权限。可用 `tools.owner` 指定主人启用的工具集。插件和 MCP 工具集默认对受限用户及群关闭。可把 `plugin:<名字>` 或 `mcp:<名字>` 写进 `tools.restricted` 或 `groups."<渠道>:<群 ID>".toolsets` 显式授权。脚本的工具回调接口不开放这两类工具集。

## 危险操作的批准

终端命令命中护栏规则时，Agent 先展示具体操作和原因，由主人批准。在聊天渠道中点击按钮，在本机逐行对话中输入选项编号。

| 选项 | 效果 |
| --- | --- |
| 允许一次 | 只批准当前请求中展示的操作。 |
| 本次会话都允许 | 此会话中再次命中同一条规则时直接放行。 |
| 始终允许 | 将该规则的标识保存到配置中。 |
| 拒绝 | 停止执行该操作。未在时限内回答也按拒绝处理。 |

受限用户获准使用相关工具后，触发的批准请求会发到主人的主对话，只提供“允许一次”和“拒绝”。缺省使用已记录的主人私聊，也可通过 `home_chat.channel` 和 `home_chat.chat_id` 设置主对话。只有主人能批准。

```yaml
approvals:
  mode: "on"
  timeout_seconds: 300
  always_allow: []
```

`mode` 控制普通护栏规则，设为 `"off"` 可关闭这些规则。`timeout_seconds` 是等待批准的秒数。`always_allow` 保存始终放行的规则标识。

文件工具拒绝访问主目录及 profile 的 `.env`。护栏对涉及 `.env`、`config.yaml` 和 `pairing/` 的配置或身份修改保留单次审批，普通放行设置不适用。文件工具对修改 `approvals.log` 也要求单次审批。审批记录写入当前 profile 的 `approvals.log`。

## 网页搜索

搜索支持 SearXNG 和 Brave Search。选择一种服务写入 `config.yaml`。使用 SearXNG 时，填写允许 JSON 搜索结果的实例地址：

```yaml
web:
  search:
    provider: searxng
    base_url: "https://search.example.com"
```

使用 Brave Search 时，在当前 profile 的 `.env` 中设置 `BRAVE_SEARCH_API_KEY`，并配置：

```yaml
web:
  search:
    provider: brave
    api_key_env: BRAVE_SEARCH_API_KEY
```

Brave Search 默认请求 `https://api.search.brave.com/res/v1/web/search`。可通过 `web.search.base_url` 指定服务地址，程序会保留路径前缀并追加 `/res/v1/web/search`。SearXNG 同样在服务地址后追加 `/search`。服务地址须为带主机名的 HTTP 或 HTTPS 地址，且不得包含认证信息、查询参数或片段。`api_key_env` 仅用于 Brave，密钥通过请求头发送给选定的搜索地址。两种搜索服务均可配置私有地址。

网页提取独立于搜索配置。为防止对话借主机访问本地服务、内网或云实例的元数据接口，网页抓取默认拒绝非公网地址，并检查 DNS 解析结果和每次跳转的目标。确需访问内网时，可设置 `web.allow_private_hosts: true`。该设置也会放开受限用户的网页抓取范围。

## 浏览器、图像与语音配置速查

| 配置键 | 缺省值与用途 |
| --- | --- |
| `browser.headless`、`browser.executable_path` | 缺省无界面运行，由 Playwright 选择本机 Chromium。 |
| `browser.idle_timeout`、`browser.navigation_timeout` | 空闲回收 600 秒，导航超时 30 秒。 |
| `browser.max_contexts`、`browser.persist_login` | 最多 3 个上下文，缺省不保存登录状态。 |
| `models.image`、`models.transcription`、`models.speech` | 缺省未配置，可分别用 `pion-agent model use <用途> <服务商> <模型>` 设置。 |
| `image.size`、`image.timeout` | 图像尺寸 `1024x1024`，超时 180 秒。 |
| `voice.speech_voice`、`voice.speech_format` | 音色 `alloy`，格式 `mp3`。Telegram 和飞书的语音条使用 `opus`。 |
| `voice.auto_reply`、`voice.max_speech_chars` | 自动附带语音缺省关闭，合成文字长度上限 4000 字符。 |
| `voice.language`、`voice.timeout` | 缺省不指定转写语言，语音请求超时 120 秒。 |

配置转写模型后，收到的语音会先转写，再交给对话模型。安装浏览器和操作限制见 [本机浏览器](docs/browser.md)。模型配置例子、音频格式与自动语音见 [图像与语音](docs/media.md)。

## 收发文件

在Pion IM对话中上传图片或文件即可交给 Agent。收到的附件保存在当前 profile 的 `inbox/`，单个附件的默认上限为 20 MiB，可通过 `media.max_inbound_bytes` 调整。对话模型声明支持视觉时会直接收到图片内容，否则 Agent 会收到本地路径。

可以请 Agent 生成报告后将文件发回，或请它发送指定路径的文件。Agent 通过 `send_message` 将图片或普通文件发到当前对话，可附带文字说明。Pion IM不支持某类文件时，会发文字提示并附文件名。本机逐行对话会显示文件路径。

## 记忆、技能与会话历史

### 记忆

主人的记忆保存在当前主目录的 `memories/MEMORY.md` 和 `memories/USER.md`。前者记录环境、约定和经验，后者记录主人的信息和偏好。默认上限分别是 2200 和 1375 个字符。可以请 Agent 记住长期有用的信息，也可以用文本编辑器直接修改这两个 UTF-8 文件，条目之间用单独一行的 `§` 分隔。文件超限时仍可读取已有条目，新增前请先整理。

启用 `memory` 工具集时，记忆在主人创建会话时进入系统提示。工具写入或手工编辑后，使用 `/reset` 开始新会话即可加载更新。受限用户的系统提示没有主人的记忆，也无法调用 `memory`。

### 技能

将技能放在当前主目录的 `skills/<名字>/SKILL.md`。例如 `skills/weekly-report/SKILL.md`：

```markdown
---
name: weekly-report
description: 汇总本周进展并准备下周计划
---
先按项目列出已完成事项，再列出下周计划与待解决的问题。
```

YAML 头必须包含 `name` 和 `description`，正文写操作步骤。可选条件包括 `platforms`（平台）、`required_environment_variables` 或 `prerequisites.env_vars`（环境变量）、`prerequisites.commands`（命令）以及 `requires_toolsets`（工具集）。`pion-agent skills list` 无需模型配置，可查看技能、缺失条件和无法加载的目录。

建议目录名与 `name` 一致。两者不一致时，扫描器按 YAML 的 `name` 加载，`skills list` 会显示警告。列表按当前配置检查主人本机私聊的工具集权限和可用性。已配置并启用的 MCP 服务器还需要网关连接后才可提供工具。详见[技能市场](docs/skills.md)。

主人可以请 Agent 把一套可重复的操作保存为技能，例如“把刚才编写周报的步骤保存为 weekly-report 技能”。Agent 可以用 `skill_view` 读取正文。新会话的系统提示只加载技能的名字和描述，编辑技能后可用 `/reset` 刷新索引。

### 会话搜索

启用 `session_search` 工具集后，可以让 Agent 按关键词查找以前的会话。主人可以搜索主人身份的历史会话。受限用户只能搜索当前对话中以受限身份留下的历史会话。会话搜索需要带 FTS5 `trigram` 分词支持的 SQLite 3.34 或以上版本。

### 上下文压缩

估算的上下文达到对话模型窗口的配置阈值后，Agent 会用摘要接续对话，保留系统提示和最近的消息。模型报告上下文超限时也可触发压缩并重试。原始消息保存在 `state.db`，摘要作为带版本的检查点另存。可用 `/compress` 手动压缩当前会话。配置了辅助模型时由它生成摘要，否则使用对话模型。

| 配置键 | 默认值 | 用途 |
| --- | --- | --- |
| `memory.memory_char_limit` | `2200` | `MEMORY.md` 的字符上限 |
| `memory.user_char_limit` | `1375` | `USER.md` 的字符上限 |
| `compression.enabled` | `true` | 启用上下文压缩 |
| `compression.threshold` | `0.75` | 自动压缩阈值占窗口的比例（0.30–0.95） |
| `compression.tail_ratio` | `0.2` | 压缩后保留的近期消息预算占窗口的比例（0.05–0.50） |
| `providers.<服务商>.models.<模型>.context_window` | `128000` | 对话模型的窗口大小（token） |
| `models.auxiliary` | 未配置 | 辅助模型的 `provider` 和 `model` |

主人默认可用 `memory`、`skills` 和 `session_search` 工具集，可在 `tools.owner` 中调整。受限用户如需查看技能或搜索自己的会话，需在 `tools.restricted` 中启用相应工具集。创建和修改技能始终仅限主人。

## 定时任务

在私聊里可以对 Agent 说「每天上午 9 点生成一份待办摘要，发到这个对话」，由 Agent 使用 `cronjob` 创建任务。任务保存提示词，可选附加技能，每次运行使用新会话。

| 时间写法 | 例子 | 含义 |
| --- | --- | --- |
| 一次性延时 | `30m` | 30 分钟后执行一次，单位可用 `m`、`h`、`d`。 |
| 一次性时间点 | `2030-01-02T09:00:00+08:00` | 在指定的 ISO 8601 时间执行一次。省略偏移时用配置的时区。 |
| 固定间隔 | `every 2h` | 每隔 2 小时执行，首次在一个间隔之后。 |
| 五段 cron 表达式 | `0 9 * * *` | 按分钟、小时、日、月、星期解释。这个例子每天 09:00 执行。 |

命令行示例

```sh
pion-agent cron add --schedule '0 9 * * *' --prompt '生成待办摘要' --name '每日待办'
pion-agent cron add --schedule '30m' --prompt '检查待办' --deliver none
pion-agent cron list                 # 加 --all 可包括已完成的任务
pion-agent cron show <ID>            # 显示详情及最近 10 条运行记录
pion-agent cron pause <ID>
pion-agent cron resume <ID>
pion-agent cron remove <ID>
pion-agent cron run <ID>             # 标记立即运行，启用的任务在下一节拍执行
```

`cron add` 必填 `--schedule` 和 `--prompt`，可选 `--name`、可重复的 `--skill <名字>` 和 `--deliver <目标>`。目标格式为 `channel:dm:CHAT_ID` 或 `channel:group:CHAT_ID`，其中 `channel` 是已启用的 `pion`、`telegram` 或 `feishu`。例如，`--deliver telegram:dm:123456`。命令行创建的任务缺省投递到主对话，没有主对话时只记录结果。聊天中创建的任务缺省发回原对话，本机对话则使用主对话，没有主对话时只记录结果。主人也可以显式指定主对话。

用 `--deliver none` 或 `cronjob` 的 `deliver: "none"` 可显式创建不投递的任务。结果只记入运行记录。`pion-agent cron show <ID>` 显示最近 10 条运行记录，以及最近一次有会话的运行的回复正文。运行说明和回复正文会按[密钥遮蔽规则](docs/config.md#密钥)遮蔽敏感内容，过长的正文会截断。

投递的结果以 `【定时任务：任务名】` 开头。最终回复仅为 `[SILENT]` 时静默记录，批准失败仍会报告。原目标不可用或发送失败时尝试投递到主对话并说明原因。两处都无法送达时保留运行记录。

任务只在 `pion-agent run` 的网关进程运行。错过多次时只补最近一次，运行记录标明补跑。任务尚未跑完又到点时，该次跳过并记录。调度器在运行前重新核对身份，创建者降为受限用户后按受限权限运行，失去访问资格或创建群被撤销批准时自动暂停并通知主对话。定时轮不可使用 `cronjob` 或 `clarify`。

定时轮触发护栏时，批准卡片发到可用的投递目标。任务投递到群或按受限用户权限运行时，卡片也发到主对话。不投递的任务有主对话时也会把批准卡片发到主对话。已连接并可接收提问的本地控制台同样能处理批准。只有主人可以选择“允许一次”或“拒绝”。无法送达时拒绝操作并写入运行记录。无人回答时按 `approvals.timeout_seconds` 等待，缺省 300 秒，超时拒绝并写入运行记录。

在 `config.yaml` 中可设置以下选项

| 配置键 | 缺省值 | 用途 |
| --- | --- | --- |
| `timezone` | 系统本地时区 | 使用 IANA 时区名，例如 `Asia/Shanghai`。 |
| `cron.enabled` | `true` | 启用网关调度器。 |
| `cron.tick_seconds` | `30` | 调度节拍的间隔秒数。 |
| `cron.stagger_seconds` | `0` | 重复任务的最大错峰秒数，设为正整数开启，适用于固定间隔和 cron 表达式。 |
| `cron.max_parallel` | `3` | 同时运行的任务上限。 |
| `cron.max_jobs` | `200` | 未完成的任务总数上限。 |

启用后，调度器按任务 ID 和名义时间槽计算可在重启后复现的延迟。延迟最多为两个调度节拍，并且必须短于本次与下次名义时间槽之间的实际间隔。例如，每分钟任务最多延迟 59 秒，而每天运行的任务可使用完整的两个调度节拍。任务在延迟到期后的扫描节拍领取，下一次运行时间和运行记录仍使用名义时间槽。单次任务和手动触发可在正常扫描节拍领取。

## 子代理委派

`delegate_task` 可接收一项任务，或接收最多 10 项并行任务。每项在新会话中执行，只把状态、耗时和最终总结交回父轮。子代理的工具调用与中间消息留在各自的会话中。父轮收到 `/stop` 时会一并停止子代理。

子代理只能使用父轮有权使用的工具集，显式指定工具集可以进一步缩小范围。子轮无法委派、管理定时任务、修改记忆、发送消息或用 `clarify` 提问。子代理命中的终端护栏仍需主人批准。

| 配置键 | 缺省值 | 用途 |
| --- | --- | --- |
| `delegation.max_concurrent` | `3` | 同时运行的子代理上限。 |
| `delegation.timeout` | `900` | 每项子任务的运行时限（秒）。 |
| `delegation.max_iterations` | `50` | 每项子任务的对话循环迭代上限。 |

## 代码执行

`execute_code` 接收 `code` 参数，在本机子进程执行 Python，将多次工具调用和中间处理压成一次模型工具调用。脚本从 `pion_tools` 导入函数，使用关键字参数调用工具，再把摘要打印到标准输出。

```python
from pion_tools import terminal

first = terminal(command="printf 春季")
second = terminal(command="printf 秋季")
print(first["output"] + "与" + second["output"])
```

脚本只能回调本轮可用的 `terminal`、`file`、`web` 工具集中的工具，通过临时 Unix 套接字调用。通过终端工具发出的命令仍经过护栏。**这不是安全隔离**。Python 脚本以 pion-agent 进程的用户权限在专用主机上运行。

| 配置键 | 缺省值 | 用途 |
| --- | --- | --- |
| `code_execution.timeout` | `300` | 脚本运行时限（秒），等待工具响应期间暂停计时。 |
| `code_execution.max_tool_calls` | `50` | 每次脚本允许的工具调用数。 |
| `code_execution.max_output_chars` | `50000` | 脚本的标准输出字符上限，超出时截断。 |

## 插件

插件可以登记工具、钩子、斜杠命令和渠道。清单、启用方法与移植对照见 [插件参考](docs/plugins.md)。

## MCP

通过 MCP 接入本机 stdio 或远程 HTTP 服务器的工具。配置与命令见 [MCP 参考](docs/mcp.md)。

## 从其他 Agent 框架的插件移植

按 pion-agent 的接口重新声明和登记扩展能力。详见 [插件移植对照表](docs/plugins.md#从其他-agent-框架的插件移植)。

## 在它上面做自己的 Agent

从 [自定义 Agent 教程](docs/tutorial.md) 开始。

**人设与技能**。修改 `SOUL.md` 定义人设，在 `skills/` 增加任务步骤，无需写代码。从 [人设与技能示例](examples/persona/) 开始，技能的安装和管理见 [技能市场](docs/skills.md)。

**MCP**。为 Agent 接入已有服务器提供的工具，无需改写 pion-agent 的代码。从 [MCP 接入示例](examples/mcp/) 开始，查阅 [MCP 参考](docs/mcp.md)。

**插件**。用 Python 编写工具、钩子、斜杠命令或渠道。从 [hello 插件](examples/plugins/hello/) 或 [本机渠道示例](examples/plugins/room/) 开始，查阅 [插件参考](docs/plugins.md)、[工具接口](docs/tools.md) 和 [渠道接口](docs/channels.md)。

**改内核**。分叉仓库并修改 Python 代码，调整网关或对话流程。可先用 [hello 插件示例](examples/plugins/hello/) 跑通工具调用，随后查阅 [架构](docs/architecture.md)、[配置参考](docs/config.md) 和 [改内核指南](docs/contributing.md)。

## 文档

从 [文档索引](docs/README.md) 查找使用、扩展和参考资料，或直接浏览 [示例索引](examples/README.md)。

## 许可证

以 [MIT 许可证](LICENSE) 发布：可以自由使用、修改和再分发，包括用于闭源和商业产品，只需保留版权声明。
