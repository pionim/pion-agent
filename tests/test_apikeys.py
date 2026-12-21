import hashlib
import re
import stat
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime

import pytest

from pion_agent.cli.main import main
from pion_agent.errors import UserFacingError


@pytest.fixture
def store(home):
    from pion_agent.apikeys import ApiKeyStore

    return ApiKeyStore(home.root / "api_keys.json")


def test_create_returns_secret_once_and_stores_only_digest(store, home):
    key, secret = store.create("webui")
    assert secret.startswith("bak_") and len(secret) >= 40
    assert re.fullmatch(r"[0-9a-f]{8}", key.id)
    assert home.api_keys_file == home.root / "api_keys.json"
    contents = home.api_keys_file.read_text()
    assert secret not in contents
    assert hashlib.sha256(secret.encode()).hexdigest() in contents
    assert stat.S_IMODE(home.api_keys_file.stat().st_mode) == 0o600
    assert store.list() == [key]
    assert secret not in repr(key)
    with pytest.raises(FrozenInstanceError):
        key.owner = True


def test_verify_and_role(store):
    restricted, secret = store.create("普通")
    owner, owner_secret = store.create("主人", owner=True)
    assert store.verify(secret) == restricted
    assert store.verify(secret).owner is False
    assert store.verify(owner_secret) == owner
    assert store.verify(owner_secret).owner is True
    for bad in ("bak_" + "z" * 43, "", "bak_"):
        assert store.verify(bad) is None


def test_revoke_takes_effect_in_other_instance(store, home):
    from pion_agent.apikeys import ApiKeyStore

    other = ApiKeyStore(home.root / "api_keys.json")
    assert other.list() == []
    key, secret = store.create("吊销测试")
    assert other.verify(secret) == key
    assert store.revoke(key.id)
    assert other.verify(secret) is None
    assert not store.revoke(key.id)


def test_names_unique_and_validated(store):
    store.create("重复")
    for name, message in (
        ("重复", "已存在"), ("", "不能为空"), ("  ", "不能为空"),
        ("长" * 65, "64"), ("坏\n名字", "控制字符"), ("坏\x1b名字", "控制字符"),
    ):
        with pytest.raises(UserFacingError, match=message):
            store.create(name)
    assert [key.name for key in store.list()] == ["重复"]


@pytest.mark.parametrize("corrupt", ["{破损", "{}", "[{}]"])
def test_corrupt_file_is_reported_not_overwritten(store, home, corrupt):
    path = home.root / "api_keys.json"
    path.write_text(corrupt)
    for operation in (store.list, lambda: store.create("新密钥")):
        with pytest.raises(UserFacingError, match="无法读取访问密钥"):
            operation()
        assert path.read_text() == corrupt


def test_cli_create_list_revoke(home, monkeypatch, capsys):
    monkeypatch.setenv("PION_AGENT_HOME", str(home.root))
    assert main(["api-keys", "create", "webui"]) == 0
    created = capsys.readouterr().out
    secret, = re.findall(r"bak_[\w-]{43}", created)
    assert "只显示这一次" in created
    assert main(["api-keys", "create", "维护", "--owner"]) == 0
    owner_output = capsys.readouterr().out
    owner_secret, = re.findall(r"bak_[\w-]{43}", owner_output)
    assert "持有者" in owner_output and "在这台主机上执行命令" in owner_output

    from pion_agent.apikeys import ApiKeyStore

    store = ApiKeyStore(home.root / "api_keys.json")
    regular, owner = store.verify(secret), store.verify(owner_secret)
    assert regular.owner is False and owner.owner is True
    assert main(["api-keys", "list"]) == 0
    listed = capsys.readouterr().out
    for key, role in ((regular, "受限"), (owner, "主人")):
        row, = [line for line in listed.splitlines() if key.id in line]
        assert key.name in row and role in row
        assert datetime.fromtimestamp(key.created_at, UTC).date().isoformat() in row
    assert "bak_" not in listed
    assert main(["api-keys", "revoke", regular.id]) == 0
    assert store.verify(secret) is None and store.verify(owner_secret) == owner
    assert main(["api-keys", "revoke", regular.id]) == 1
    assert "不存在" in capsys.readouterr().err
