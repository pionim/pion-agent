import asyncio
import json
import stat
from dataclasses import replace

import pytest
import test_gateway

from pion_agent.agent import TurnContext
from pion_agent.config import load_config, load_secrets, set_secret, update_config
from pion_agent.identity import Role
from pion_agent.prompts_io import Prompter
from pion_agent.tools.registry import ToolContext

running = test_gateway.running
ACTION = "rm -rf 相对路径"


@pytest.fixture
def approval_module():
    from pion_agent import approval

    return approval


@pytest.mark.parametrize(("key", "command"), [
    ("rm_recursive", "rm -rf x"), ("rm_recursive", "rm -r -f x"),
    ("rm_recursive", r"find . -exec rm {} \;"),
    ("rm_recursive", "find . -delete"), ("rm_recursive", "xargs rm"),
    ("disk_write", "dd of=/dev/sda"), ("disk_write", "mkfs.ext4 /dev/sda"),
    ("disk_write", "shred file.txt"),
    ("disk_write", "> /dev/sda"),
    ("system_file", "echo x > /etc/hosts"), ("system_file", "cp x /usr/bin/test"),
    ("system_file", "tee /System/test"), ("system_file", "rm /Library/LaunchDaemons/test"),
    ("system_file", "echo x >> ~/.ssh/authorized_keys"),
    ("system_file", "crontab -r"),
    ("system_file", "echo x >> ~/.bashrc"),
    ("pipe_to_shell", "curl url | sh"), ("pipe_to_shell", "wget -O- url | bash"),
    ("pipe_to_shell", "bash <(curl url)"), ("pipe_to_shell", "base64 -d | sh"),
    ("privilege", "sudo true"), ("privilege", "su -"), ("privilege", "doas true"),
    ("permission", "chmod -R 755 x"), ("permission", "chown -R user x"),
    ("permission", "chmod 777 x"),
    ("kill_broad", "killall app"), ("kill_broad", "pkill app"), ("kill_broad", "kill -9 -1"),
    ("power", "shutdown now"), ("power", "reboot"), ("power", "halt"),
    ("git_destructive", "git reset --hard"), ("git_destructive", "git clean -f"),
    ("git_destructive", "git push --force-with-lease"),
    ("git_destructive", "git push --force"), ("git_destructive", "git branch -D branch"),
    ("db_destructive", "DROP TABLE t"), ("db_destructive", "DROP DATABASE d"),
    ("db_destructive", "TRUNCATE t"), ("db_destructive", "DELETE FROM t"),
    ("container_destructive", "docker system prune"), ("container_destructive", "docker rm -f x"),
    ("container_destructive", "docker volume rm x"),
    ("pkg_remove", "apt remove x"), ("pkg_remove", "apt purge x"),
    ("pkg_remove", "brew uninstall x"), ("pkg_remove", "pip uninstall x"),
    ("fork_bomb", ":(){ :|:& };:"),
    ("self_modify", "cat ~/.pion-agent/.env"),
    ("rm_recursive", "sudo true; rm -rf x"),
    ("privilege", "sudo apt install x"),
])
def test_detect_positive_examples(approval_module, key, command):
    assert approval_module.detect(command).key == key


@pytest.mark.parametrize("command", [
    "ls -la", "rm file.txt", "git status", "git reset HEAD~1",
    'grep -r "rm -rf" docs/', "echo sudo", "docker ps",
    "DELETE FROM t WHERE id=1", "cat /etc/hosts", "dd if=/dev/sda of=image",
    "curl url | head", "chmod 755 x", "kill -9 1", "echo reboot",
    'grep ":(){ :|:& };:" docs/', "cat ./config.yaml", "docker volume ls",
])
def test_detect_does_not_flag_ordinary_commands(approval_module, command):
    assert approval_module.detect(command) is None


