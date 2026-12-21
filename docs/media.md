# 图像与语音

三种用途分别配置。服务商须支持对应的 OpenAI 兼容接口。以下服务商、地址和模型名均为占位示例，请换成实际值，并在当前 profile 的 `.env` 中设置 `MEDIA_API_KEY`。

```yaml
providers:
  media-example:
    base_url: https://media.example.com/v1
    api_key_env: MEDIA_API_KEY
    models:
      image-model: {}
      transcription-model: {}
      speech-model: {}
models:
  image: {provider: media-example, model: image-model}
  transcription: {provider: media-example, model: transcription-model}
  speech: {provider: media-example, model: speech-model}
image:
  size: "1024x1024"
  timeout: 180
voice:
  speech_voice: alloy
  speech_format: mp3
  auto_reply: "off"
  max_speech_chars: 4000
  language: null
  timeout: 120
```

已配置服务商时，也可以运行以下命令选择各用途的模型：

```sh
pion-agent model use image media-example image-model
pion-agent model use transcription media-example transcription-model
pion-agent model use speech media-example speech-model
pion-agent doctor
```

配置 `image` 后，Agent 可用 `image_generate` 调用 Images 接口，把图片保存到当前 profile 的 `outbox/` 并发回对话。配置 `transcription` 后，收到的语音会调用 Audio transcriptions 接口，转写结果作为普通对话内容交给模型。可用 `voice.language` 提供语言提示，例如 `zh`。配置 `speech` 后，Agent 可用 `text_to_speech` 调用 Audio speech 接口，把音频保存到 `outbox/` 并发回对话。各用途未配置时，对应工具或自动行为不可用。

## 本地语音转写

模型服务不提供转写接口时，可以在主机上用内置的本地转写（faster-whisper，CPU 运行）：

```sh
pip install -e '.[voice]'
pion-agent model use transcription local-whisper small
pion-agent doctor
```

`local-whisper` 是保留的服务商名，不需要写进 `providers`，模型名是 faster-whisper 的模型大小，如 `tiny`、`base`、`small`、`medium`。模型在首次转写时下载到当前 profile 的 `models/whisper/`，之后由网关进程只加载一次。装好依赖后运行 `pion-agent setup`，向导会提供启用本地转写并提前下载 `small` 模型。

收到语音时如果没有配置转写，网关直接回复配置提示，不把音频交给 Agent 处理；转写失败时同样只回复失败原因。Telegram 的语音消息和音频文件都按语音处理。

## 发出的语音

| 渠道 | `opus` | `mp3` 或 `wav` |
| --- | --- | --- |
| Telegram | 语音条 | 普通音频消息，格式是否可播取决于渠道支持。 |
| 飞书/Lark | 语音条 | 文件消息。 |
| Pion IM | 文件附件，渠道拒绝该类型时发送文字提示。 | 文件附件，渠道拒绝该类型时发送文字提示。 |
| 本机终端 | 显示文件路径 | 显示文件路径。 |
| OpenAI 兼容入口 | 保存到本机 `outbox/`，接口只返回文字。 | 保存到本机 `outbox/`，接口只返回文字。 |

要在 Telegram 和飞书/Lark 显示语音条，设置 `voice.speech_format: opus`，并确认模型服务能输出 Opus。Agent 不转码。音色和图像尺寸也要选用服务支持的值。

## 自动语音回复

`voice.auto_reply` 缺省为 `"off"`。设为 `"on"` 时，普通私聊的文字回复可以附带语音。设为 `"voice"` 时，只有对方发来语音才附带。自动回复需要配置 `models.speech`，先发文字再送语音。去掉 Markdown 格式后的内容为空或超过 `voice.max_speech_chars` 时，跳过自动合成。群聊和定时任务不自动回语音。

图像生成、转写和语音合成都可能独立计费。自动语音开启后，一条语音对话可能产生转写、对话和合成三项费用。语音和生成提示会发送到相应的服务商，请按对话内容的敏感程度选择服务。
