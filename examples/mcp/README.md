# 接入 MCP 服务器

## 用自带的笔记服务器

在仓库根目录运行。先在 pion-agent 所用的 Python 环境里安装 MCP 可选依赖（`pip install -e '.[mcp]'`），并确保当前环境的 `python` 和 `pion-agent` 都可在命令行调用。准备一个自己控制的目录来存笔记。

```sh
mkdir -p "$HOME/mcp-notes"
pion-agent mcp add notes --command "$(command -v python)" \
  --arg "$PWD/examples/mcp/notes_server.py" --arg "$HOME/mcp-notes"
pion-agent mcp test notes
```

检查输出应包含 `mcp__notes__add_note` 和 `mcp__notes__list_notes`。配置好模型后，从 `pion-agent chat` 打开本地对话，对 Agent 说“记一条笔记：买牛奶”，再请它列出笔记。也可启动 `pion-agent run`，通过已配置的渠道以主人身份试用。

笔记保存在所选目录的 `notes.txt` 中，写入时文件权限设为 `0600`。用 `pion-agent mcp list` 查看登记，用 `pion-agent mcp remove notes` 卸下示例。移除登记后，笔记文件仍留在原目录。

## 第三方 stdio 服务器

准备一个能通过标准输入和输出提供 MCP 的程序。下面用 Node.js 和可执行的 `npx` 启动文件系统服务器。把路径换成要授权给服务器的目录。

```sh
mkdir -p "$HOME/mcp-shared"
pion-agent mcp add files --command npx \
  --arg=-y --arg=@modelcontextprotocol/server-filesystem --arg="$HOME/mcp-shared"
pion-agent mcp test files
```

每个参数各用一个 `--arg`。以连字符开头的参数用 `--arg=值`。需要传密钥的本机服务器可用 `--env 'API_TOKEN=${LOCAL_MCP_TOKEN}'`，并在当前主目录的 `.env` 中定义 `LOCAL_MCP_TOKEN`。

## 远程服务器

准备服务地址和静态访问令牌。把 `REMOTE_MCP_TOKEN=实际令牌` 写入当前主目录的 `.env`。缺省主目录是 `~/.pion-agent/`。

```sh
pion-agent mcp add remote --url https://mcp.example.com/mcp \
  --header 'Authorization=Bearer ${REMOTE_MCP_TOKEN}'
pion-agent mcp test remote
```

把示例 URL 换成服务的实际地址。默认使用流式 HTTP。服务器若提供旧式 SSE 入口，指定该入口的地址并加 `--transport sse`。引号让 `${REMOTE_MCP_TOKEN}` 原样写进配置，由 pion-agent 连接时展开。

## 只放行部分工具

在当前主目录的 `config.yaml` 中，找到 `mcp_servers.notes`，保留已有的 `command` 和 `args`，在同一层加入下列配置。

```yaml
tools:
  include: [list_notes]
```

`include` 填服务器提供的原工具名。再次运行 `pion-agent mcp test notes`，检查输出中只登记 `mcp__notes__list_notes`。重新启动正在使用这个服务器的网关或本地对话以应用文件改动。

`mcp test` 连接一次，显示原工具名、登记后的名字和说明首行，然后断开。`mcp list` 显示配置，网关运行时也会显示服务器状态。第三方服务器及远程地址需换成读者自己的环境，示例中的第三方服务和远程服务未在真实环境验证。

更多配置见 [MCP 参考](../../docs/mcp.md)。
