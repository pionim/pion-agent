# 改内核

修改内核适合需要改变运行时、公用工具或协议接口的开发。偏向单独部署的工具和渠道可以先参考 [插件](plugins.md)。
开发时用独立的临时 profile 或测试夹具，避免测试操作进入平时使用的会话和配置。

## 仓库布局

| 路径 | 内容 |
| --- | --- |
| `pion_agent/` | Python 包，逐模块分工见 [架构](architecture.md)。 |
| `pion_agent/cli/` | CLI 解析、子命令与运行时装配。 |
| `pion_agent/channels/` | 渠道接口、适配器及登记。 |
| `pion_agent/tools/` | 内置工具和工具注册表。 |
| `tests/` | 单元、集成、端到端和文档守卫测试。 |
| `tests/conftest.py` | 临时主目录夹具和默认网络围栏。 |
| `tests/fakes/` | 模型、渠道等测试替身。 |
| [examples](../examples/README.md) | 可运行的扩展示例。 |
| [docs](README.md) | 用法、扩展与参考索引。 |

## 建立开发环境

在仓库根目录使用 Python 3.11 或更新版本。已有开发虚拟环境时可直接运行第二段。
安装依赖属于开发环境准备，下面的测试使用本地替身。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
```

```sh
.venv/bin/pytest -q
.venv/bin/pytest -q tests/test_docs.py tests/test_quiet_start.py
.venv/bin/ruff check .
```

改动 `install.sh` 后，可用 `bash scripts/test_install_container.sh` 在干净的 Ubuntu 容器里验收（需要 docker 和网络，不在 CI 中运行）。

浏览器用例依赖宿主机能启动 Chromium，环境需提前具备浏览器二进制及其系统依赖。没有可运行的 Chromium 时，相关用例会跳过；需要验证真实浏览器行为时，检查跳过原因并在具备条件的环境运行。
Pion IM、Telegram、飞书、真实模型及真实 launchd / systemd 未在真实环境验证。

## 假服务与围栏

| 文件 | 能模拟什么 |
| --- | --- |
| `tests/fakes/model_server.py` | 可脚本化的对话流、推理片段、工具调用、HTTP 错误、断流和挂起。 |
| `tests/fakes/pion_server.py` | Pion IM Bot API、事件轮询和流式回复。 |
| `tests/fakes/telegram_server.py` | Telegram Bot API、更新事件和平台错误。 |
| `tests/fakes/feishu_server.py` | 飞书 API 响应及请求记录。 |
| `tests/fakes/channel.py` | 内存渠道和流句柄，直接注入消息或按钮事件。 |
| `tests/fakes/mcp_server.py` | 本地 stdio 与回环 HTTP 的 MCP 服务。 |
| `tests/fakes/web_pages.py` | 用于浏览器测试的本地网页。 |
| `tests/fakes/git_repos.py` | 在临时目录构造 Git 仓库和技能文件。 |

测试的 TCP 连接及地址查询使用数字回环地址 `127.0.0.1`。本地控制台测试也可使用 Unix 套接字。
用脚本化模型回复检验实际的请求、工具和消息路径。用假平台响应测试错误重试、配对以及输出内容。

`tests/test_quiet_start.py` 给套接字连接加记录器，验证空主目录管理命令及未启用渠道的网关不发连接。
每次新增工具或渠道都要保留这项检查。它能发现导入、登记或初始化时误触发网络请求的问题，即使新功能自己的功能测试全部通过。

## 代码约定

- 给主人的提示、可读错误和开发者文档用中文。Python 标识符、工具的 `description` 与参数说明用英文。
- 密钥放 profile 的 `.env`，测试用虚构值。避免向日志、工具返回值和子进程环境传入密钥。确需传给明确配置的 MCP 服务时在该服务的环境变量或请求头中显式声明。
- 新建私有目录使用 `0700`，配置、密钥和其他敏感文件使用 `0600`。以同目录私有临时文件原子替换配置，避免读到半份内容。
- 编写异步工具和渠道时覆盖取消和清理，离线测试应经过真实注册和调用入口。
- 尽量用以行为命名的测试断言覆盖变更。修改参考文档后，运行相对链接、CLI 命令和配置示例守卫。

## 新增内置工具、渠道或命令

### 工具

在 `pion_agent/tools/` 实现异步 handler，声明 `Tool` 名、工具集、schema、读写性质与可用性；在 `pion_agent/tools/__init__.py` 的 `build_registry()` 登记。
覆盖参数错误、许可、失败与取消，并更新 [工具表](tools.md) 和安静启动注册清单。

### 渠道

在 `pion_agent/channels/` 实现 [Channel 契约](channels.md)，编写接收 `Home`、`Config` 和密钥映射的工厂。
在 `pion_agent/channels/registry.py` 的内置加载路径登记工厂，未启用时从工厂返回 `None`。
需要新增配置、预批准名单和管理入口时，对应更新 `pion_agent/config.py`、`pion_agent/cli/main.py` 的身份装配，以及设置和诊断逻辑，并更新 [配置参考](config.md)。
用假服务覆盖启停、标准化、重复事件、未授权消息、发送和连接失败。

### 子命令

在 `pion_agent/cli/` 定义子命令的 `register(commands)` 和处理入口，并在 `pion_agent/cli/main.py` 的 `build_parser()` 加入登记。
在 `_run` 或 `_run_admin_command` 接入分派，根据运行需求选择配置、身份或运行时依赖。
用 CLI 测试检查实际解析、退出码和面向用户的输出。若修改可能触发网关重载的管理命令，覆盖配置写入后的生效路径。
