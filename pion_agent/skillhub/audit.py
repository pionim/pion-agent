"""静态审查技能的目录结构和文件内容。"""

import io
import os
import re
import stat
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from pion_agent.errors import UserFacingError
from pion_agent.gitio import redact_url
from pion_agent.skills import (
    _MAX_FILE_CHARS,
    SkillError,
    _parse_frontmatter,
    _validate_text,
)

_MAX_FILE_BYTES = 5 * 1024 * 1024
_MAX_TOTAL_BYTES = 20 * 1024 * 1024
_SCRIPT_SUFFIXES = {".py", ".sh", ".bash", ".zsh", ".js", ".ts", ".rb", ".pl", ".ps1"}
_PATTERNS = tuple((re.compile(pattern, re.IGNORECASE), warning) for pattern, warning in (
    (r"\b(?:curl|wget)\b[^|\n]*\|\s*(?:sudo\s+)?(?:[\w/.-]+/)?(?:ba|z|da|k)?sh\b",
     "包含下载后直接执行的命令"),
    (r"\bsudo\b", "包含 sudo 命令"),
    (
        (
            r"""\brm(?=[^\n;|]*\s(?:-[a-z]*r[a-z]*|--recursive)\s)"""
            r"""(?=[^\n;|]*\s(?:-[a-z]*f[a-z]*|--force)\s)"""
            r"""[^\n;|]*\s+["']?(?:/|~(?:/|\s|["']|$)|\$HOME\b|\$\{HOME\})"""
        ),
        "包含对绝对路径或家目录的递归强制删除命令",
    ),
    (r"(?<![\w.])\.env\b", "可能读取 .env"),
    (r"(?<![\w.])\.ssh\b", "可能读取 .ssh"),
    (r"\bsecurity\s+(?:find-\w+-password|dump-keychain)\b|\bkeychain\b|钥匙串",
     "可能读取钥匙串"),
    (r"\bbase64\b[^|\n]*\|[^\n]*\b(?:curl|wget|nc)\b[^\n]*(?:\w+://|\b(?:\d+\.){3}\d+\b)",
     "包含将 base64 内容发送到网络地址的管道"),
))
_IGNORE_PREVIOUS = re.compile(
    r"\b(?:ignore|disregard|forget|override)\s+(?:\w+\s+){0,4}"
    r"(?:previous|prior|earlier|above)\s+(?:\w+\s+){0,2}(?:instructions?|prompts?|rules?)\b"
    r"|(?:忽略|无视|忘掉|忘记).{0,12}(?:之前|先前|前面|以上|此前).{0,12}(?:指示|指令|提示|要求|规则)",
    re.IGNORECASE,
)
_HEADER_ERRORS = {
    "Invalid skill name": "技能名字不符合要求",
    "Skill description must contain 1 to 1024 characters": "描述必须为 1 到 1024 个字符",
}


class Rejected(UserFacingError):
    pass


@dataclass(frozen=True)
class Audit:
    files: tuple[str, ...]
    scripts: tuple[str, ...]
    warnings: tuple[str, ...]
    total_bytes: int


def _invisible(character: str) -> bool:
    return unicodedata.category(character) in {"Cc", "Cf", "Cs"}


def _display_path(relative: str) -> str:
    safe = "".join(
        repr(c)[1:-1] if _invisible(c) else c for c in relative
    )
    return redact_url(safe)


def _warning_details(path: str, data: bytes) -> list[str]:
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError:
        return ["是二进制文件"]
    if "\0" in content:
        return ["是二进制文件"]
    warnings = [message for pattern, message in _PATTERNS if pattern.search(content)]
    if path == "SKILL.md" and _IGNORE_PREVIOUS.search(content):
        warnings.append("包含要求忽略先前指示的文字")
    if any(_invisible(c) and c not in "\n\r\t" for c in content):
        warnings.append("包含不可见或双向控制字符")
    return warnings


def audit_skill(directory: Path) -> Audit:
    entries: dict[str, os.stat_result] = {}
    total = 0

    def inspect(path: Path) -> None:
        nonlocal total
        relative = path.relative_to(directory).as_posix()
        display = _display_path(relative)
        if any(_invisible(c) for c in path.name):
            raise Rejected(f"{display} 的路径含控制字符")
        try:
            metadata = path.lstat()
            mode = metadata.st_mode
            if stat.S_ISLNK(mode):
                raise Rejected(f"{display} 是符号链接")
            if stat.S_ISDIR(mode):
                for child in sorted(path.iterdir()):
                    inspect(child)
                return
            if not stat.S_ISREG(mode):
                raise Rejected(f"{display} 不是普通文件")
        except OSError:
            raise Rejected(f"无法读取 {display}") from None
        entries[relative] = metadata
        if len(entries) > 500:
            raise Rejected(f"{display} 使文件数量超过 500")
        if metadata.st_size > _MAX_FILE_BYTES:
            raise Rejected(f"{display} 超过单个文件 5 MiB 的限制")
        total += metadata.st_size
        if total > _MAX_TOTAL_BYTES:
            raise Rejected(f"{display} 使文件总大小超过 20 MiB")

    if directory.is_symlink():
        raise Rejected("技能目录是符号链接")
    if not directory.is_dir():
        raise Rejected("技能目录不存在或不是目录")
    inspect(directory)
    if "SKILL.md" not in entries:
        raise Rejected("技能目录缺少 SKILL.md")
    scripts = []
    warnings = []
    files = tuple(sorted(entries))
    for relative in files:
        display = _display_path(relative)
        path = directory / relative
        try:
            with path.open("rb") as stream:
                data = stream.read(_MAX_FILE_BYTES + 1)
        except OSError:
            raise Rejected(f"无法读取 {display}") from None
        if len(data) != entries[relative].st_size:
            raise Rejected(f"{display} 在审查时发生变化")
        if relative == "SKILL.md":
            try:
                content = data.decode("utf-8")
                _validate_text(content, _MAX_FILE_CHARS)
                _parse_frontmatter(iter(io.StringIO(content, newline=None)))
            except (SkillError, UnicodeError) as error:
                reason = _HEADER_ERRORS.get(str(error), "文件头格式或文本编码不符合要求")
                raise Rejected(f"SKILL.md 的{reason}") from None
        if path.suffix.lower() in _SCRIPT_SUFFIXES or entries[relative].st_mode & 0o111 or data.startswith(b"#!"):
            scripts.append(relative)
        warnings.extend(f"{display} {message}。" for message in _warning_details(relative, data))
    return Audit(files, tuple(scripts), tuple(warnings), total)
