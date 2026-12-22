import asyncio
import os
import shlex
import sys
from dataclasses import replace

from pion_agent.agent import TurnContext
from pion_agent.cli import prompts
from pion_agent.config import (
    Config,
    _read_config,
    load_config,
    load_secrets,
    update_config,
)
from pion_agent.errors import UserFacingError
from pion_agent.gitio import redact_url
from pion_agent.identity import Role
from pion_agent.paths import Home
from pion_agent.skillhub import (
    Plan,
    Records,
    apply_install,
    apply_update,
    parse_target,
    plan_install,
    plan_update,
    remove,
    search,
)
from pion_agent.skills import SkillLibrary
from pion_agent.tools import build_registry
from pion_agent.tools.registry import (
    ToolContext,
    ToolRegistry,
    available_toolsets,
    configured_mcp_toolsets,
    toolsets_for,
)


def register(commands) -> None:
    from pion_agent.cli import skill_grants

    parser = commands.add_parser("skills", help="搜索和管理技能")
    subcommands = parser.add_subparsers(dest="skills_command", title="子命令", required=True)
    subcommands.add_parser("list", help="列出技能与缺失条件")


    lookup = subcommands.add_parser("search", help="搜索已配置的技能源")
    lookup.add_argument("keywords", nargs="+", metavar="关键词")
    lookup.add_argument("--refresh", action="store_true", help="刷新技能源缓存")

    install = subcommands.add_parser("install", help="安装技能源中的技能")
    _target_arguments(install)
    install.add_argument("--yes", action="store_true", help="无需交互确认")

    update = subcommands.add_parser("update", help="检查并更新已安装的技能")
    update.add_argument("names", nargs="*", metavar="技能名")
    update.add_argument("--check", action="store_true", help="仅检查更新")
    update.add_argument("--force", action="store_true", help="允许覆盖本地改动")
    update.add_argument("--yes", action="store_true", help="无需交互确认")

    delete = subcommands.add_parser("remove", help="将技能移入回收目录")
    delete.add_argument("name", metavar="技能名")
    delete.add_argument("--yes", action="store_true", help="无需交互确认")

    sources = subcommands.add_parser("sources", help="管理技能源")
    actions = sources.add_subparsers(dest="sources_action", title="操作", required=True)
    actions.add_parser("list", help="列出技能源")
    _target_arguments(actions.add_parser("add", help="添加技能源"))
    actions.add_parser("remove", help="移除技能源").add_argument("name", metavar="名字")
    skill_grants.register(subcommands)


def _target_arguments(parser) -> None:
    parser.add_argument("target", metavar="目标")
    parser.add_argument("--path", metavar="子路径")
    parser.add_argument("--ref", metavar="引用")
    parser.add_argument("--name", metavar="名字")


def run(args, home: Home) -> int:
    action = args.skills_command
    if action == "grant":
        from pion_agent.cli import skill_grants

        return skill_grants.run(args, home, out=sys.stdout)
    if action == "list":
        return _list(home)
    if action == "sources":
        return _sources(args, home)
    if action == "search":
        return _search(args, home)
    if action == "update":
        return _update(args, home)
    if action == "remove":
        if _confirm(f"删除技能 {redact_url(args.name)}？", args.yes):
            print(f"已移入回收目录：{remove(home, args.name)}")
        return 0

    source = _install_source(args, home)
    plan = plan_install(home, source, name=args.name)
    _show_plan(plan)
    if _confirm("安装这个技能？", args.yes):
        print(f"已安装技能 {apply_install(home, plan).name}")
    return 0


def offline_owner_toolsets(
    home: Home, config: Config, secrets: dict[str, str], registry: ToolRegistry,
) -> tuple[frozenset[str], frozenset[str]]:
    mcp = configured_mcp_toolsets(config)
    allowed = toolsets_for(Role.OWNER, config, registry, additional=mcp)
    # 这些内置工具只检查运行时服务是否存在。离线检查无需创建服务。
    services = {name: True for name in ("browser", "cron_jobs", "store")}
    context = ToolContext(
        TurnContext("", "local", "", Role.OWNER, ""), 0, home, config, secrets,
        asyncio.Event(), services,
    )
    return available_toolsets(context, registry) | (mcp & allowed), allowed


