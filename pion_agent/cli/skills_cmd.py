import asyncio
import os
import shlex
import sys
from dataclasses import replace

from pion_agent.agent import TurnContext
from pion_agent.approval import record_cli_skill_approval
from pion_agent.cli import prompts
from pion_agent.config import (
    Config,
    _config_transaction,
    _section,
    _skill_sources,
    load_config,
    load_secrets,
    profile_language,
)
from pion_agent.errors import UserFacingError
from pion_agent.gitio import redact_url
from pion_agent.i18n import Lang, localize_error, t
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
from pion_agent.skillhub.manage import SkillApproval
from pion_agent.skillhub.review import review_result, review_summary
from pion_agent.skills import SkillLibrary
from pion_agent.tools import build_registry
from pion_agent.tools.registry import (
    ToolContext,
    ToolRegistry,
    available_toolsets,
    configured_mcp_toolsets,
    toolsets_for,
)


def register(commands, *, lang: Lang = "zh") -> None:
    from pion_agent.cli import skill_grants

    parser = commands.add_parser("skills", help=t(lang, "cli.skills"))
    subcommands = parser.add_subparsers(dest="skills_command", title=t(lang, 'skills.subcommands'), required=True)
    subcommands.add_parser("list", help=t(lang, 'skills.list'))


    lookup = subcommands.add_parser("search", help=t(lang, 'skills.search'))
    lookup.add_argument("keywords", nargs="+", metavar=t(lang, 'skills.keywords'))
    lookup.add_argument("--refresh", action="store_true", help=t(lang, 'skills.refresh'))

    install = subcommands.add_parser("install", help=t(lang, 'skills.install'))
    _target_arguments(install, lang)
    install.add_argument("--yes", action="store_true", help=t(lang, 'skills.yes'))

    update = subcommands.add_parser("update", help=t(lang, 'skills.update'))
    update.add_argument("names", nargs="*", metavar=t(lang, 'skills.name'))
    update.add_argument("--check", action="store_true", help=t(lang, 'skills.check'))
    update.add_argument("--force", action="store_true", help=t(lang, 'skills.force'))
    update.add_argument("--yes", action="store_true", help=t(lang, 'skills.yes'))

    delete = subcommands.add_parser("remove", help=t(lang, 'skills.remove'))
    delete.add_argument("name", metavar=t(lang, 'skills.name'))
    delete.add_argument("--yes", action="store_true", help=t(lang, 'skills.yes'))

    sources = subcommands.add_parser("sources", help=t(lang, 'skills.sources'))
    actions = sources.add_subparsers(dest="sources_action", title=t(lang, 'skills.actions'), required=True)
    actions.add_parser("list", help=t(lang, 'skills.list_sources'))
    _target_arguments(actions.add_parser("add", help=t(lang, 'skills.add_source')), lang)
    actions.add_parser("remove", help=t(lang, 'skills.remove_source')).add_argument("name", metavar=t(lang, 'skills.source_name'))
    skill_grants.register(subcommands, lang=lang)


def _target_arguments(parser, lang: Lang) -> None:
    parser.add_argument("target", metavar=t(lang, 'skills.target'))
    parser.add_argument("--path", metavar=t(lang, 'skills.path'))
    parser.add_argument("--ref", metavar=t(lang, 'skills.ref'))
    parser.add_argument("--name", metavar=t(lang, 'skills.source_name'))