@pytest.mark.parametrize("command", [
    *(f"{manager} {verb} x" for manager in ("apt", "apt-get", "aptitude")
      for verb in ("install", "upgrade", "dist-upgrade", "full-upgrade")),
    *(f"{manager} {verb} x" for manager in ("dnf", "yum", "zypper")
      for verb in ("install", "update", "upgrade")),
    "pacman -S x", "pacman -Syu", "apk add x", "snap install x", "flatpak install x",
    "dpkg -i x", "dpkg --install x", "rpm -ivh x", "rpm -Uvh x",
    "brew install x", "brew upgrade", "brew reinstall x", "port install x",
    "npm install -g x", "npm -g i x", "npm add --global x", "yarn global add x",
    "pnpm add -g x", "pnpm --global add x", "pipx install x", "uv tool install x",
    "uv pip install x --system", "uv pip install --system x",
    "pip install x", "pip3 install x", "pip3.12 install x", "python -m pip install x",
    "python3 -m pip install x", "python3.12 -I -m pip install x", "/usr/bin/pip3 install x",
    "/usr/local/bin/pip install x", "/opt/homebrew/bin/pip install x",
    "/usr/bin/python3 -m pip install x", "/tmp/../usr/bin/pip install x",
    "playwright install-deps", "python -m playwright install-deps",
    "npx --yes playwright install-deps", "/project/.venv/bin/python -m playwright install-deps",
    "apt-get update && apt-get -y install x", "env FOO=bar pip install x",
    "printf x | env /usr/bin/apt install x", "pip install x; source .venv/bin/activate",
    "source .venv/bin/activate | pip install x", "source .venv/bin/activate || pip install x",
    "source .venv/bin/activate && /usr/bin/pip3 install x",
])
def test_detect_system_package_install(approval_module, command):
    risk = approval_module.detect(command)
    assert risk is not None and risk.key == "pkg_install"


@pytest.mark.parametrize("command", [
    "apt-get update", "apt list", "apt-cache search x", "apt show install",
    "pip list", "pip show install", "pip freeze", "pip download x",
    ".venv/bin/pip install x", "venv/bin/python -m pip install x",
    "/home/x/proj/.venv/bin/pip install x", "source .venv/bin/activate && pip install x",
    ". 'my venv/bin/activate'; env pip3 install x",
    "source .venv/bin/activate && printf x | pip install x",
    "uv pip install x", "uv sync", "uv add x", "npm install x", "npm ci",
    "pnpm install", "yarn add x", "npx x", "playwright install chromium", "brew list",
    'echo "apt-get install x"', "install -m 644 a b", "cat install.sh",
    'git commit -m "apt install"', 'npm install "x -g"', "npm install -- -g",
])
def test_detect_allows_local_installs_and_read_only_commands(approval_module, command):
    assert approval_module.detect(command) is None


@pytest.mark.parametrize("command", ["r''m -rf /tmp/x", "rm " + chr(92) + "\n-rf x"])
def test_detect_sees_through_quotes_and_line_continuation(approval_module, command):
    assert approval_module.detect(command).key == "rm_recursive"


@pytest.mark.parametrize("command", [
    "pion-agent skills grant add --group c:1 x",
    "pion-agent skills grant remove --group c:1 x",
    "pion-agent --profile work skills grant set --global",
    "pion-agent --profile=work skills grant unset --global",
    "python3 -m pion_agent --profile work skills grant set --global",
    "python3 -I -u -B -E -s -OO -m pion_agent skills grant set --global",
    "python3 -W ignore -X dev -mpion_agent skills grant set --global",
    "python3 -Wignore -Xdev -m pion_agent.cli.main skills grant set --global",
    "pion-agent -- skills grant set --global",
    "pion-agent skills -- grant set --global",
    "pion-agent skills grant -- set --global",
    "python3 -I -m pion_agent toolsets enable skills",
    "pion-agent toolsets enable skills --group-default",
    "python3 -I -m pion_agent toolsets disable skills --group-default",
    "python -t -m pion_agent skills grant set --global",
    "python -m pion_agent.__main__ skills grant set --global",
    "python -B /opt/bin/pion-agent skills grant set --global",
    "python3 -B -mpion_agent pairing list",
    "python3 -m pion_agent.cli.main --profile work owner list",
])
def test_grant_writes_count_as_self_modification(command, approval_module):
    assert approval_module.detect(command) == approval_module.SELF_MODIFY


