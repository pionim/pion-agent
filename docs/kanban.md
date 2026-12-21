# 多 Agent 看板

看板是同一主机上的持久化任务队列。主人可以把任务指派给具名 profile，由网关调度该 profile 的独立工作进程。任务正文、依赖、评论、运行记录和事件保存在缺省主目录的 `kanban/boards/<看板名>/` 下。每块看板有自己的数据库和日志，缺省看板为 `default`。

运行 `pion-agent chat`，按 **Ctrl+K** 或输入 `/kanban` 查看状态列。左右键切换列，上下键选择任务，Enter 查看正文、评论、运行记录和最近事件。按 **R** 刷新、**B** 切换视图所显示的看板、**Esc** 返回。打开期间每 5 秒刷新。带参数的 `/kanban …` 在聊天栏执行命令。渠道里的无参 `/kanban` 列出未完成且未归档的任务。

## 状态与依赖

```mermaid
stateDiagram-v2
    state "triage 待整理" as triage
    state "todo 等待依赖" as todo
    state "ready 就绪" as ready
    state "running 进行中" as running
    state "review 待评审" as review
    state "blocked 阻塞" as blocked
    state "done 完成" as done
    state "archived 归档" as archived
    triage --> todo: 开始整理
    triage --> ready: 可直接开工
    todo --> ready: 父任务完成或归档
    ready --> running: 调度器认领
    running --> ready: 运行失败后重试
    running --> review: 请求评审
    running --> done: 汇报完成
    review --> done: 评审通过
    review --> ready: 打回给实施人
    review --> todo: 打回时仍有未完成的依赖
    running --> blocked: 遇到阻碍或失败次数达到上限
    blocked --> ready: 解除阻塞
    blocked --> todo: 解除阻塞时仍有未完成的依赖
    done --> archived: 归档
```

图中是常见路径。主人还可以手动阻塞、归档、重新打开或直接完成任务。就绪任务有受让人才能被认领。评审打回时，修改原因进入评论，任务交回原实施人。相同看板内的幂等键可以避免重复创建。

## 从创建到评审通过

先创建实施 profile，并给它配置对话模型及密钥。可以执行 `pion-agent profile create writer`，再执行 `pion-agent --profile writer setup`。缺省 profile 启用至少一个渠道并运行 `pion-agent run`。自动评审缺省关闭，以下用人工评审。

1. 在主人的私聊或全屏界面输入 `/kanban create "整理发布说明" --body "整理三个用户可见的变更，保存 release.md，并请求评审。" --assignee writer`。记下返回的任务号。对话创建的任务自动订阅本对话。
2. 工作进程写好 `release.md` 后用 `kanban_request_review` 汇报摘要及交付文件。发起对话收到“等待评审”，看板上的任务进入 `review`。
3. 如果任务号为 1，运行 `/kanban show 1` 或打开看板详情检查结果。通过时执行 `/kanban approve 1`，任务进入 `done`。需要修改时执行 `/kanban request-changes 1 --reason "补充升级步骤"`，待实施人重新提交后再评审。

配置另一具名 profile 的模型后，可以在调度网关设置 `kanban.auto_review: true` 及 `kanban.reviewer: reviewer`，让该评审 profile 自动接手。工作进程请求评审时也可以指定 reviewer。评审进程用 `kanban_complete` 通过，发起对话会收到“已完成”。

## 工作区

| `--workspace` | 用途 |
| --- | --- |
| `scratch` | 缺省。每个任务有独立临时目录，完成后由调度器清理。 |
| `dir:/绝对路径` | 使用已存在的目录。任务结束后保留原目录。 |
| `worktree:/仓库绝对路径` | 为该任务创建 Git worktree 和分支，工作树位于仓库的 `.worktrees/` 下。 |

汇报时可以用 `artifacts` 声明工作区里的交付文件。看板保存副本，临时工作区清理后仍可查看。

## 命令与工具速查

主机上使用 `pion-agent kanban`，主人私聊中使用 `/kanban`。命令前可用全局选项 `--board 名字` 选择看板。

默认列表隐藏已完成和已归档的任务。如果看板上只有这两类任务，列表会提示隐藏的任务总数。加 `--all` 可查看全部任务。

| 子命令 | 操作 |
| --- | --- |
| `list [--status 状态] [--assignee 名字] [--all]`、`show 任务号` | 列表和详情 |
| `create 标题 [--body 正文] [--assignee 名字] [--parent 任务号]` | 创建任务，可多次指定父任务 |
| `assign`、`comment`、`link`、`unlink` | 指派、评论和管理依赖 |
| `move`、`block`、`unblock`、`complete`、`approve`、`request-changes`、`archive` | 修改任务状态 |
| `runs 任务号`、`log 任务号 [--tail 行数]`、`events [任务号]` | 查看运行、日志和事件 |
| `subscribe 任务号 [--mode notify\|wake\|both]`、`unsubscribe 任务号` | 在对话内订阅或取消订阅 |
| `boards list\|create\|use\|remove` | 管理看板；`remove` 需确认 |
| `dispatch [--dry-run]` | 扫描全部看板。正式执行占用调度锁并运行一个节拍。预演列出待检查的候选任务，实际启动还取决于并发上限、运行状态和 profile 配置。 |

用 `pion-agent kanban 子命令 --help` 查看完整参数。用 `pion-agent doctor` 检查各看板状态计数、调度锁、阻塞任务和找不到受让 profile 的任务。

| 工具 | 使用场景 |
| --- | --- |
| `kanban_list`、`kanban_show`、`kanban_create`、`kanban_comment`、`kanban_link` | 主人私聊和看板工作进程 |
| `kanban_assign`、`kanban_unblock` | 主人私聊 |
| `kanban_complete`、`kanban_block` | 工作进程汇报当前任务 |
| `kanban_request_review`、`kanban_request_changes` | 分别供实施进程提交和评审进程打回 |

## 多网关与通知

同一主机上的各 profile 使用同一个缺省主目录。通常只给缺省 profile 设置 `kanban.dispatch_in_gateway: true`，其他 profile 保持 `false`。即使多个网关都启用调度，也只有持有文件锁的进程运行调度节拍，其他网关仍可投递本 profile 的通知。调度网关能以其他 profile 启动工作进程，这些 profile 是否同时运行网关由主人决定。

每条订阅记录发起对话所属的 profile、渠道与对话号。该 profile 的网关负责投递；原对话不可用时尝试发往其主对话。无订阅的任务由持有调度锁的网关尝试通知自己的主对话。默认订阅方式 `notify` 发送通知，`wake` 让原对话中的 Agent 继续处理结果，`both` 两者都做。“等待评审”事件始终只通知。可以用 `kanban.subscribe_mode` 更改自动订阅方式。

## 护栏批准与限制

工作进程以主人权限运行。遇到需要批准的操作时，它通过 Unix 套接字向调度网关请求批准，由网关在主对话显示动作、原因及“允许一次”“拒绝”。连着网关的全屏界面也可以处理该请求。拒绝、超时或请求无法送达时，任务会转为阻塞并记录原因。手动调度时如果本 profile 的网关未运行，需要远程批准的操作无法送达。

看板只对主人私聊、本机主人界面与看板工作进程开放。受限用户、群聊、定时任务和子代理无法使用看板工具。工作进程没有交互式提问或直接发消息的工具。调度和通知均限同一主机；没有跨主机调度或 Web 看板。停止网关后，已经启动的工作进程可以继续执行；网关重启后恢复调度和通知。
