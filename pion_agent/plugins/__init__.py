"""插件静态清单 plugin.yaml 示例。

name: hello
version: "0.1.0"
description: 示例插件
api_version: 1
entry: plugin.py
provides:
  tools: [hello]
  commands: [hello]
  channels: []
  hooks: [turn_end]
requires:
  env: [HELLO_TOKEN]

目录插件的 entry 缺省为 plugin.py。已安装包通过入口点提供入口，
清单放在顶层包目录下，省略 entry。provides 和 requires 的列表缺省为空。
"""
