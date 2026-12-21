"""通过 MCP 接入外部工具。

config.yaml 示例::

    mcp_servers:
      files:
        command: npx
        args: ["-y", "@modelcontextprotocol/server-filesystem", "/data"]
        env: {API_TOKEN: "${FILES_TOKEN}"}
        timeout: 120
        connect_timeout: 60
        enabled: true
        tools:
          include: [read_file, list_directory]
          exclude: [write_file]
      search:
        url: https://example.com/mcp
        transport: sse
        headers: {Authorization: "Bearer ${SEARCH_KEY}"}

服务器名匹配 [A-Za-z][A-Za-z0-9_-]{0,31}。command 和 url 必须恰有其一。
command 使用 stdio。url 支持 HTTP 和 HTTPS，默认使用流式 HTTP，旧服务器可指定 sse。
env 与 headers 支持从密钥配置展开变量。timeout 与 connect_timeout 的单位为秒。
include 与 exclude 匹配服务器的原始工具名。连接后工具归入 mcp:<服务器名> 工具集。
"""
