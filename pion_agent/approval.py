import json
import os
import re
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import dropwhile, pairwise, takewhile
from pathlib import Path
from uuid import uuid4

from pion_agent.apikeys import redact_secrets
from pion_agent.channels.base import Button
from pion_agent.config import Config, _string_list, modify_config
from pion_agent.errors import UserFacingError
from pion_agent.gateway import Gateway
from pion_agent.i18n import MESSAGES, Lang, resolve_language, t
from pion_agent.identity import Role
from pion_agent.paths import Home, resolve_home
from pion_agent.prompts_io import Prompter
from pion_agent.skillhub.audit import _display_path
from pion_agent.skillhub.manage import Plan, SkillApproval
from pion_agent.skillhub.review import review_details, review_summary
from pion_agent.tools.registry import ToolContext


@dataclass(frozen=True)
class Risk:
    key: str
    reason: str

    def display_reason(self, lang: Lang) -> str:
        key = f"approval.risk.{self.key}"
        return t(lang, key) if lang == "en" and key in MESSAGES else self.reason


SELF_MODIFY = Risk("self_modify", "修改 Agent 自身的配置或身份")
SKILL_INSTALL = Risk("skill_install", "从网络安装或更新技能，技能会影响 Agent 之后的行为")
PKG_INSTALL = Risk("pkg_install", "安装系统级软件")
_SHELL_COMPLEXITY = Risk("shell_complexity", "命令嵌套超出护栏的检查深度")
_REQUIRED_APPROVAL = {SELF_MODIFY.key, SKILL_INSTALL.key, _SHELL_COMPLEXITY.key}

