# MCP

在仓库根目录用 `pip install -e '.[mcp]'` 安装 MCP 可选依赖。[接入示例](../examples/mcp/) 演示本机 stdio 和远程 HTTP。

```yaml
mcp_servers:
  files:
    command: /path/to/mcp-files
    args: ["/data/shared"]
    env: {API_TOKEN: "${FILES_TOKEN}"}
    connect_timeout: 60
    timeout: 120
    enabled: true
    tools:
      include: [read_file, list_directory]
      exclude: [write_file]
  remote:
    url: https://mcp.example.com/mcp
    transport: http
    headers: {Authorization: "Bearer ${REMOTE_MCP_TOKEN}"}
```

| 配置键 | 用法 |
| --- | --- |
| 服务器名 | 匹配 `[A-Za-z][A-Za-z0-9_-]{0,31}`。 |
| `command`、`args`、`env` | 本机程序、参数列表和环境变量。传输方式为 `stdio`。子进程继承按终端规则过滤后的环境，再叠加此处的 `env`。 |
| `url`、`transport`、`headers` | HTTP 或 HTTPS 地址、传输方式、静态请求头。默认 `http`（流式 HTTP），旧式 SSE 服务指定 `sse`。每台服务器在 `command` 和 `url` 中选一项。 |
| `connect_timeout`、`timeout` | 握手及列工具、单次工具调用的时限（秒），默认 60 和 120。 |
| `enabled` | 是否连接，默认 `true`。 |
| `tools.include`、`tools.exclude` | 按原工具名精确匹配。省略 `include` 时允许全部，空列表允许零项，`exclude` 优先。 |

`env` 和 `headers` 的值可用 `${变量名}` 引用当前主目录 `.env` 中的值，进程环境里的同名变量有优先权。被引用的变量只经 `env` 或 `headers` 交给对应的服务器：Agent 的终端命令、代码执行和其他 MCP 服务器的子进程环境里都不带这些变量。命令行示例见下方，单引号保留占位符供 pion-agent 展开。

```sh
pion-agent mcp add files --command /path/to/mcp-files --arg /data/shared \
  --env 'API_TOKEN=${FILES_TOKEN}'
pion-agent mcp add remote --url https://mcp.example.com/mcp --transport http \
  --header 'Authorization=Bearer ${REMOTE_MCP_TOKEN}'
pion-agent mcp list
pion-agent mcp test files
pion-agent mcp disable files
pion-agent mcp enable files
pion-agent mcp remove files
```

`--arg`、`--env`、`--header` 可重复。以连字符开头的参数用 `--arg=值`。增删和启停命令保存配置并通知正在运行的网关重载。连接在后台建立，失败或断线会自动重试，其他服务器可继续使用。每轮对话在组装工具列表前，会等待已启用服务器的首次连接结果（成功或失败），总共最多 10 秒，且对每台服务器最多等到其 `connect_timeout`。重试和重连在后台继续。超时只记日志，本轮会使用当时已登记的工具。用 `mcp list` 或管理面板查看网关状态，用 `mcp test <名字>` 单次检查连接并显示原工具名、网关按当前配置使用的登记名和说明首行。探测已停用的服务器时，显示它启用后会得到的登记名。`doctor` 检查所有启用的服务器。stdio 服务器的标准错误写入当前主目录下的 `logs/mcp-<名字>.log`，达到 1 MiB 后从头覆盖。

工具登记名形如 `mcp__<服务器>__<工具>`，非法字符替换为下划线，过长或冲突时加散列后缀，最终只含 ASCII 字母、数字和下划线，最多 64 字符。启用的服务器归一化前缀有重叠时，相关工具会再加服务器序号，序号按冲突组内的原服务器名排序确定，与连接顺序无关。增删或启停冲突组成员后，按完整登记名匹配的钩子应核对新名字。工具集名保留原服务器名，格式为 `mcp:<服务器>`。

当前支持工具调用。资源、提示词、采样、征询（elicitation）、OAuth 和工具列表变更通知暂不支持。重连时会重新列出工具。工具返回的图片、音频和资源以占位文字呈现。可用工具筛选及 `pre_tool_call` 钩子限制调用。通过 Agent 执行的终端命令若试图管理扩展，会进入自改护栏的批准流程。
