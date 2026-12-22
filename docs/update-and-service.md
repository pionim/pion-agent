# 程序更新与后台服务

## 更新 Git 安装

```sh
pion-agent doctor --check-update
pion-agent update --check
pion-agent update
pion-agent update --rollback
```

日常 `doctor` 显示程序版本，Git 安装还会显示当前提交的前 7 位。只有显式运行检查或更新命令才会访问程序仓库。更新前先核对将应用的提交。确认提示为 `[y/N]`，输入 `y` 或 `yes` 应用，输入 `n`、`no` 或直接回车取消，字母大小写均可。自动化执行可加 `--yes`。

更新要求当前分支为 `main`，已跟踪文件无本地改动，本地也没有额外提交。更新会前进到新提交、重装依赖并自检，重装或自检失败时会尝试回到原提交。最近一次更新的前后提交记录在根目录的 `update.json`，`--rollback` 可手动退回到上次更新前的提交。更新后根据提示重启运行中的网关，已安装服务的 profile 可以使用提示中的服务重启命令。

当前只支持 Git 检出目录。程序仓库地址是 `https://github.com/pionim/pion-agent.git`，`update` 只从这个地址的 `main` 拉取。一键安装得到的 `~/.pion-agent/src` 就是 Git 检出，`update` 可直接使用；再次运行安装命令等同于 `pion-agent update --yes`。暂无自动更新或 PyPI 安装的自更新流程。

一键安装脚本将安装与升级的详细输出追加到安装根目录下的 `install.log`（默认 `~/.pion-agent/install.log`）。失败时可查看终端显示的实际路径与最后 20 行。日志按 UTC 时间戳区分每次运行，命中凭据规则的行会脱敏。

## 安装和管理用户服务

先为目标 profile 配置模型及至少一个渠道或 API 入口，并停止前台运行的同一网关。

```sh
pion-agent --profile work service install
pion-agent --profile work service status
pion-agent --profile work service stop
pion-agent --profile work service start
pion-agent --profile work service restart
pion-agent --profile work service uninstall
```

每个 profile 对应一个用户服务。macOS 使用 launchd，单元文件在 `~/Library/LaunchAgents/`，日志在该 profile 的 `logs/service.log`。Linux 使用 systemd 用户服务，单元文件在 `~/.config/systemd/user/`。普通用户与 root 都可用 `journalctl --user-unit pion-agent-work.service` 查看各自可读取的服务日志。安装时会查询当前用户的 linger 状态。未启用或无法确认时，若需退出登录后继续运行，可按安装提示手动启用。

所有对外渠道（含 OpenAI 兼容入口）均启动失败时，网关进程以非零状态退出。服务日志会记录失败原因，并提示运行 `pion-agent doctor` 排查。

服务文件只保存启动参数和所需的少量运行环境，密钥仍从 profile 的 `.env` 读取。移动或重建 Python 环境后，用 `pion-agent --profile work doctor` 或 `service status` 查看状态。如提示 Python 路径失效，用当前环境重新运行 `service install`。当前支持 macOS 与具有 systemd 用户会话的 Linux，暂无系统级服务、Windows 服务或容器编排。