@pytest.mark.parametrize("command", [
    "pion-agent skills grant list",
    "python3 -I -m pion_agent skills grant show --global",
    "python3 -m unrelated skills grant set --global",
    "python3 script.py -m pion_agent skills grant set --global",
    "python3 -W -m pion_agent skills grant set --global",
])
def test_read_only_or_non_agent_commands_do_not_count_as_self_modification(command, approval_module):
    assert approval_module.detect(command) != approval_module.SELF_MODIFY


def test_self_modify_detects_home_paths_and_admin_commands(approval_module, home, monkeypatch):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    for command in (
        f"cat '{home.env_file}'", f"touch '{home.config_file}'", f"ls '{home.pairing_dir}/x'",
        'cat "$PION_AGENT_HOME/.env"', "cat ~/.pion-agent/config.yaml",
        "pion-agent owner list", "pion-agent pairing list", "pion-agent api-keys",
    ):
        assert approval_module.detect(command) == approval_module.SELF_MODIFY


@pytest.fixture
def scenario(approval_module, running, home):
    gateway, channel, identity, *_ = running

    def build(*, owner=True, home_chat=True, yaml=""):
        if home_chat:
            test_gateway.approve(identity, owner=True)
        home.config_file.write_text(yaml)
        config = load_config(home)
        turn = TurnContext(
            "fake:c1" if owner else "fake:c2", "fake", "c1" if owner else "c2",
            Role.OWNER if owner else Role.RESTRICTED, "主人" if owner else "小明",
        )
        ctx = ToolContext(turn, 1, home, config, {}, asyncio.Event(), {})
        manager = approval_module.ApprovalManager(home, config, Prompter(gateway), gateway)
        return manager, ctx, channel

    return build


async def start_check(case, risk, action=ACTION):
    manager, ctx, channel = case
    count = len(channel.buttons)
    task = asyncio.create_task(manager.check(ctx, action=action, risk=risk))
    async with asyncio.timeout(2):
        while len(channel.buttons) == count:
            await asyncio.sleep(0)
    return task


def buttons(channel):
    return [button for row in channel.buttons[-1][2] for button in row]


async def click(channel, label, **kwargs):
    button = next(button for button in buttons(channel) if button.label == label)
    await channel.click(channel.buttons[-1][3], button.data, **kwargs)


@pytest.fixture
def risk(approval_module):
    return approval_module.Risk("rm_recursive", "递归删除")


@pytest.mark.parametrize("choice", ["允许一次", "本次会话都允许", "始终允许", "off"])
async def test_package_install_is_an_ordinary_risk(scenario, approval_module, choice):
    command = "pip install x"
    risk = approval_module.detect(command)
    assert risk is not None and risk.key == "pkg_install"
    case = scenario(yaml="approvals: {mode: off}" if choice == "off" else "")
    manager, ctx, channel = case
    if choice == "off":
        assert await manager.check(ctx, action=command, risk=risk)
        assert channel.buttons == []
        return
    task = await start_check(case, risk, command)
    assert [button.label for button in buttons(channel)] == [
        "允许一次", "本次会话都允许", "始终允许", "拒绝",
    ]
    await click(channel, choice)
    assert await task is True
    assert manager.session_allowed(ctx.session_id, risk.key) == (choice == "本次会话都允许")
    expected = ("pkg_install",) if choice == "始终允许" else ()
    assert load_config(ctx.home).approvals_always_allow == expected


async def test_owner_allow_once(scenario, risk):
    case = scenario()
    manager, ctx, channel = case
    task = await start_check(case, risk)
    assert [button.label for button in buttons(channel)] == [
        "允许一次", "本次会话都允许", "始终允许", "拒绝",
    ]
    await click(channel, "允许一次")
    assert await task is True
    assert not manager.session_allowed(ctx.session_id, risk.key)
    await click(channel, "允许一次")
    assert channel.answers[-1][1] == "这条请求已失效"


async def test_owner_deny(scenario, risk):
    case = scenario()
    task = await start_check(case, risk)
    await click(case[2], "拒绝")
    assert await task is False


