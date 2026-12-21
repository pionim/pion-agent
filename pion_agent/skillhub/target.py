"""解析技能源地址、目录与引用。"""

import re
from pathlib import Path
from urllib.parse import urlsplit

from pion_agent.config import SkillSource
from pion_agent.errors import UserFacingError
from pion_agent.gitio import check_ref

_SHORTHAND = re.compile(r"[A-Za-z0-9_.-]+")
_SCP = re.compile(r"git@[^/:]+:(.+)")


def _source_path(value: str) -> str:
    if not value:
        return ""
    check_ref(value)
    parts = value.split("/")
    if (
        value.startswith("/") or "\\" in value
        or any(part.lower() in {"..", ".git"} or part.startswith("-") for part in parts)
    ):
        raise UserFacingError("技能源路径必须是仓库内的相对目录")
    return "/".join(part for part in parts if part not in {"", "."})


def parse_target(text: str, *, path: str | None = None, ref: str | None = None) -> SkillSource:
    check_ref(text)
    inline_path = ""
    inline_ref = None
    scp = _SCP.fullmatch(text)
    local = Path(text)
    if text.startswith(("https://", "ssh://", "file://")):
        try:
            address = urlsplit(text)
        except ValueError:
            raise UserFacingError("技能源地址格式有误") from None
        repo_path = address.path
        if not address.netloc and address.scheme != "file":
            raise UserFacingError("技能源地址缺少主机名")
        url = text
    elif scp:
        url, repo_path = text, scp[1]
    elif local.is_dir():
        url, repo_path = text, str(local.absolute())
    else:
        shorthand, separator, suffix = text.partition("@")
        parts = shorthand.split("/")
        if len(parts) < 2 or any(
            not _SHORTHAND.fullmatch(part) or part in {".", ".."} or part.startswith("-")
            for part in parts[:2]
        ):
            raise UserFacingError("技能源必须是 owner/repo、Git 地址或本地目录")
        repo_path = parts[1]
        url = f"https://github.com/{parts[0]}/{repo_path.removesuffix('.git')}.git"
        inline_path = "/".join(parts[2:])
        inline_ref = check_ref(suffix) if separator else None
    if ".." in repo_path.split("/"):
        raise UserFacingError("技能源地址不能包含 .. 路径段")
    normalized_inline_path = _source_path(inline_path)
    source_path = normalized_inline_path if path is None else _source_path(path)
    source_ref = inline_ref if ref is None else check_ref(ref)
    name = repo_path.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
    if not name:
        raise UserFacingError("技能源地址缺少仓库名")
    if source_path:
        name += "-" + source_path.rsplit("/", 1)[-1]
    return SkillSource(name, url, source_path, source_ref)
