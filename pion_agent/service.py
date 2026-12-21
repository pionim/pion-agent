import fcntl
import json
import os
import plistlib
import re
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from xml.parsers.expat import ExpatError

from pion_agent.apikeys import redact_secrets
from pion_agent.config import load_config, load_env_file, resolve_chat_models
from pion_agent.errors import UserFacingError
from pion_agent.paths import Home, _mkdir_private, resolve_home

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess]


@dataclass(frozen=True)
class ServiceSpec:
    profile: str
    label: str
    unit_path: Path
    kind: Literal["launchd", "systemd"]


def service_spec(
    home: Home, *, platform: str = sys.platform, user_home: Path | None = None,
) -> ServiceSpec:
    profile = resolve_home(home.profile, env={}).profile
    label = f"com.pion-agent.{profile}"
    root = Path.home() if user_home is None else user_home
    if platform == "darwin":
        return ServiceSpec(profile, label, root / "Library/LaunchAgents" / f"{label}.plist",
                           "launchd")
    if platform == "linux":
        path = root / ".config/systemd/user" / f"pion-agent-{profile}.service"
        return ServiceSpec(profile, label, path, "systemd")
    raise UserFacingError("这个系统不支持安装后台服务")


def _environment(env: Mapping[str, str] | None) -> dict[str, str]:
    env = os.environ if env is None else env
    values = {"PATH": env.get("PATH", os.defpath), "PYTHONUNBUFFERED": "1"}
    if "PION_AGENT_HOME" in env:
        # launchd 启动时会先切换工作目录，确保相对路径仍指向安装时的主目录。
        values["PION_AGENT_HOME"] = str(Path(env["PION_AGENT_HOME"]).absolute())
    return values


def render_launchd(
    home: Home, spec: ServiceSpec, *, python: str = sys.executable,
    env: Mapping[str, str] | None = None,
) -> bytes:
    log = str(home.logs_dir.absolute() / "service.log")
    return plistlib.dumps({
        "Label": spec.label,
        "ProgramArguments": [python, "-m", "pion_agent", "--profile", spec.profile, "run"],
        "EnvironmentVariables": _environment(env),
        "WorkingDirectory": str(home.root.absolute()),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 30,
        "ProcessType": "Background",
        "StandardOutPath": log,
        "StandardErrorPath": log,
    })


def _systemd_quote(value: str) -> str:
    # 单元文件使用 C 风格的转义，并会展开 % 标记。
    escapes = {"\\": r"\\", '"': r'\"', "\n": r"\n", "\r": r"\r", "\t": r"\t"}
    escaped = "".join(escapes.get(char, char) for char in value)
    return '"' + escaped.replace("%", "%%") + '"'


