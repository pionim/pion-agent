# hello 示例插件

在仓库根目录执行下列命令。若使用自定义主目录或 profile，请把目录复制到该主目录，并对同一个 profile 启用。

```sh
mkdir -p ~/.pion-agent/plugins
cp -R examples/plugins/hello ~/.pion-agent/plugins/
pion-agent plugins enable hello
pion-agent run
```

主人发送 `/hello 小明` 会收到「你好，小明！」。发送「请用 hello 工具向小明问好」可试用模型调用。每轮结束后，`plugins/hello/data/turns.log` 追加一行状态和回复字符数。
