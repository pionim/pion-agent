import hashlib
import json
from dataclasses import asdict, replace

import pytest

from pion_agent.errors import UserFacingError
from pion_agent.skillhub.records import Record, Records, hash_tree, local_changes


@pytest.fixture
def record():
    return Record(
        "demo", "https://user:token@example.invalid/repo.git", "skills/demo", "main",
        "a" * 40, "2026-12-14T00:00:00Z", {"a": hashlib.sha256(b"old").hexdigest()},
    )


def test_records_roundtrip(tmp_path, record):
    directory = tmp_path / "skills"
    assert Records(directory).all() == {}
    first = Records(directory)
    first.put(record)
    assert Records(directory).all() == {"demo": record}
    changed = replace(record, commit="b" * 40)
    first.put(changed)
    second = replace(record, name="another")
    Records(directory).put(second)
    assert first.get("demo") == changed
    assert json.loads((directory / ".installed.json").read_text())["demo"]["url"] == record.url
    first.remove("demo")
    assert first.get("demo") is None
    assert Records(directory).all() == {"another": second}


def test_record_permissions(tmp_path, record):
    directory = tmp_path / "skills"
    store = Records(directory)
    store.put(record)
    assert directory.stat().st_mode & 0o777 == 0o700
    path = directory / ".installed.json"
    assert path.stat().st_mode & 0o777 == 0o600
    path.chmod(0o644)
    store.put(record)
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("body", ["{bad", "[]", '{"demo":[]}', '{"demo":{"name":"demo"}}'])
def test_corrupt_records(tmp_path, record, body):
    path = tmp_path / ".installed.json"
    path.write_text(body)
    store = Records(tmp_path)
    with pytest.raises(UserFacingError, match="损坏"):
        store.all()
    with pytest.raises(UserFacingError, match="损坏"):
        store.put(record)
    with pytest.raises(UserFacingError, match="损坏"):
        store.remove(record.name)
    assert path.read_text() == body


@pytest.mark.parametrize("change", ["modified", "deleted", "added"])
def test_local_changes(tmp_path, record, change):
    path = tmp_path / "a"
    path.write_bytes(b"old")
    assert local_changes(tmp_path, record) == []
    if change == "modified":
        path.write_bytes(b"new")
    elif change == "deleted":
        path.unlink()
    else:
        (tmp_path / "b").touch()
    assert local_changes(tmp_path, record) == (["b"] if change == "added" else ["a"])


def test_hash_tree_sorted_and_does_not_follow_symlinks(tmp_path):
    root = tmp_path / "skill"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (root / "z").write_bytes(b"z")
    (nested / "a").write_bytes(b"a")
    (root / "symlink").symlink_to(root / "z")
    (root / "linked-dir").symlink_to(tmp_path, target_is_directory=True)
    assert list(hash_tree(root).items()) == [
        ("nested/a", hashlib.sha256(b"a").hexdigest()),
        ("z", hashlib.sha256(b"z").hexdigest()),
    ]


def test_local_changes_detects_new_symlinks(tmp_path, record):
    (tmp_path / "a").write_bytes(b"old")
    (tmp_path / "new-link").symlink_to("a")
    assert local_changes(tmp_path, record) == ["new-link"]


def test_legacy_record_has_no_approval(tmp_path, record):
    data = asdict(record)
    del data["approval_id"]
    (tmp_path / ".installed.json").write_text(json.dumps({record.name: data}))
    assert Records(tmp_path).get(record.name).approval_id is None


def test_approval_links_preserve_legacy_disk_schema(tmp_path, record):
    store = Records(tmp_path)
    old = replace(record, name="old")
    approved = replace(record, approval_id="first")
    store.put(old)
    store.put(approved)
    raw = json.loads((tmp_path / ".installed.json").read_text())
    assert raw == {item.name: {key: value for key, value in asdict(item).items()
                              if key != "approval_id"} for item in (old, approved)}
    assert store.get(approved.name) == approved

    # A write from a rolled-back version can replace a skill at the same commit.
    raw[approved.name]["installed_at"] = "2026-12-15T00:00:00Z"
    (tmp_path / ".installed.json").write_text(json.dumps(raw))
    assert store.get(approved.name).approval_id is None


def test_inline_approval_is_migrated_on_write(tmp_path, record):
    approved = replace(record, approval_id="first")
    path = tmp_path / ".installed.json"
    path.write_text(json.dumps({record.name: asdict(approved)}))
    store = Records(tmp_path)
    assert store.get(record.name) == approved
    store.put(replace(record, name="another"))
    assert store.get(record.name) == approved
    assert all("approval_id" not in item for item in json.loads(path.read_text()).values())


def test_failed_record_write_preserves_previous_approval(tmp_path, record, monkeypatch):
    store = Records(tmp_path)
    approved = replace(record, approval_id="first")
    store.put(approved)
    write = store._write_json

    def fail_install_write(path, data):
        if path.name == ".installed.json":
            raise OSError("failed")
        write(path, data)

    monkeypatch.setattr(store, "_write_json", fail_install_write)
    newer = replace(approved, commit="b" * 40, approval_id="second")
    with pytest.raises(UserFacingError):
        store.put(newer)
    assert store.get(record.name) == approved
    monkeypatch.setattr(store, "_write_json", write)
    store.put(newer)
    assert store.get(record.name) == newer