def _list(home: Home) -> int:
    config, secrets, registry = load_config(home), load_secrets(home), build_registry()
    available, allowed = offline_owner_toolsets(home, config, secrets, registry)
    registered = set(registry.toolsets()) | configured_mcp_toolsets(config)
    library = SkillLibrary(
        home.skills_dir, env=os.environ | secrets, toolsets=available,
    )
    skills, broken = library.scan()
    records = Records(home.skills_dir)._read()
    if not skills and not broken:
        print(f"还没有技能。把技能目录放进 {home.skills_dir} 即可。")
    for skill in skills:
        description = " ".join(skill.description.splitlines())
        print(redact_url(f"{skill.name}  {description}"))
        if skill.directory.name != skill.name:
            path = skill.directory.relative_to(library.root)
            print(redact_url(f"  警告：{path} 的目录名与 name 不一致，按 {skill.name} 加载。"))
        if record := records.get(skill.name):
            print(f"  来源：{redact_url(record.url)} @ {record.commit[:7]}")
        if skill.missing:
            print(redact_url(f"  缺少：{'、'.join(skill.missing)}"))
        for item in skill.missing:
            prefix, _, name = item.partition(": ")
            if prefix != "toolset":
                continue
            label = " ".join(name.splitlines())
            if name in allowed:
                print(f"  {label} 当前不可用，请用 pion-agent doctor 检查工具配置。")
            elif name in registered:
                print(f"  {label} 未对主人启用，请运行 pion-agent toolsets enable {shlex.quote(name)}。")
            elif name.startswith("mcp:"):
                server = name.removeprefix("mcp:")
                if server in config.mcp_servers:
                    print(f"  {label} 的服务器已停用，请运行 pion-agent mcp enable {server}。")
                else:
                    print(redact_url(f"  {label} 不存在，请用 pion-agent mcp add 配置服务器。"))
            else:
                print(redact_url(f"  {label} 不存在，请检查提供该工具集的插件是否已安装并启用。"))
    if any(item.startswith("mcp:") for item in available):
        print("已配置并获准使用的 MCP 工具集需要网关连接后才可用。")
    if broken:
        print("无法加载")
        for item in broken:
            print(f"  {item.directory.relative_to(library.root)}：{item.reason}")
    return 0


def _confirm(question: str, yes: bool) -> bool:
    if yes:
        return True
    if not sys.stdin.isatty():
        raise UserFacingError("非交互终端无法确认，请明确使用 --yes")
    try:
        return prompts.confirm(question, False, read=input)
    except EOFError:
        return False


def _install_source(args, home: Home):
    # 带凭据的配置源通过名字引用，搜索结果无需把凭据写入命令。
    if args.target.startswith("source:"):
        name = args.target.removeprefix("source:")
        for source in load_config(home).skill_sources:
            if source.name == name:
                parsed = parse_target(source.url, path=args.path, ref=args.ref)
                return replace(
                    source, path=source.path if args.path is None else parsed.path,
                    ref=source.ref if args.ref is None else parsed.ref,
                )
        raise UserFacingError(f"找不到技能源 {redact_url(name)}")
    return parse_target(args.target, path=args.path, ref=args.ref)


def _search(args, home: Home) -> int:
    found, errors = search(
        home, load_config(home).skill_sources, " ".join(args.keywords), refresh=args.refresh,
    )
    for source, candidate in found:
        target = source.url if redact_url(source.url) == source.url else f"source:{source.name}"
        command = ["pion-agent", "skills", "install", target]
        if candidate.relative != ".":
            command.extend(("--path", candidate.relative))
        if source.ref is not None:
            command.extend(("--ref", source.ref))
        command.extend(("--name", candidate.name))
        description = " ".join(candidate.description.split())
        print(redact_url(f"{candidate.name}  {description}"))
        print(f"  {redact_url(shlex.join(command))}")
    for error in errors:
        print(error, file=sys.stderr)
    return int(bool(errors) and not found)


def _show_plan(plan: Plan) -> None:
    source = plan.checkout.source
    print(f"技能：{plan.name}")
    print(f"来源：{redact_url(source.url)}")
    print(f"提交：{plan.checkout.commit}")
    print(f"文件：{len(plan.audit.files)} 个，共 {plan.audit.total_bytes} 字节")
    if plan.changes:
        print(f"文件变化：{redact_url('、'.join(plan.changes))}")
    print(f"脚本：{redact_url('、'.join(plan.audit.scripts)) or '无'}")
    for warning in plan.audit.warnings:
        print(f"提示：{redact_url(warning)}")


def _update(args, home: Home) -> int:
    names = args.names or sorted(Records(home.skills_dir)._read())
    status = 0
    for name in dict.fromkeys(names):
        try:
            plan = plan_update(home, name, force=args.force)
            if plan is None:
                continue
            if args.check:
                print(plan.name)
                continue
            _show_plan(plan)
            if _confirm(f"更新技能 {plan.name}？", args.yes):
                print(f"已更新技能 {apply_update(home, plan).name}")
        except UserFacingError as error:
            print(redact_url(f"{name}：{error}"), file=sys.stderr)
            status = 1
    return status


def _sources(args, home: Home) -> int:
    raw = _read_config(home)
    sources = {source.name: source for source in load_config(home).skill_sources}
    if args.sources_action == "list":
        for source in sources.values():
            location = redact_url(source.url)
            if source.path:
                location += f" / {source.path}"
            if source.ref is not None:
                location += f" @ {source.ref}"
            print(redact_url(f"{source.name}  {location}"))
        return 0
    if args.sources_action == "add":
        source = parse_target(args.target, path=args.path, ref=args.ref)
        name = args.name if args.name is not None else source.name
        if not name.strip() or len(name.splitlines()) != 1:
            raise UserFacingError("技能源名字不能为空或含换行")
        if name in sources:
            raise UserFacingError(f"技能源 {redact_url(name)} 已存在")
        if redact_url(source.url) != source.url:
            raise UserFacingError("请使用不含用户名或口令的配置源地址")
        sources[name] = replace(source, name=name)
    else:
        if args.name not in sources:
            raise UserFacingError(f"找不到技能源 {redact_url(args.name)}")
        del sources[args.name]
    entries = [
        {"name": source.name, "repo": source.url, "path": source.path, "ref": source.ref}
        for source in sources.values()
    ]
    update_config(home, "skills.sources", entries, expected=raw.get("skills", {}).get("sources"))
    return 0