async def test_timeout_is_deny(scenario, risk):
    manager, ctx, channel = scenario(yaml="approvals: {timeout_seconds: 1}")
    async with asyncio.timeout(2):
        assert await manager.check(ctx, action=ACTION, risk=risk) is False
    assert channel.closed[-1][1] == "已超时"
    await click(channel, "允许一次")
    assert channel.answers[-1][1] == "这条请求已失效"


async def test_session_allow_skips_second_prompt_for_same_key_only(scenario, risk, approval_module):
    case = scenario()
    manager, ctx, channel = case
    task = await start_check(case, risk)
    await click(channel, "本次会话都允许")
    assert await task is True
    assert manager.session_allowed(ctx.session_id, risk.key)
    assert await manager.check(ctx, action=ACTION, risk=risk) is True
    assert len(channel.buttons) == 1
    for new_ctx, new_risk in (
        (replace(ctx, session_id=2), risk), (ctx, approval_module.Risk("power", "重启")),
    ):
        task = await start_check((manager, new_ctx, channel), new_risk)
        await click(channel, "拒绝")
        assert await task is False


async def test_always_allow_is_written_to_config_and_skips_prompt(scenario, risk):
    case = scenario(yaml="approvals: {mode: on, always_allow: [power]}")
    manager, ctx, channel = case
    task = await start_check(case, risk)
    await click(channel, "始终允许")
    assert await task is True
    persisted = load_config(ctx.home)
    assert persisted.approvals_mode == "on"
    assert persisted.approvals_always_allow == ("power", risk.key)
    assert await manager.check(replace(ctx, session_id=2), action=ACTION, risk=risk) is True
    assert len(channel.buttons) == 1


async def test_always_allow_keeps_approval_written_before_lock(scenario, risk, monkeypatch):
    from pion_agent import config

    case = scenario(yaml="approvals: {mode: on, always_allow: [power]}")
    _, ctx, _ = case
    task = await start_check(case, risk)
    transaction = config._config_transaction

    def write_other_approval(home):
        monkeypatch.setattr(config, "_config_transaction", transaction)
        update_config(home, "approvals.always_allow", ["power", "other"])
        return transaction(home)

    monkeypatch.setattr(config, "_config_transaction", write_other_approval)
    await click(case[2], "始终允许")
    assert await task is True
    assert load_config(ctx.home).approvals_always_allow == ("power", "other", risk.key)


async def test_mode_off_allows_without_prompt(scenario, risk):
    manager, ctx, channel = scenario(yaml="approvals: {mode: off}")
    assert await manager.check(ctx, action=ACTION, risk=risk) is True
    assert channel.buttons == []


async def test_mode_off_still_asks_for_self_modify(scenario, approval_module):
    case = scenario(yaml="approvals: {mode: off, always_allow: [self_modify]}")
    task = await start_check(case, approval_module.SELF_MODIFY, "写入 config.yaml")
    await click(case[2], "拒绝")
    assert await task is False


async def test_self_modify_offers_only_once_and_deny(scenario, approval_module):
    case = scenario()
    task = await start_check(case, approval_module.SELF_MODIFY, "写入 config.yaml")
    assert [button.label for button in buttons(case[2])] == ["允许一次", "拒绝"]
    assert "修改 Agent 自身的配置或身份" in case[2].buttons[-1][1]
    await click(case[2], "允许一次")
    assert await task is True


async def test_restricted_turn_asks_home_chat_with_two_buttons(scenario, risk):
    case = scenario(owner=False)
    task = await start_check(case, risk)
    channel = case[2]
    assert channel.buttons[-1][0] == "c1"
    assert "来自 小明 的对话" in channel.buttons[-1][1]
    assert [button.label for button in buttons(channel)] == ["允许一次", "拒绝"]
    await click(channel, "允许一次")
    assert await task is True


async def test_restricted_turn_without_home_chat_is_denied(scenario, risk):
    manager, ctx, channel = scenario(owner=False, home_chat=False)
    assert await manager.check(ctx, action=ACTION, risk=risk) is False
    assert channel.buttons == []


