# 本机浏览器

```sh
pip install 'pion-agent[browser]'
playwright install chromium
# 仅 Linux，需要管理员权限
playwright install-deps chromium
pion-agent doctor
```

在 Linux 上，`doctor` 检查 Chromium 可执行文件的共享库依赖，发现缺失时会列出部分库名。浏览器启动时若发现同类问题，也会提示安装系统依赖。

从仓库安装时，用 `pip install -e '.[browser]'`。请在运行 Agent 的同一 Python 环境中安装。Agent 在第一次调用需要浏览器会话的工具时加载 Playwright 并启动本机 Chromium。每个对话会话使用独立的浏览器上下文，空闲上下文自动关闭。主人默认可用已安装的 `browser` 工具集。若已显式配置 `tools.owner`，请确认其中包含 `browser`。

| 工具 | 用途 |
| --- | --- |
| `browser_navigate` | 打开 HTTP 或 HTTPS 网址并返回页面快照。 |
| `browser_snapshot` | 读取当前页的文字和可交互元素。 |
| `browser_click` | 按快照中的引用编号点击。 |
| `browser_type` | 按编号填入文字或选择选项，可选用 Enter 提交。 |
| `browser_scroll` | 向上或向下滚动一个视口。 |
| `browser_press` | 发送按键，例如 `Escape` 或 `Enter`。 |
| `browser_back` | 在当前标签页后退并返回快照。 |
| `browser_screenshot` | 保存 PNG 截图到当前 profile 的 `outbox/`，返回路径和尺寸。 |
| `browser_close` | 关闭当前对话的浏览器上下文。 |

## 快照

快照含 URL、标题和按文档顺序排列的文字。交互元素以 `[编号] 类型 "名称"` 表示，例如 `[1] textbox "用户名"` 和 `[2] button "登录"`。输入框可能附带当前值，密码会遮蔽。引用编号只在当前页面的相应快照中有效，跳转或页面变化后应重新取快照。快照最多列出 300 个交互元素和 20,000 个字符，超出时 `truncated` 为 `true`。

## 网络与操作限制

打开网址只接受 HTTP 和 HTTPS。重定向、图片、脚本、网页请求和 WebSocket 都受地址规则约束。缺省拦截回环、内网、链路本地地址（含云元数据地址），以及 DNS 结果中含非公网地址的主机。含用户名或密码的网址也会被拦截。只有确实需要访问私有网络时才设置 `web.allow_private_hosts: true`。它也会扩大网页提取工具的访问范围。

快照可以列出 iframe 的地址，工具无法操作其中的元素。浏览器工具不支持文件上传，页面下载会被取消。点击、输入和表单提交没有逐次批准。只应把浏览器工具授予可信身份，并谨慎让 Agent 在已登录的网站执行操作。

## 配置与登录状态

```yaml
browser:
  headless: true
  idle_timeout: 600
  max_contexts: 3
  persist_login: false
  navigation_timeout: 30
  executable_path: null
```

超时值以秒为单位。把 `headless` 设为 `false` 可在有图形界面的主机上查看浏览器。默认由 Playwright 选择 Chromium，`executable_path` 可指定本机的 Chromium 可执行文件。只有 Playwright 已安装且指定路径或 Playwright 为当前运行模式选用的 Chromium 文件存在时，`doctor`、`toolsets list` 与模型才会将 `browser` 视为可用，实际启动还取决于系统权限等条件。

开启 `persist_login` 后，主人的私聊上下文关闭时把 Cookie 等站点登录数据写入当前 profile 的 `browser/state.json`，后续符合条件的上下文可载入。该文件可能使持有者以你的身份访问站点，**等同于登录凭据**，权限为 `0600`。请勿分享或提交到版本库。要清除已保存的登录状态，先关闭浏览器或停止网关，再删除该文件，并在需要时到网站撤销会话。
