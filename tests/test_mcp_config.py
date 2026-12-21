import pytest
import yaml

from pion_agent.config import load_config
from pion_agent.errors import UserFacingError
from pion_agent.mcp.config import McpServerConfig, parse_mcp_servers, resolve_values


def test_parse_stdio_and_http(home):
    home.config_file.write_text("""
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
  http:
    url: http://127.0.0.1/mcp
""")
    parsed = load_config(home).mcp_servers
    assert parsed == parse_mcp_servers(yaml.safe_load(home.config_file.read_text())["mcp_servers"])
    assert parsed["files"] == McpServerConfig(
        "files", "stdio", "npx", ("-y", "@modelcontextprotocol/server-filesystem", "/data"),
        {"API_TOKEN": "${FILES_TOKEN}"}, None, {}, 120, 60, True,
        ("read_file", "list_directory"), ("write_file",),
    )
    assert parsed["search"] == McpServerConfig(
        "search", "sse", None, (), {}, "https://example.com/mcp",
        {"Authorization": "Bearer ${SEARCH_KEY}"}, 120, 60, True, None, (),
    )
    assert parsed["http"].transport == "http"


@pytest.mark.parametrize(("name", "entry", "path"), [
    ("x", {"command": "test", "url": "https://example.com"}, "mcp_servers.x"),
    ("x", {}, "mcp_servers.x"),
    ("x", {"url": "file:///private"}, "mcp_servers.x.url"),
    ("x", {"url": "https://"}, "mcp_servers.x.url"),
    ("a b", {"command": "test"}, "mcp_servers"),
    ("x" * 33, {"command": "test"}, "mcp_servers"),
    ("x", {"command": "test", "args": [1]}, "mcp_servers.x.args"),
    ("x", {"command": "test", "env": {"TEST": True}}, "mcp_servers.x.env"),
    ("x", {"command": "test", "timeout": 0}, "mcp_servers.x.timeout"),
    ("x", {"command": "test", "timeout": -1}, "mcp_servers.x.timeout"),
    ("x", {"command": "test", "connect_timeout": float("inf")}, "mcp_servers.x.connect_timeout"),
    ("x", {"command": "test", "tools": {"include": "echo"}}, "mcp_servers.x.tools.include"),
    ("x", {"command": "test", "extra": "test"}, "mcp_servers.x.extra"),
    ("x", {"url": "https://example.com", "transport": "stdio"}, "mcp_servers.x.transport"),
])
def test_rejections(name, entry, path):
    with pytest.raises(UserFacingError) as error:
        parse_mcp_servers({name: entry})
    assert path in str(error.value)


def test_resolve_values():
    secrets = {"SEARCH_KEY": "private-key", "ID": "private-id"}
    values = {"auth": "Bearer ${SEARCH_KEY}", "mix": "${ID}:${SEARCH_KEY} $$ $X"}
    assert resolve_values(values, secrets) == {
        "auth": "Bearer private-key", "mix": "private-id:private-key $$ $X",
    }
    with pytest.raises(UserFacingError) as error:
        resolve_values({"auth": "${SEARCH_KEY} ${MISSING}"}, secrets)
    assert "MISSING" in str(error.value)
    assert all(value not in str(error.value) for value in secrets.values())