def run(args, home: Home) -> int:
    lang = profile_language(home)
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
        if _confirm(t(lang, 'skills.confirm_remove', skill=redact_url(args.name)), args.yes, lang):
            print(t(lang, 'skills.removed', path=remove(home, args.name)))
        return 0

    source = _install_source(args, home)
    plan = plan_install(home, source, name=args.name)
    approval = _review(home, plan, "install", t(lang, "skills.confirm_install"), args.yes, lang)
    if approval.outcome == "once":
        print(t(lang, 'skills.installed', skill=apply_install(home, plan, approval=approval).name))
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
    lang = profile_language(home)
    config, secrets, registry = load_config(home), load_secrets(home), build_registry()
    available, allowed = offline_owner_toolsets(home, config, secrets, registry)
    registered = set(registry.toolsets()) | configured_mcp_toolsets(config)
    library = SkillLibrary(
        home.skills_dir, env=os.environ | secrets, toolsets=available,
    )
    skills, broken = library.scan()
    records = Records(home.skills_dir)._read()
    if not skills and not broken:
        print(t(lang, 'skills.empty', path=home.skills_dir))
    for skill in skills:
        description = " ".join(skill.description.splitlines())
        print(redact_url(f"{skill.name}  {description}"))
        if skill.directory.name != skill.name:
            path = skill.directory.relative_to(library.root)
            print(redact_url(t(lang, 'skills.name_mismatch', path=path, name=skill.name)))
        if record := records.get(skill.name):
            print(t(lang, 'skills.source', url=redact_url(record.url), commit=record.commit))
            if record.approval_id is not None:
                print(t(lang, "skills.review_result", result=t(lang, "skills.review_approved"),
                        id=record.approval_id))
        if skill.missing:
            print(redact_url(t(lang, 'skills.missing', requirements=("、" if lang == "zh" else ", ").join(skill.missing))))
        for item in skill.missing:
            prefix, _, name = item.partition(": ")
            if prefix != "toolset":
                continue
            label = " ".join(name.splitlines())
            if name in allowed:
                print(t(lang, 'skills.tool_unavailable', tool=label))
            elif name in registered:
                print(t(lang, 'skills.tool_disabled', tool=label, name=shlex.quote(name)))
            elif name.startswith("mcp:"):
                server = name.removeprefix("mcp:")
                if server in config.mcp_servers:
                    print(t(lang, 'skills.mcp_disabled', tool=label, server=server))
                else:
                    print(redact_url(t(lang, 'skills.mcp_missing', tool=label)))
            else:
                print(redact_url(t(lang, 'skills.plugin_missing', tool=label)))
    if any(item.startswith("mcp:") for item in available):
        print(t(lang, 'skills.gateway_required'))
    if broken:
        print(t(lang, 'skills.load_failed'))
        for item in broken:
            print(f"  {item.directory.relative_to(library.root)}：{item.reason}")
    return 0


def _confirm(question: str, yes: bool, lang: Lang) -> bool:
    if yes:
        return True
    if not sys.stdin.isatty():
        raise UserFacingError(t(lang, 'skills.require_yes'))
    try:
        return prompts.confirm(question, False, read=input, lang=lang)
    except EOFError:
        return False


def _install_source(args, home: Home):
    lang = profile_language(home)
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
        raise UserFacingError(t(lang, 'skills.source_missing', name=redact_url(name)))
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


def _review(
    home: Home, plan: Plan, operation: str, question: str, yes: bool, lang: Lang,
) -> SkillApproval:
    summary = review_summary(plan, operation, lang)
    print(summary)
    approval = record_cli_skill_approval(home, plan, operation, summary, _confirm(question, yes, lang))
    print(review_result(approval, lang))
    return approval


def _update(args, home: Home) -> int:
    lang = profile_language(home)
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
            question = t(lang, "skills.confirm_update", skill=plan.name)
            approval = _review(home, plan, "update", question, args.yes, lang)
            if approval.outcome == "once":
                print(t(lang, 'skills.updated', skill=apply_update(home, plan, approval=approval).name))
        except UserFacingError as error:
            print(redact_url(f"{name}: {localize_error(lang, error)}" if lang == "en" else f"{name}：{error}"), file=sys.stderr)
            status = 1
    return status


def _sources(args, home: Home) -> int:
    lang = profile_language(home)
    if args.sources_action == "list":
        for source in load_config(home).skill_sources:
            location = redact_url(source.url)
            if source.path:
                location += f" / {source.path}"
            if source.ref is not None:
                location += f" @ {source.ref}"
            print(redact_url(f"{source.name}  {location}"))
        return 0
    with _config_transaction(home) as raw:
        sources = {source.name: source for source in _skill_sources(raw)}
        if args.sources_action == "add":
            source = parse_target(args.target, path=args.path, ref=args.ref)
            name = args.name if args.name is not None else source.name
            if not name.strip() or len(name.splitlines()) != 1:
                raise UserFacingError(t(lang, 'skills.invalid_source_name'))
            if name in sources:
                raise UserFacingError(t(lang, 'skills.duplicate_source', name=redact_url(name)))
            if redact_url(source.url) != source.url:
                raise UserFacingError(t(lang, 'skills.source_credentials'))
            sources[name] = replace(source, name=name)
        else:
            if args.name not in sources:
                raise UserFacingError(t(lang, 'skills.source_missing', name=redact_url(args.name)))
            del sources[args.name]
        entries = [
            {"name": source.name, "repo": source.url, "path": source.path, "ref": source.ref}
            for source in sources.values()
        ]
        raw["skills"] = _section(raw, "skills") | {"sources": entries}
    return 0