def render_systemd(
    home: Home, spec: ServiceSpec, *, python: str = sys.executable,
    env: Mapping[str, str] | None = None,
) -> str:
    # : 禁用 ExecStart 的环境变量展开，保留解释器路径里的美元符号。
    executable = _systemd_quote(f":{python}" if "$" in python else python)
    environment = "\n".join(
        f"Environment={_systemd_quote(f'{key}={value}')}"
        for key, value in _environment(env).items()
    )
    return (
        "[Unit]\n"
        f"Description=pion-agent ({spec.profile})\n"
        "StartLimitIntervalSec=300\n"
        "StartLimitBurst=5\n\n"
        "[Service]\n"
        f"ExecStart={executable} -m pion_agent --profile {spec.profile} run\n"
        f"{environment}\n"
        "StandardOutput=journal\n"
        "StandardError=journal\n"
        "Restart=on-failure\n"
        "RestartSec=10\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _target(spec: ServiceSpec) -> str:
    return f"{_domain()}/{spec.label}"


def _systemctl(*args: str) -> list[str]:
    return ["systemctl", "--user", *args]


def _output(value: str | bytes | None) -> str:
    return value.decode(errors="replace") if isinstance(value, bytes) else value or ""


def _checked(runner: Runner, args: Sequence[str], secrets: Mapping[str, str]) -> None:
    result = runner(args)
    if result.returncode:
        lines = (_output(result.stderr).strip() or _output(result.stdout).strip()).splitlines()
        detail = lines[-1] if lines else f"退出码 {result.returncode}"
        detail = redact_secrets(detail, secrets.values())
        raise UserFacingError(f"{args[0]} 执行失败：{detail}")


def _manager_state(spec: ServiceSpec, runner: Runner) -> tuple[bool, int | None]:
    if spec.kind == "launchd":
        result = runner(["launchctl", "print", _target(spec)])
        if result.returncode:
            return False, None
        match = re.search(r"^\s*pid = ([1-9][0-9]*)\s*$", _output(result.stdout), re.MULTILINE)
        return True, int(match[1]) if match else None

    result = runner(_systemctl("show", "--property=MainPID", spec.unit_path.name))
    match = re.search(r"^MainPID=([1-9][0-9]*)$", _output(result.stdout), re.MULTILINE)
    return result.returncode == 0, int(match[1]) if result.returncode == 0 and match else None


def _gateway_owner(home: Home) -> tuple[bool, int | None]:
    # 读取实际锁状态，不能把正常退出后留下的 PID 当作运行中的进程。
    try:
        fd = os.open(home.lock_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                value = os.pread(lock.fileno(), 32, 0).strip()
                return True, int(value) if value.isdigit() and int(value) > 0 else None
    except FileNotFoundError:
        pass
    except OSError:
        raise UserFacingError("无法检查网关进程锁，请检查主目录权限") from None
    return False, None


def _write_unit(path: Path, content: bytes) -> None:
    _mkdir_private(path.parent)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(content)
            os.fchmod(file.fileno(), 0o644)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def install(home: Home, *, runner: Runner, platform=sys.platform, user_home=None) -> ServiceSpec:
    spec = service_spec(home, platform=platform, user_home=user_home)
    secrets = load_env_file(home)
    try:
        resolve_chat_models(load_config(home), secrets | _environment(None))
    except UserFacingError as error:
        if "pion-agent setup" in str(error):
            raise
        raise UserFacingError(f"{error}，请运行 pion-agent setup") from None

    locked, owner = _gateway_owner(home)
    loaded, pid = False, None
    # systemd 首次安装不查询；已有单元时要知道它是否在运行，重写后才能重启。
    if spec.kind == "launchd" or locked or spec.unit_path.is_file():
        loaded, pid = _manager_state(spec, runner)
    if locked and (owner is None or owner != pid):
        raise UserFacingError("请先停止前台运行的网关，再安装后台服务")

    try:
        if spec.kind == "launchd":
            _mkdir_private(home.logs_dir)
            log = home.logs_dir / "service.log"
            os.close(os.open(
                log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600,
            ))
            content = render_launchd(home, spec)
        else:
            content = render_systemd(home, spec).encode()
        _write_unit(spec.unit_path, content)
        try:
            if spec.kind == "launchd":
                if loaded:
                    _checked(runner, ["launchctl", "bootout", _target(spec)], secrets)
                _checked(runner, ["launchctl", "bootstrap", _domain(), str(spec.unit_path)], secrets)
            else:
                _checked(runner, _systemctl("daemon-reload"), secrets)
                try:
                    _checked(runner, _systemctl("enable", "--now", spec.unit_path.name), secrets)
                except UserFacingError:
                    # enable 可能已创建启用链接，直到启动阶段才失败。
                    runner(_systemctl("disable", "--now", spec.unit_path.name))
                    raise
        except UserFacingError:
            spec.unit_path.unlink(missing_ok=True)
            if spec.kind == "systemd":
                runner(_systemctl("daemon-reload"))
            raise
        if spec.kind == "systemd" and pid is not None:
            # enable --now 不会重启已在运行的服务，新单元要重启才生效。
            # 重启失败时保留已写入并启用的单元，让用户查明原因后重试。
            try:
                _checked(runner, _systemctl("restart", spec.unit_path.name), secrets)
            except UserFacingError as error:
                raise UserFacingError(
                    f"后台服务已更新，但重启失败：{error}。"
                    f"请运行 pion-agent --profile {spec.profile} service restart 重试，"
                    f"或用 journalctl --user-unit {spec.unit_path.name} 查看日志"
                ) from None
    except OSError:
        raise UserFacingError("无法写入或删除后台服务单元文件，请检查文件权限") from None
    return spec


def uninstall(home: Home, *, runner: Runner, platform=sys.platform, user_home=None) -> bool:
    spec = service_spec(home, platform=platform, user_home=user_home)
    if not spec.unit_path.is_file():
        return False
    secrets = load_env_file(home)
    if spec.kind == "launchd":
        _checked(runner, ["launchctl", "bootout", _target(spec)], secrets)
    else:
        _checked(runner, _systemctl("disable", "--now", spec.unit_path.name), secrets)
    try:
        spec.unit_path.unlink(missing_ok=True)
    except OSError:
        raise UserFacingError("无法删除后台服务单元文件，请检查文件权限") from None
    if spec.kind == "systemd":
        _checked(runner, _systemctl("daemon-reload"), secrets)
    return True


def _unit_python(spec: ServiceSpec) -> str | None:
    try:
        if spec.kind == "launchd":
            arguments = plistlib.loads(spec.unit_path.read_bytes())["ProgramArguments"]
            return arguments[0] if isinstance(arguments, list) else None
        for line in spec.unit_path.read_text().splitlines():
            if line.startswith("ExecStart="):
                command = line.removeprefix("ExecStart=").lstrip()
                if command.startswith('"'):
                    executable, _ = json.JSONDecoder().raw_decode(command)
                else:
                    executable = shlex.split(command)[0]
                return executable.removeprefix(":").replace("%%", "%")
    except (OSError, ValueError, KeyError, TypeError, IndexError, ExpatError,
            plistlib.InvalidFileException):
        pass
    return None


def status(home: Home, *, runner: Runner, platform=sys.platform, user_home=None) -> dict:
    spec = service_spec(home, platform=platform, user_home=user_home)
    installed = spec.unit_path.is_file()
    _, pid = _manager_state(spec, runner) if installed else (False, None)
    python = _unit_python(spec) if installed else None
    return {
        "installed": installed, "running": pid is not None, "pid": pid,
        "stale": installed and (python != sys.executable or not Path(sys.executable).is_file()),
    }


def control(
    home: Home, action: Literal["start", "stop", "restart"], *, runner: Runner,
    platform=sys.platform, user_home=None,
) -> None:
    spec = service_spec(home, platform=platform, user_home=user_home)
    if not spec.unit_path.is_file():
        raise UserFacingError("尚未安装后台服务，请先运行 service install")
    if spec.kind == "systemd":
        args = _systemctl(action, spec.unit_path.name)
    elif action == "stop":
        args = ["launchctl", "kill", "SIGTERM", _target(spec)]
    else:
        args = ["launchctl", "kickstart", *(["-k"] if action == "restart" else []), _target(spec)]
    _checked(runner, args, load_env_file(home))


def is_installed(profile: str, *, platform=sys.platform, user_home=None, env=None) -> bool:
    if platform not in {"darwin", "linux"}:
        return False
    if user_home is None and env is not None and "HOME" in env:
        user_home = Path(env["HOME"])
    return service_spec(
        resolve_home(profile, env=env), platform=platform, user_home=user_home,
    ).unit_path.is_file()