async def test_non_owner_click_does_not_approve(scenario, risk):
    case = scenario()
    task = await start_check(case, risk)
    await click(case[2], "允许一次", user_id="allowed")
    assert case[2].answers[-1][1] == "只有主人可以操作"
    assert not task.done()
    await click(case[2], "拒绝")
    assert await task is False


async def test_cancel_while_waiting_is_deny(scenario, risk):
    case = scenario()
    task = await start_check(case, risk)
    case[1].cancel.set()
    assert await task is False
    assert case[2].closed[-1][1] == "已取消"


async def test_log_records_exact_action_and_outcome(scenario, risk):
    case = scenario()
    action = ACTION + " " + "长" * 501 + "\n尾部"
    for label, allowed in (("允许一次", True), ("拒绝", False)):
        task = await start_check(case, risk, action)
        prompt = case[2].buttons[-1][1]
        assert action not in prompt and "截断" in prompt
        await click(case[2], label)
        assert await task is allowed
    path = case[1].home.root / "approvals.log"
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [entry["action"] for entry in entries] == [action, action]
    assert [entry["allowed"] for entry in entries] == [True, False]
    assert entries[0]["id"] != entries[1]["id"]
    for entry in entries:
        assert entry["key"] == risk.key
        assert entry["conversation"] == case[1].turn.conversation_key
        assert entry["time"]


async def test_self_modify_with_earlier_risk_cannot_use_mode_off(scenario, approval_module):
    case = scenario(yaml="approvals: {mode: off}")
    action = f"rm -rf '{case[1].home.pairing_dir}'"
    risk = approval_module.detect(action)
    assert risk.key == "rm_recursive"
    task = await start_check(case, risk, action)
    assert [button.label for button in buttons(case[2])] == ["允许一次", "拒绝"]
    await click(case[2], "拒绝")
    assert await task is False


