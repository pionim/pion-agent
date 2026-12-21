import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from pion_agent.errors import UserFacingError

DEFAULT_PROFILE = "default"
PROFILE_NAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


@dataclass(frozen=True)
class Home:
    root: Path
    profile: str

    @property
    def cache_dir(self) -> Path:
        return self.root / "cache"

    @property
    def base_root(self) -> Path:
        return self.root if self.profile == DEFAULT_PROFILE else self.root.parent.parent

    @property
    def kanban_dir(self) -> Path:
        return self.base_root / "kanban"

    @property
    def config_file(self) -> Path:
        return self.root / "config.yaml"

    @property
    def console_socket(self) -> Path:
        path = self.root / "run" / "console.sock"
        if len(os.fsencode(path.absolute())) <= 100:
            return path
        digest = sha256(os.fsencode(self.root.resolve())).hexdigest()[:16]
        directory = f"pion-agent-{os.getuid()}"
        path = Path(tempfile.gettempdir()) / directory / f"{digest}.sock"
        if len(os.fsencode(path.absolute())) > 100:
            path = Path("/tmp") / directory / f"{digest}.sock"
        return path

    @property
    def env_file(self) -> Path:
        return self.root / ".env"

    @property
    def api_keys_file(self) -> Path:
        return self.root / "api_keys.json"

    @property
    def soul_file(self) -> Path:
        return self.root / "SOUL.md"

    @property
    def state_db(self) -> Path:
        return self.root / "state.db"

    @property
    def pairing_dir(self) -> Path:
        return self.root / "pairing"

    @property
    def inbox_dir(self) -> Path:
        return self.root / "inbox"

    @property
    def outbox_dir(self) -> Path:
        return self.root / "outbox"

    @property
    def browser_dir(self) -> Path:
        return self.root / "browser"

    @property
    def browser_state_file(self) -> Path:
        return self.browser_dir / "state.json"

    @property
    def memories_dir(self) -> Path:
        return self.root / "memories"

    @property
    def memory_file(self) -> Path:
        return self.memories_dir / "MEMORY.md"

    @property
    def user_file(self) -> Path:
        return self.memories_dir / "USER.md"

    @property
    def skills_dir(self) -> Path:
        return self.root / "skills"

    @property
    def plugins_dir(self) -> Path:
        return self.root / "plugins"

    @property
    def cron_dir(self) -> Path:
        return self.root / "cron"

    @property
    def lock_file(self) -> Path:
        return self.root / "gateway.lock"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    def platform_dir(self, name: str) -> Path:
        return self.root / "platforms" / name

    def ensure(self) -> None:
        for directory in (
            self.root,
            self.pairing_dir,
            self.inbox_dir,
            self.outbox_dir,
            self.memories_dir,
            self.skills_dir,
            self.plugins_dir,
            self.cron_dir,
            self.logs_dir,
            self.platform_dir("pion"),
            self.platform_dir("telegram"),
            self.platform_dir("feishu"),
        ):
            _mkdir_private(directory)


def _mkdir_private(directory: Path) -> None:
    # Path.mkdir(parents=True) 会用默认权限创建中间目录。
    if not directory.parent.is_dir():
        _mkdir_private(directory.parent)
    directory.mkdir(mode=0o700, exist_ok=True)


def resolve_home(profile: str | None = None, env: Mapping[str, str] | None = None) -> Home:
    env = os.environ if env is None else env
    if profile is None:
        profile = env.get("PION_AGENT_PROFILE", DEFAULT_PROFILE)
    if PROFILE_NAME_PATTERN.fullmatch(profile) is None:
        raise UserFacingError(
            f"profile 名只能包含小写字母、数字、连字符和下划线，且以字母或数字开头：{profile}"
        )

    configured_root = env.get("PION_AGENT_HOME")
    root = Path.home() / ".pion-agent" if configured_root is None else Path(configured_root)
    if profile != DEFAULT_PROFILE:
        root = root / "profiles" / profile
    return Home(root=root, profile=profile)