# 保留运算符和引号信息，只在命令位置解释 shell 关键字。
_Token = tuple[str, bool, bool]
_Scope = tuple[list[_Token], int, bool]
_OPERATOR = re.compile(r"<\(|>\(|[()]|[|&;<>\n]+")
_KEYWORD_PREFIXES = {"if", "then", "else", "elif", "while", "until", "do", "{", "!"}
_MAX_SHELL_DEPTH = 32
_PRIVILEGE_WRAPPERS = {"sudo", "doas"}
_WRAPPER_VALUES = {
    "command": set(), "exec": {"-a"}, "nohup": set(), "time": {"-f", "-o", "--format", "--output"},
    "env": {"-u", "--unset", "-C", "--chdir", "-a", "--argv0"},
    "sudo": {
        "-u", "-g", "-h", "-p", "-C", "-D", "-R", "-r", "-t", "-T", "-U",
        "--user", "--group", "--host", "--prompt", "--close-from", "--chdir", "--chroot",
        "--role", "--type", "--command-timeout", "--other-user",
    },
    "doas": {"-u", "-C"},
    "timeout": {"-k", "-s", "--kill-after", "--signal"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "-p", "-P", "-u", "--class", "--classdata", "--pid", "--pgid", "--uid"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "setsid": set(),
    "watch": {"-n", "--interval"},
}
_APT_VALUES = {"-o", "-c", "--option", "--config-file"}
_SHELL = r"(?:ba|da|z|k)?sh"
_SYSTEM_PATH = re.compile(
    r"^(?:/(?:etc|usr|System)(?:/|$)|/Library/Launch[^/]*(?:/|$)"
    r"|(?:~|\$HOME|\$\{HOME\}|/[^\s]+)/(?:\.ssh/authorized_keys"
    r"|\.(?:bashrc|bash_profile|bash_login|profile|zshrc|zprofile|zshenv|zlogin|kshrc))$)"
)
_SQL = re.compile(
    r"(?:^|;)\s*(?:DROP\s+(?:TABLE|DATABASE)\b|TRUNCATE\b"
    r"|DELETE\s+FROM\b(?![^;]*\bWHERE\b))",
    re.IGNORECASE,
)
_PACKAGE_VERBS = {
    **dict.fromkeys(("apt", "apt-get", "aptitude"), ("install", "upgrade", "dist-upgrade", "full-upgrade")),
    **dict.fromkeys(("dnf", "yum", "zypper"), ("install", "update", "upgrade")),
    "apk": {"add"},
    "snap": {"install"},
    "flatpak": {"install"},
    "brew": {"install", "upgrade", "reinstall"},
    "port": {"install"},
    "pipx": {"install"},
    "playwright": {"install-deps"},
}
_PACKAGE_FLAGS = {
    "pacman": re.compile(r"-S[a-zA-Z]*"),
    "dpkg": re.compile(r"-i|--install"),
    "rpm": re.compile(r"-[vh]*[iU][vh]*|--install|--upgrade"),
}
_PACKAGE_SYSTEM_PATH = re.compile(
    r"^/+(?:bin|sbin|usr|System|Library|opt/(?:homebrew|local)|nix/store)(?:/|$)"
)
_RULES = (
    (Risk("rm_recursive", "递归删除"), re.compile(
        r"^(?:rm (?:.*? )?(?:-[a-zA-Z]*[rR][a-zA-Z]*|--recursive)(?= |$)"
        r"|find .*?(?<!\S)-delete(?= |$)|xargs (?:.* )?(?:\S*/)?rm(?= |$))",
    )),
    (Risk("disk_write", "直接写磁盘或格式化"), re.compile(
        r"^(?:dd (?:.* )?of=/dev/|mkfs(?:\.\w+)?(?: |$))",
    )),
    (Risk("system_file", "改写系统文件"), None),
    (Risk("pipe_to_shell", "下载后直接执行"), None),
    (Risk("privilege", "提权"), re.compile(r"^(?:sudo|su|doas)(?: |$)")),
    (Risk("permission", "大范围改权限或属主"), re.compile(
        r"^(?:chmod|chown) (?:.* )?(?:-[a-zA-Z]*R[a-zA-Z]*|--recursive)(?: |$)"
        r"|^chmod (?:.* )?0?777(?: |$)",
    )),
    (Risk("kill_broad", "批量结束进程"), re.compile(
        r"^(?:killall|pkill)(?: |$)|^kill (?:.* )?-1(?: |$)",
    )),
    (Risk("power", "关机或重启"), re.compile(r"^(?:shutdown|reboot|halt|poweroff)(?: |$)")),
    (Risk("git_destructive", "丢弃 Git 历史或改动"), re.compile(
        r"^git (?:reset (?:.* )?--hard|clean (?:.* )?-[a-zA-Z]*f[a-zA-Z]*"
        r"|push (?:.* )?(?:--force|-f)|branch (?:.* )?-D)(?: |$)",
    )),
    (Risk("db_destructive", "删库或清表"), None),
    (Risk("container_destructive", "清理容器或卷"), re.compile(
        r"^docker (?:system prune|volume rm|rm (?:.* )?(?:--force|-[a-zA-Z]*f[a-zA-Z]*))(?: |$)",
    )),
    (Risk("pkg_remove", "卸载软件包"), re.compile(
        r"^(?:(?:apt|apt-get) (?:remove|purge)|brew uninstall|pip(?:3)? uninstall"
        r"|python(?:3(?:\.\d+)?) -m pip uninstall)(?: |$)",
    )),
    (PKG_INSTALL, None),
    (Risk("fork_bomb", "耗尽系统资源"), None),
    (SELF_MODIFY, None),
)


def _tokens(
    command: str, depth: int, scopes: list[_Scope], *,
    start: int = 0, substitution: bool = False, privileged: bool = False,
) -> int:
    tokens: list[_Token] = []
    scopes.append((tokens, depth, privileged))
    word: list[str] = []
    quote = ""
    quoted = False
    parentheses = 0
    index = start
    while index < len(command):
        char = command[index]
        following = command[index + 1:index + 2]
        if char == quote:
            quote = ""
        elif quote == "'":
            word.append(char)
        elif char == "\\" and (not quote or following in {'$', '`', '"', "\\", "\n"}):
            quoted |= following != "\n"
            if following != "\n":
                word.append(following or char)
            index += 2
            continue
        elif char == "`" or (char == "$" and following == "("):
            if depth >= _MAX_SHELL_DEPTH:
                raise _ShellDepthExceeded
            if char == "`":
                end = _BACKTICK.match(command, index)
                if end is None:
                    break
                script = re.sub(r"\\([\\$`])", r"\1", end[0][1:-1])
                _tokens(script, depth + 1, scopes, privileged=privileged)
                index = end.end()
            else:
                index = _tokens(
                    command, depth + 1, scopes, start=index + 2,
                    substitution=True, privileged=privileged,
                )
            word.append("$()")
            continue
        elif quote:
            word.append(char)
        elif char in {"'", '"'}:
            quote = char
            quoted = True
        elif char == "#" and not word and not quoted:
            newline = command.find("\n", index)
            index = len(command) if newline == -1 else newline
            continue
        elif char.isspace() or char in "|&;()<>":
            if word or quoted:
                tokens.append(("".join(word), False, quoted))
                word.clear()
                quoted = False
            operator = _OPERATOR.match(command, index)
            if operator:
                value = operator[0]
                if value == ")" and substitution and not parentheses:
                    return operator.end()
                if value.endswith("("):
                    parentheses += 1
                elif value == ")" and parentheses:
                    parentheses -= 1
                tokens.append((value, True, False))
                index = operator.end()
                continue
        else:
            word.append(char)
        index += 1
    if word or quoted:
        tokens.append(("".join(word), False, quoted))
    return index


_BACKTICK = re.compile(r"`(?:\\[\s\S]|[^`\\])*`")


class _ShellDepthExceeded(Exception):
    pass


def _commands(tokens: list[_Token]) -> Iterator[tuple[list[_Token], str]]:
    words: list[_Token] = []
    separator = ""
    for token in (*tokens, (";", True, False)):
        value, operator, _ = token
        if operator and any(char in value for char in "|&;()\n") and value != "&>":
            if words:
                yield words, separator
            words = []
            separator = value
        else:
            words.append(token)


def _option_end(
    words: list[str], index: int, value_options: set[str], *, assignments: bool = False,
) -> int:
    while index < len(words):
        arg = words[index]
        if arg == "--":
            return index + 1
        if assignments and (arg == "-" or re.match(r"^[a-zA-Z_]\w*=", arg)):
            index += 1
        elif arg.startswith("-") and arg != "-":
            index += 2 if arg in value_options else 1
        else:
            break
    return min(index, len(words))


def _invocations(tokens: list[_Token]) -> Iterator[tuple[str, list[str]]]:
    index = 0
    while index < len(tokens) and tokens[index][0] in _KEYWORD_PREFIXES and not tokens[index][2]:
        index += 1
    words = [word for word, _, _ in tokens]
    while index < len(words) and re.match(r"^[a-zA-Z_]\w*=", words[index]):
        index += 1
    while index < len(words):
        program = words[index]
        name = Path(program).name
        if name not in _WRAPPER_VALUES:
            yield program, words[index + 1:]
            break
        end = _option_end(words, index + 1, _WRAPPER_VALUES[name], assignments=name in {"env", "sudo"})
        if name == "watch" and not {"-x", "--exec"}.intersection(words[index + 1:end]):
            yield program, words[index + 1:]
            break
        # 包裹程序本身只需保留程序名，长包裹链无需反复复制剩余参数。
        yield program, []
        if name == "command" and any(
            arg.startswith("-") and set(arg[1:]) & {"v", "V"} for arg in words[index + 1:end]
        ):
            break
        index = end + (name == "timeout")


def _shell_script(program: str, args: list[str]) -> str | None:
    if re.fullmatch(_SHELL, program):
        index = 0
        while index < len(args):
            arg = args[index]
            if arg == "--" or not arg.startswith("-") or arg == "-":
                break
            if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", arg):
                return args[index + 1] if index + 1 < len(args) else None
            index += 2 if arg in {"-o", "-O", "--rcfile", "--init-file"} else 1
    if program == "eval":
        return " ".join(args)
    if program == "watch":
        return " ".join(args[_option_end(args, 0, _WRAPPER_VALUES[program]):])
    return None


def _apt_verb(args: list[str]) -> str:
    index = 0
    while index < len(args) and args[index].startswith("-") and args[index] != "--":
        flag = args[index]
        index += 1
        if flag in _APT_VALUES and index < len(args):
            value = args[index]
            index += 1
            if (
                flag in {"-o", "--option"} and "=" not in value
                and index < len(args) and not args[index].startswith("-")
            ):
                index += 1
    if index < len(args) and args[index] == "--":
        index += 1
    return args[index] if index < len(args) else ""


def _installs_package(program: str, args: list[str], *, activated: bool) -> bool:
    name = Path(program).name
    options = list(takewhile(lambda arg: arg != "--", args))
    if name == "pacman" and any(
        _PACKAGE_FLAGS[name].fullmatch(arg) and set(arg[2:]) & set("silgp") for arg in options
    ):
        return False
    if name in _PACKAGE_FLAGS:
        return any(_PACKAGE_FLAGS[name].fullmatch(arg) for arg in options)

    if name in {"apt", "apt-get", "aptitude"}:
        return _apt_verb(args) in _PACKAGE_VERBS[name]
    command = list(dropwhile(lambda arg: arg.startswith("-") and arg != "--", args))
    verb = command[0] if command else ""
    if name in _PACKAGE_VERBS:
        return verb in _PACKAGE_VERBS[name]
    if name in {"npm", "pnpm"}:
        verbs = {"install", "i", "add"} if name == "npm" else {"add"}
        return verb in verbs and bool({"-g", "--global"}.intersection(options))
    if name == "yarn":
        return command[:2] == ["global", "add"]
    if name == "uv":
        return command[:2] == ["tool", "install"] or (
            command[:2] == ["pip", "install"] and "--system" in options
        )
    if name == "npx":
        return command[:2] == ["playwright", "install-deps"]
    if re.fullmatch(r"python(?:\d+(?:\.\d+)?)?", name):
        module = list(dropwhile(
            lambda arg: arg.startswith("-") and arg not in {"-m", "-c", "-", "--"}, args,
        ))
        if module[:3] == ["-m", "playwright", "install-deps"]:
            return True
        if module[:2] != ["-m", "pip"]:
            return False
        return _installs_pip(program, module[2:], activated=activated)
    return bool(re.fullmatch(r"pip(?:\d+(?:\.\d+)?)?", name)) and _installs_pip(
        program, args, activated=activated,
    )


def _installs_pip(program: str, args: list[str], *, activated: bool) -> bool:
    verb = next(dropwhile(lambda arg: arg.startswith("-") and arg != "--", args), "")
    if verb != "install":
        return False
    if "/" not in program:
        return not activated
    return bool(_PACKAGE_SYSTEM_PATH.match(os.path.normpath(program)))


def _market_admin(args: list[str]) -> bool:
    while args:
        flag, equals, _ = args[0].partition("=")
        if len(flag) <= 2 or not "--profile".startswith(flag):
            break
        args = args[1:] if equals else args[2:]
    return (
        bool(args) and args[0] in {"profile", "update", "service"}
        or len(args) >= 2 and args[0] == "skills" and args[1] in {"install", "update", "remove"}
        or args[:3] in (["skills", "sources", "add"], ["skills", "sources", "remove"])
        or args[:2] == ["skills", "grant"] and len(args) >= 3
        and args[2] in {"add", "remove", "set", "unset"}
    )


def _pion_args(call: list[str]) -> list[str]:
    program, *args = call
    if program == "pion-agent":
        return [arg for arg in args if arg != "--"]
    if not re.fullmatch(r"python(?:3(?:\.\d+)?)?", program):
        return []
    options = iter(args)
    for arg in options:
        if not arg.startswith("-") and Path(arg).name == "pion-agent":
            return [item for item in options if item != "--"]
        if not arg.startswith("-") or arg in ("-", "--"):
            break
        for index, flag in enumerate(arg[1:], start=2):
            if flag in "WXm":
                value = arg[index:] or next(options, "")
                if flag == "m":
                    if value in {"pion_agent", "pion_agent.__main__", "pion_agent.cli.main"}:
                        return [item for item in options if item != "--"]
                    return []
                break
            if flag not in "bBdEiIOPqRsStuvx":
                return []
    return []


def _self_modifies(words: list[str], invocations: list[list[str]], home: Home) -> bool:
    roots = {
        str(home.root), str(home.root.absolute()), str(Path.home() / ".pion-agent"),
        "~/.pion-agent", "$HOME/.pion-agent", "${HOME}/.pion-agent",
        "$PION_AGENT_HOME", "${PION_AGENT_HOME}",
    }
    root = "|".join(re.escape(value.rstrip("/")) for value in sorted(roots))
    protected = re.compile(
        rf"(?:^|[=\s])(?:{root})/(?:profiles/[a-z0-9_-]+/)?"
        r"(?:(?:\.env|config\.yaml|api_keys\.json)(?=$|\s)|(?:pairing|cron|plugins)(?=$|[/\s]))"
    )
    return any(protected.search(word) for word in words) or any(
        _market_admin(args) or any(
            word in {"owner", "pairing", "api-keys", "model", "toolsets", "cron", "mcp", "plugins", "kanban"}
            for word in args
        )
        for args in map(_pion_args, invocations)
    )


def _special_matches(
    tokens: list[_Token], invocations: list[list[str]], home: Home,
) -> set[str]:
    matches = set()
    words = [word for word, operator, _ in tokens if not operator]
    redirects = [
        word for (op, operator, _), (word, word_operator, _) in pairwise(tokens)
        if operator and ">" in op and not word_operator
    ]
    if any(re.match(r"/dev/(?:r?disk|sd|vd|hd|xvd|nvme|mmcblk|loop|mapper/)", path)
           for path in redirects):
        matches.add("disk_write")
    destinations = redirects.copy()
    for name, *args in invocations:
        if name == "find" and any(
            option in {"-exec", "-execdir"} and Path(program).name == "rm"
            for option, program in pairwise(args)
        ):
            matches.add("rm_recursive")
        if name == "shred" and any(not arg.startswith("-") or arg == "-" for arg in args):
            matches.add("disk_write")
        if name == "crontab" and "-r" in args:
            matches.add("system_file")
        if name == "git" and args[:1] == ["push"] and any(
            arg == "--force-with-lease" or arg.startswith("--force-with-lease=")
            for arg in args[1:]
        ):
            matches.add("git_destructive")
        if name in {"cp", "install", "ln"}:
            destinations.extend(args[-1:])
        if name in {"mv", "rm", "tee", "touch", "truncate", "chmod", "chown", "dd"}:
            destinations.extend(arg.removeprefix("of=") for arg in args if not arg.startswith("if="))
        if name in {"sed", "perl"} and any(arg.startswith("-i") for arg in args):
            destinations.extend(args)
        bare_sql = name.lower() in {"drop", "delete"} or name == "TRUNCATE"
        if bare_sql and _SQL.search(" ".join([name, *args])):
            matches.add("db_destructive")
        if name in {"psql", "mysql", "sqlite3", "mariadb"} and any(
            _SQL.search(arg) for arg in args
        ):
            matches.add("db_destructive")
    if any(_SYSTEM_PATH.search(path) for path in destinations):
        matches.add("system_file")
    if any(
        operator and op == "<(" and re.fullmatch(_SHELL, Path(before).name)
        and Path(after).name in {"curl", "wget", "base64"}
        for (before, _, _), (op, operator, _), (after, _, _) in zip(tokens, tokens[1:], tokens[2:])
    ):
        matches.add("pipe_to_shell")
    if re.search(r":\(\)\{:\|:&\};:", "".join(
        word if operator or word in {":", "{", "}"} else " " for word, operator, _ in tokens
    )):
        matches.add("fork_bomb")
    if _self_modifies(words, invocations, home):
        matches.add(SELF_MODIFY.key)
    return matches


def _shell_scopes(command: str) -> Iterator[tuple[list[_Token], list[list[str]], set[str], bool]]:
    scopes: list[_Scope] = []
    _tokens(command, 0, scopes)
    for tokens, depth, privileged in scopes:
        invocations = []
        activated = False
        matches: set[str] = set()
        segments = list(_commands(tokens))
        for index, (words, separator) in enumerate(segments):
            if any(char in separator for char in "()") or "||" in separator:
                activated = False
            elevated = privileged
            for program, args in _invocations(words):
                name = Path(program).name
                elevated |= name in _PRIVILEGE_WRAPPERS
                if any(char.isspace() for char in name):
                    continue
                invocations.append([name, *args])
                if _installs_package(program, args, activated=activated):
                    matches.add(PKG_INSTALL.key)
                if index and separator.strip() in {"|", "|&"} and re.fullmatch(_SHELL, name):
                    matches.add("pipe_to_shell")
                script = _shell_script(name, args)
                if script:
                    if depth >= _MAX_SHELL_DEPTH:
                        raise _ShellDepthExceeded
                    _tokens(script, depth + 1, scopes, privileged=elevated)
            following = segments[index + 1][1] if index + 1 < len(segments) else ""
            if (
                words[0][0] in {"source", "."} and len(words) >= 2 and words[1][0].endswith("/activate")
                and not separator.startswith("|")
                and not following.startswith("|") and following.rstrip() != "&"
            ):
                activated = True
        yield tokens, invocations, matches, privileged


def detect(command: str, *, home: Home | None = None) -> Risk | None:
    home = home if home is not None else resolve_home()
    special = set()
    commands = []
    try:
        for tokens, invocations, matches, privileged in _shell_scopes(command):
            # 提权包裹的脚本保留提权分类，审批时仍会检查其中的自身修改。
            if privileged:
                continue
            special.update(_special_matches(tokens, invocations, home))
            special.update(matches)
            commands.extend(" ".join(words) for words in invocations)
    except _ShellDepthExceeded:
        return _SHELL_COMPLEXITY
    for risk, pattern in _RULES:
        if risk.key in special or (pattern and any(pattern.search(text) for text in commands)):
            return risk
    return None


# 轮次的 chat_kind 表示创建来源，批准则跟随实际投递目标。
_cron_delivery: ContextVar[tuple[str | None, Callable[[], bool]] | None] = ContextVar(
    "cron_delivery", default=None,
)


def _append_approval(
    home: Home, request_id: str, action: str, risk: Risk, outcome: str,
    conversation: str, *, skill: dict | None = None,
) -> None:
    entry = {
        "id": request_id,
        "action": action,
        "key": risk.key,
        "conversation": conversation,
        "outcome": outcome,
        "allowed": outcome in {"once", "session", "always", "exempt"},
        "time": datetime.now(UTC).isoformat(),
    }
    if skill is not None:
        entry["skill"] = skill
    path = home.root / "approvals.log"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as log:
            os.fchmod(log.fileno(), 0o600)
            log.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        raise UserFacingError("无法写入审批日志") from None


def record_cli_skill_approval(
    home: Home, plan: Plan, operation: str, summary: str, approved: bool,
) -> SkillApproval:
    approval = SkillApproval(plan, uuid4().hex, "once" if approved else "deny")
    _append_approval(home, approval.id, summary, SKILL_INSTALL, approval.outcome, "cli",
                     skill=review_details(plan, operation))
    return approval


class ApprovalManager:
    def __init__(self, home: Home, config: Config, prompter: Prompter, gateway: Gateway):
        self._home = home
        self._config = config
        self._prompter = prompter
        self._gateway = gateway
        self._session_allow: set[tuple[int, str]] = set()
        self._denials: dict[int, list[str]] = {}

    def take_denials(self, session_id: int) -> list[str]:
        return self._denials.pop(session_id, [])

    def reconfigure(self, config: Config) -> None:
        self._config = config

    async def check(self, ctx: ToolContext, *, action: str, risk: Risk) -> bool:
        if risk.key not in _REQUIRED_APPROVAL:
            try:
                for tokens, invocations, _, _ in _shell_scopes(action):
                    if _self_modifies(
                        [word for word, operator, _ in tokens if not operator], invocations, self._home,
                    ):
                        risk = SELF_MODIFY
                        break
            except _ShellDepthExceeded:
                risk = _SHELL_COMPLEXITY
        _, outcome = await self._check(ctx, action, risk)
        return outcome in {"once", "session", "always", "exempt"}

    async def check_skill(self, ctx: ToolContext, *, plan: Plan, operation: str) -> SkillApproval:
        lang = resolve_language(self._config.language)
        summary = review_summary(plan, operation, lang, compact=True)
        details = review_details(plan, operation, lambda value: self._redact(_display_path(value), ctx))
        request_id, outcome = await self._check(ctx, summary, SKILL_INSTALL, skill=details)
        return SkillApproval(plan, request_id, outcome)

    async def _check(
        self, ctx: ToolContext, action: str, risk: Risk, *, skill: dict | None = None,
    ) -> tuple[str, str]:
        request_id = uuid4().hex
        if skill is not None:
            lang = resolve_language(self._config.language)
            action = f"{t(lang, 'skills.review_id', id=request_id)}\n{action}"
        outcome = "cancelled"
        try:
            outcome = await self._decide(ctx, action, risk)
        finally:
            if ctx.turn.mode == "cron" and outcome in {"deny", "timeout", "undeliverable"}:
                lang = resolve_language(self._config.language)
                self._denials.setdefault(ctx.session_id, []).append(
                    t(lang, f"approval.cron_{outcome}", action=self._redact(action, ctx)),
                )
            _append_approval(
                self._home, request_id, self._redact(action, ctx), risk, outcome,
                ctx.turn.conversation_key, skill=skill,
            )
        return request_id, outcome

    def session_allowed(self, session_id: int, key: str) -> bool:
        return key not in _REQUIRED_APPROVAL and (session_id, key) in self._session_allow

    async def _decide(self, ctx: ToolContext, action: str, risk: Risk) -> str:
        if ctx.cancel.is_set():
            return "cancelled"
        required = risk.key in _REQUIRED_APPROVAL
        if not required and (
            self._config.approvals_mode == "off"
            or risk.key in self._config.approvals_always_allow
            or self.session_allowed(ctx.session_id, risk.key)
        ):
            return "exempt"
        current = (ctx.turn.channel, ctx.turn.chat_id)
        cron = ctx.turn.mode == "cron"
        direct = not cron and ctx.turn.role is Role.OWNER and self._prompter.can_prompt(current[0])
        lang = resolve_language(self._config.language)
        choices = ("once", "session", "always", "deny") if direct and not required else ("once", "deny")
        options = tuple(Button(t(lang, f"approval.{choice}"), choice) for choice in choices)
        shown = self._redact(action, ctx)
        if len(shown) > 500 and risk != SKILL_INSTALL:
            shown = shown[:500] + t(lang, "approval.truncated")
        reason = self._redact(risk.display_reason(lang), ctx)
        prompt = t(lang, "approval.request", action=shown, reason=reason)
        if direct:
            answer = await self._prompter.ask(
                current, prompt, (options,), timeout=self._config.approvals_timeout,
                owner_only=True, cancel=ctx.cancel,
            )
        else:
            prompt += t(lang, "approval.sender", name=ctx.turn.sender_name)
            home = self._gateway.home_chat()
            targets = []
            if cron:
                delivery = _cron_delivery.get()
                kind = ctx.turn.chat_kind if delivery is None else delivery[0]
                if delivery is None or delivery[1]():
                    targets.append(current)
                # 受限用户自己无权批准，他创建的任务同样要送到主对话。
                if home is not None and (
                    kind in (None, "group") or ctx.turn.role is not Role.OWNER
                ):
                    targets.append(home)
            elif home is not None:
                targets.append(home)
            if self._prompter.can_prompt("local"):
                targets.append(("local", "local"))
            answer = await self._prompter.ask_first(
                tuple(dict.fromkeys(targets)), prompt, (options,),
                timeout=self._config.approvals_timeout, owner_only=True, cancel=ctx.cancel,
            )
        if ctx.cancel.is_set():
            return "cancelled"
        if answer.kind != "button":
            return answer.kind
        if not any(button.data == answer.value for button in options):
            return "deny"
        if answer.value == "session":
            self._session_allow.add((ctx.session_id, risk.key))
        if answer.value == "always":
            try:
                def add_key(current):
                    existing = _string_list([] if current is None else current, "approvals.always_allow")
                    return list(dict.fromkeys((*existing, risk.key)))

                keys = modify_config(self._home, "approvals.always_allow", add_key)
            except UserFacingError:
                return "config_error"
            self._config = replace(self._config, approvals_always_allow=tuple(keys))
        return answer.value

    @staticmethod
    def _redact(action: str, ctx: ToolContext) -> str:
        return redact_secrets(action, ctx.redaction_values)
