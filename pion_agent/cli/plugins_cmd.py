import sys

from pion_agent.config import Config, load_env_file, update_config
from pion_agent.paths import Home
from pion_agent.plugins.discovery import Found, discover
from pion_agent.plugins.manifest import Manifest

_RESTART = "重启网关后生效。"
_WARNING = "插件在 Agent 进程内运行，拥有这台主机上 Agent 的全部权限。只启用你信任的代码。"
_SOURCES = {"directory": "目录", "package": "已安装的包"}


def register(commands) -> None:
    parser = commands.add_parser("plugins", help="查看或启停插件")
    actions = parser.add_subparsers(dest="action", required=True, title="操作")
    actions.add_parser("list", help="列出插件")
    for action, label in (("info", "查看"), ("enable", "启用"), ("disable", "停用")):
        command = actions.add_parser(action, help=f"{label}插件")
        command.add_argument("name", metavar="名字")


def _display(value: str) -> str:
    return "".join(character if character.isprintable() else repr(character)[1:-1]
                   for character in value)


def _list(found: list[Found], config: Config, out) -> None:
    for item in found:
        if item.problem:
            status = f"有问题：{_display(item.problem)}"
        else:
            status = "已启用" if item.name in config.plugins_enabled else "未启用"
        version = _display(item.manifest.version) if item.manifest else "—"
        description = _display(item.manifest.description) if item.manifest else "—"
        print(_display(item.name), version, _SOURCES[item.source], status, description,
              sep="\t", file=out)
    found_names = {item.name for item in found}
    for name in config.plugins_enabled:
        if name not in found_names:
            print(_display(name), "已启用但未找到", sep="\t", file=out)


def _declarations(manifest: Manifest, out) -> None:
    for label, names in (
        ("工具", manifest.tools),
        ("命令", manifest.commands),
        ("渠道", manifest.channels),
        ("钩子", manifest.hooks),
    ):
        print(f"{label}：{'、'.join(names) or '无'}", file=out)


def _info(item: Found, manifest: Manifest, home: Home, config: Config, out) -> None:
    print(f"名字：{manifest.name}\n版本：{_display(manifest.version)}", file=out)
    print(f"简介：{_display(manifest.description)}\napi_version：{manifest.api_version}", file=out)
    print(f"来源：{_SOURCES[item.source]}\n位置：{_display(item.location)}", file=out)
    if manifest.entry:
        print(f"entry：{_display(manifest.entry)}", file=out)
    _declarations(manifest, out)
    print("密钥变量（.env）：", file=out)
    if manifest.env:
        values = load_env_file(home)
        for name in manifest.env:
            print(name, "已设置" if values.get(name) else "未设置", file=out)
    else:
        print("无", file=out)
    print("plugins.config", "已配置" if item.name in config.plugins_config else "未配置", file=out)


def _write_enabled(home: Home, config: Config, names: list[str]) -> None:
    expected = config.raw.get("plugins", {}).get("enabled")
    update_config(home, "plugins.enabled", names, expected=expected)


def run(args, home, config, out=sys.stdout) -> int:
    if args.action == "disable":
        if args.name not in config.plugins_enabled:
            print(f"插件 {_display(args.name)} 未启用。", file=out)
            return 0
        _write_enabled(home, config, [name for name in config.plugins_enabled if name != args.name])
        print(f"已停用插件 {_display(args.name)}。\n{_RESTART}", file=out)
        return 0

    found = discover(home)
    if args.action == "list":
        _list(found, config, out)
        return 0

    item = next((item for item in found if item.name == args.name), None)
    if item is None:
        print(f"未找到插件：{_display(args.name)}", file=out)
        return 1
    if item.problem or item.manifest is None:
        print(f"插件 {_display(item.name)} 有问题：{_display(item.problem or '缺少清单')}", file=out)
        if args.action == "info":
            print(f"来源：{_SOURCES[item.source]}\n位置：{_display(item.location)}", file=out)
        return 1
    if args.action == "info":
        _info(item, item.manifest, home, config, out)
        return 0
    if item.name in config.plugins_enabled:
        print(f"插件 {item.name} 已启用。", file=out)
        return 0

    _write_enabled(home, config, [*config.plugins_enabled, item.name])
    print(f"已启用插件 {item.name}。", file=out)
    _declarations(item.manifest, out)
    print(_WARNING, _RESTART, sep="\n", file=out)
    return 0