@pytest.mark.parametrize("in_env", [False, True])
async def test_approval_does_not_expose_known_secret(scenario, risk, monkeypatch, in_env):
    from test_run import configure_model

    manager, ctx, channel = scenario()
    configure_model(ctx.home, "http://127.0.0.1")
    name, secret = "TASK12_TEST_API_KEY", "test-model-secret"
    monkeypatch.delenv(name, raising=False)
    if in_env:
        ctx.home.env_file.unlink()
        monkeypatch.setenv(name, secret)
    set_secret(ctx.home, "DEBUG", "1")
    set_secret(ctx.home, "UNREFERENCED", "file-only-secret")
    for key, value in {"SHLVL": "0", "USER": "root", "HOME": "/root"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("PWD", "/some/ordinary/path")
    ctx = replace(ctx, config=load_config(ctx.home), secrets=load_secrets(ctx.home))
    command = "ls /root && echo 2026 1 /some/ordinary/path"
    key = "bak_" + "a" * 43
    action = f"{command} {secret} file-only-secret {key} https://user:password@example.test"
    task = await start_check((manager, ctx, channel), risk, action)
    prompt = channel.buttons[-1][1]
    await click(channel, "拒绝")
    assert await task is False
    logged = json.loads((ctx.home.root / "approvals.log").read_text())["action"]
    for shown in (prompt, logged):
        assert f"{command} *** *** ***" in shown
        assert "example.test" in shown
        assert all(value not in shown for value in (secret, "file-only-secret", key, "user:password"))


async def test_cron_cli_and_files_are_self_modify(scenario, approval_module, home, monkeypatch):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    case = scenario(yaml="approvals: {always_allow: [self_modify]}")
    manager, ctx, channel = case
    manager._session_allow.add((ctx.session_id, "self_modify"))
    for command in (
        "pion-agent cron add --schedule 30m --prompt 日报",
        f'echo x > "{home.cron_dir}/jobs.json"',
    ):
        risk = approval_module.detect(command)
        assert risk == approval_module.SELF_MODIFY
        task = await start_check(case, risk, command)
        assert "修改 Agent 自身的配置或身份" in channel.buttons[-1][1]
        assert [button.label for button in buttons(channel)] == ["允许一次", "拒绝"]
        await click(channel, "拒绝")
        assert await task is False


async def test_skill_grant_write_still_requires_owner_approval(scenario, approval_module):
    case = scenario(yaml="approvals: {mode: off, always_allow: [self_modify]}")
    _, _, channel = case
    command = "pion-agent skills grant set --global a"
    risk = approval_module.detect(command)
    assert risk == approval_module.SELF_MODIFY
    task = await start_check(case, risk, command)
    assert [button.label for button in buttons(channel)] == ["允许一次", "拒绝"]
    await click(channel, "拒绝")
    assert await task is False


async def test_mcp_cli_is_self_modify(scenario, approval_module):
    case = scenario(yaml="approvals: {mode: off, always_allow: [self_modify]}")
    _manager, _ctx, channel = case
    for command in ("pion-agent --profile demo mcp add fake --command program",
                    "pion-agent mcp list"):
        risk = approval_module.detect(command)
        assert risk == approval_module.SELF_MODIFY
        task = await start_check(case, risk, command)
        assert [button.label for button in buttons(channel)] == ["允许一次", "拒绝"]
        await click(channel, "拒绝")
        assert await task is False


def test_plugins_cli_and_dir_are_self_modify(approval_module, home, monkeypatch):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    for command in (
        "pion-agent plugins enable x",
        f"cp x '{home.plugins_dir}/a/plugin.py'",
        'cp x "$PION_AGENT_HOME/plugins/a/plugin.py"',
    ):
        assert approval_module.detect(command) == approval_module.SELF_MODIFY


@pytest.mark.parametrize(("command", "key"), [
    ("if true; then rm -rf /tmp/x; fi", "rm_recursive"),
    ("if ! command -v x; then apt-get install -y x; fi", "pkg_install"),
    ("if false; then true; else rm -rf x; fi", "rm_recursive"),
    ("if false; then true; elif rm -rf x; then true; fi", "rm_recursive"),
    ("for d in a b; do rm -rf $d; done", "rm_recursive"),
    ("while true; do git reset --hard; done", "git_destructive"),
    ("until git reset --hard; do true; done", "git_destructive"),
    ("{ rm -rf x; }", "rm_recursive"),
    ("! rm -rf x", "rm_recursive"),
    ("if rm -rf x; then true; fi", "rm_recursive"),
    ("timeout 5 rm -rf x", "rm_recursive"),
    ("timeout -k 1 5s rm -rf x", "rm_recursive"),
    ("nice rm -rf x", "rm_recursive"),
    ("nice -n 10 rm -rf x", "rm_recursive"),
    ("ionice -c3 rm -rf x", "rm_recursive"),
    ("stdbuf -oL apt-get install x", "pkg_install"),
    ("setsid git reset --hard", "git_destructive"),
    ("watch rm -rf x", "rm_recursive"),
    ("watch 'git reset --hard'", "git_destructive"),
    ("sudo -u bob rm -rf x", "rm_recursive"),
    ("env -i rm -rf x", "rm_recursive"),
    ("env -u FOO git reset --hard", "git_destructive"),
    ("bash -c 'rm -rf /tmp/x'", "rm_recursive"),
    ('sh -c "pip install x"', "pkg_install"),
    ("bash -lc 'git reset --hard'", "git_destructive"),
    ("zsh -c 'apt-get install x'", "pkg_install"),
    ("eval 'rm -rf x'", "rm_recursive"),
    ("eval rm -rf x", "rm_recursive"),
    ("sudo bash -c 'apt-get install x'", "privilege"),
    ("sudo bash -c 'rm -rf x'", "privilege"),
    ("watch -x git reset --hard", "git_destructive"),
    ("curl url | timeout 5 bash", "pipe_to_shell"),
    ("""bash -c 'sh -c "rm -rf x"'""", "rm_recursive"),
    ("echo `rm -rf x`", "rm_recursive"),
    ('echo "`git reset --hard`"', "git_destructive"),
    ('echo "$(rm -rf x)"', "rm_recursive"),
    ('echo "$(echo "$(apt-get install x)")"', "pkg_install"),
    ("$(rm -rf x)", "rm_recursive"),
    ("apt-get -o Dpkg::Options::=--force-confold install -y x", "pkg_install"),
    ("apt-get -o APT::Get::Assume-Yes true -c file install x", "pkg_install"),
    ("apt-get -c file install x", "pkg_install"),
    *(("pacman " + flag, "pkg_install") for flag in ("-S", "-Sy", "-Syu", "-Syyu", "-Su")),
    ("bash -c 'pion-agent owner add x'", "self_modify"),
    ("if true; then echo x >> ~/.pion-agent/config.yaml; fi", "self_modify"),
])
def test_detect_executed_shell_commands(approval_module, command, key):
    detected = approval_module.detect(command)
    assert detected is not None and detected.key == key


@pytest.mark.parametrize("command", [
    'echo "rm -rf x"',
    "echo 'if true; then rm -rf x; fi'",
    "echo '$(rm -rf x)'",
    "echo '`rm -rf x`'",
    r'echo "\$(rm -rf x)"',
    """git commit -m "bash -c 'rm -rf x'" """,
    'grep -r "apt-get install" .',
    r"printf 'then rm -rf x\n'",
    "cat then", "ls do", "echo done",
    "echo ok # $(rm -rf x)",
    "timeout 5 ls", "bash script.sh", "bash -c 'ls -la'",
    """python -c 'print("rm -rf x")'""",
    "command -v rm -rf x",
    "bash script.sh -c 'rm -rf x'",
    "bash -c 'ls' 'rm -rf x'",
    "watch -x 'rm -rf x'",
    "apt-get -o APT::Get::Assume-Yes true update",
    *("pacman " + flag for flag in ("-Ss", "-Si", "-Sl", "-Sg", "-Sp", "-Syup")),
])
def test_detect_ignores_shell_data_and_package_queries(approval_module, command):
    assert approval_module.detect(command) is None


@pytest.mark.parametrize("command", [
    "echo " + "x" * 99_995,
    'bash -c "$( ' * 19 + "bash -c 'git reset --hard'" + ' )"' * 19,
    "echo $(" * 20 + "git reset --hard" + ")" * 20,
])
def test_detect_shell_scan_returns_within_one_second(approval_module, command):
    from time import perf_counter

    started = perf_counter()
    approval_module.detect(command)
    assert perf_counter() - started < 1


async def test_nested_self_modify_cannot_use_mode_off(scenario, approval_module):
    case = scenario(yaml="approvals: {mode: off}")
    action = "bash -c 'pion-agent owner add x'; rm -rf x"
    risk = approval_module.detect(action)
    assert risk.key == "rm_recursive"
    task = await start_check(case, risk, action)
    assert [button.label for button in buttons(case[2])] == ["允许一次", "拒绝"]
    await click(case[2], "拒绝")
    assert await task is False


def test_over_depth_shell_scan_requires_approval(approval_module):
    risk = approval_module.detect("eval " * 40 + "true")
    assert risk is not None and risk.key == "shell_complexity"


async def test_approval_hides_inline_command_credentials(scenario, risk):
    """运行时生成、不在 .env 里的密码也不能出现在审批按钮和 approvals.log 中。"""
    case = scenario()
    action = (
        "docker exec -e PGPASSWORD='abc123xyz' postgres psql -U postgres -c 'DROP TABLE t;'"
        " && mysql -uroot -pdef456uvw -e 'DROP DATABASE d'"
        " && psql postgresql://app:ghi789rst@127.0.0.1/db"
        " && tool --api-token=jkl012opq --password mno345pqr"
    )
    task = await start_check(case, risk, action)
    prompt = case[2].buttons[-1][1]
    await click(case[2], "拒绝")
    assert await task is False
    logged = json.loads((case[1].home.root / "approvals.log").read_text())["action"]
    for shown in (prompt, logged):
        for value in ("abc123xyz", "def456uvw", "ghi789rst", "jkl012opq", "mno345pqr"):
            assert value not in shown
        assert "PGPASSWORD=" in shown and "DROP TABLE t" in shown and "127.0.0.1/db" in shown
