# 本机渠道示例

room 把本机 HTTP 请求送给 pion-agent。渠道监听 `127.0.0.1`，请求使用共享令牌。持有令牌的客户端可以指定任意 `user` 并读取其回复，适合单人本机实验。

## 安装与启用

先配置对话模型。在仓库根目录运行以下命令。使用自定义主目录或 profile 时，把文件放进对应主目录，并让后续命令使用同一个 profile。

```sh
mkdir -p ~/.pion-agent/plugins
cp -R examples/plugins/room ~/.pion-agent/plugins/
```

在主目录的 `.env` 加一行 `ROOM_TOKEN=替换为随机令牌`，值使用自己生成的 ASCII 随机串。设置该文件权限为仅自己可读写。在 `config.yaml` 中合并以下配置，保留原有插件设置。

```yaml
plugins:
  config:
    room:
      enabled: true
      port: 8765
```

`enabled` 默认是 `false`，`port` 默认是 `8765`。显式启用渠道并提供令牌后，插件才会创建监听。先停止正在运行的网关，再启用插件并启动。

```sh
pion-agent plugins enable room
pion-agent run
```

## 发送消息与收取回复

另开一个终端，把下列命令中的令牌占位值换成 `.env` 里的值。令牌缺失或有误时，接口返回 HTTP 401。

```sh
room_token='替换为随机令牌'
curl -sS -H "Authorization: Bearer $room_token" \
  -H 'Content-Type: application/json' \
  -d '{"user":"u1","name":"小王","text":"你好"}' \
  http://127.0.0.1:8765/messages
curl -sS -H "Authorization: Bearer $room_token" \
  'http://127.0.0.1:8765/messages?user=u1&after=0'
```

`POST /messages` 返回 HTTP 202 和 `{"id": <入站序号>}`。网关以入站序号去重，以 `user` 作为私聊 ID。首次发消息的未批准用户会收到配对码，消息不会交给模型。用返回的实际配对码替换命令中的占位值。只有你自己的身份才需要加 `--owner`。

```sh
pion-agent pairing approve room 配对码 --owner
```

批准后再次发送消息。查询时把 `after` 换成上次读到的最大**回复**序号。回复格式为 `{"messages": [{"id": 3, "text": "…"}]}`。流式回复在结束时合成一条消息。没有新回复时，查询最多等待 25 秒并返回 `{"messages":[]}`。回复保存在进程内存中，网关重启后从 `after=0` 开始查询。

本示例使用真实网关和本机假模型验证，未在真实模型环境验证。

## 卸载

停止网关后停用插件和撤销示例身份，再删除主目录下的 `plugins/room/`、`plugins.config.room` 配置和 `.env` 中的 `ROOM_TOKEN`。撤销批准也会移除该用户的主人身份。

```sh
pion-agent plugins disable room
pion-agent pairing revoke room u1
```

插件清单与登记接口见[插件文档](../../../docs/plugins.md)。
