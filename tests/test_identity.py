import json
import stat
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from pion_agent.errors import UserFacingError
from pion_agent.identity import Approved, Identity, PairingError, Pending, Role


@pytest.fixture
def clock():
    class Clock:
        now = 10_000.0

        def __call__(self):
            return self.now

    return Clock()


@pytest.fixture
def identity(home, clock):
    return Identity(home.pairing_dir, clock=clock)


def test_code_shape(identity, clock):
    code = identity.request_code("pion", "u1", "小明", "dm1")
    assert code is not None
    assert len(code) == 8
    assert set(code) <= set("ABCDEFGHJKLMNPQRSTUVWXYZ23456789")
    assert identity.pending() == [Pending("pion", "u1", "小明", "dm1", code, clock.now + 3600)]


def test_unknown_until_approved_then_restricted(identity, clock):
    assert identity.role("pion", "u1") is Role.UNKNOWN
    code = identity.request_code("pion", "u1", "小明", "dm1")
    assert identity.role("pion", "u1") is Role.UNKNOWN

    record = Approved("pion", "u1", "小明", "dm1", clock.now)
    assert identity.approve("pion", code) == record
    assert identity.approved("pion") == [record]
    assert identity.approved("telegram") == []
    assert identity.pending() == []
    assert identity.role("pion", "u1") is Role.RESTRICTED
    assert identity.role("telegram", "u1") is Role.UNKNOWN
    with pytest.raises(PairingError, match="^配对码无效或已过期$"):
        identity.approve("pion", code)


def test_approve_with_owner_flag_makes_owner(identity):
    code = identity.request_code("pion", "u1", "小明", "dm1")
    record = identity.approve("pion", code, owner=True)
    assert identity.role("pion", "u1") is Role.OWNER
    assert identity.approved() == identity.owners() == [record]


def test_approve_is_case_insensitive(identity, monkeypatch):
    # 固定随机取样结果，确保配对码包含大小写有区别的字符。
    monkeypatch.setattr("pion_agent.identity.secrets.choice", lambda alphabet: alphabet[0])
    code = identity.request_code("pion", "u1", "小明", "dm1")
    assert code.lower() != code
    assert identity.approve("pion", code.lower()).user_id == "u1"


def test_code_expires_after_one_hour(identity, clock):
    code = identity.request_code("pion", "u1", "小明", "dm1")
    clock.now += 3601
    assert identity.pending() == []
    with pytest.raises(PairingError, match="^配对码无效或已过期$"):
        identity.approve("pion", code)
    assert identity.role("pion", "u1") is Role.UNKNOWN


def test_same_user_is_rate_limited_for_ten_minutes(identity, clock):
    code = identity.request_code("pion", "u1", "小明", "dm1")
    clock.now += 599
    assert identity.request_code("pion", "u1", "新名字", "dm2") is None
    assert identity.pending()[0].code == code

    clock.now += 2
    new_code = identity.request_code("pion", "u1", "新名字", "dm2")
    assert new_code is not None and new_code != code
    assert identity.pending("pion") == [
        Pending("pion", "u1", "新名字", "dm2", new_code, clock.now + 3600)
    ]
    with pytest.raises(PairingError, match="^配对码无效或已过期$"):
        identity.approve("pion", code)


def test_at_most_three_pending_per_channel(identity, clock):
    for user in ("u1", "u2", "u3"):
        assert identity.request_code("pion", user, user, user) is not None
    assert identity.request_code("pion", "u4", "小明", "dm4") is None
    assert identity.request_code("telegram", "u1", "小明", "tg1") is not None
    assert len(identity.pending("pion")) == 3
    assert len(identity.pending("telegram")) == 1

    clock.now += 601
    assert identity.request_code("pion", "u1", "u1", "u1") is None

    clock.now += 3000
    assert identity.request_code("pion", "u4", "小明", "dm4") is not None
    assert [record.user_id for record in identity.pending("pion")] == ["u4"]


def test_lockout_after_five_failures(identity, clock, home):
    code = identity.request_code("pion", "u1", "小明", "dm1")
    for _ in range(5):
        with pytest.raises(PairingError, match="^配对码无效或已过期$"):
            identity.approve("pion", "bad")

    reopened = Identity(home.pairing_dir, clock=clock)
    with pytest.raises(PairingError, match="^失败次数过多，请 60 分钟后再试$"):
        reopened.approve("pion", code)
    other = identity.request_code("telegram", "u1", "小明", "tg1")
    assert identity.approve("telegram", other).user_id == "u1"

    clock.now += 3599
    with pytest.raises(PairingError, match="^失败次数过多，请 1 分钟后再试$"):
        identity.approve("pion", code)
    clock.now += 2
    fresh = identity.request_code("pion", "u1", "小明", "dm1")
    assert identity.approve("pion", fresh).user_id == "u1"


def test_allow_users_are_restricted_without_pairing(home, clock):
    allow_users = {"pion": {"u1"}}
    identity = Identity(home.pairing_dir, allow_users, clock)
    assert identity.role("pion", "u1") is Role.RESTRICTED
    assert identity.role("telegram", "u1") is Role.UNKNOWN
    assert identity.approved() == []
    identity.owner_add("pion", "u1")
    assert identity.role("pion", "u1") is Role.OWNER
    assert identity.owners()[0].user_id == "u1"
    assert identity.revoke("pion", "u1") is True
    assert identity.role("pion", "u1") is Role.RESTRICTED


def test_owner_add_requires_approval(identity):
    identity.request_code("pion", "u1", "小明", "dm1")
    with pytest.raises(
        PairingError, match="^用户 u1 还没有获得批准，请先批准再指定为主人$"
    ) as caught:
        identity.owner_add("pion", "u1")
    assert isinstance(caught.value, UserFacingError)
    assert identity.role("pion", "u1") is Role.UNKNOWN
    assert identity.owners() == []


def test_revoke_removes_owner_too(identity):
    code = identity.request_code("pion", "u1", "小明", "dm1")
    identity.approve("pion", code, owner=True)
    assert identity.revoke("pion", "u1") is True
    assert identity.role("pion", "u1") is Role.UNKNOWN
    assert identity.approved() == identity.owners() == []
    assert identity.revoke("pion", "u1") is False


def test_owners_keep_designation_order(identity):
    first_code = identity.request_code("pion", "u1", "小明", "dm1")
    first = identity.approve("pion", first_code)
    second_code = identity.request_code("telegram", "u2", "小红", "dm2")
    second = identity.approve("telegram", second_code, owner=True)
    identity.owner_add("pion", "u1")
    identity.owner_add("telegram", "u2")
    assert identity.owners() == [second, first]
    assert identity.owner_remove("telegram", "u2") is True
    assert identity.owner_remove("telegram", "u2") is False
    assert identity.role("telegram", "u2") is Role.RESTRICTED
    identity.owner_add("telegram", "u2")
    assert identity.owners() == [first, second]


def test_state_survives_new_instance_and_files_are_private(identity, home, clock):
    code = identity.request_code("pion", "u1", "小明", "dm1")
    owner = identity.approve("pion", code, owner=True)
    identity.request_code("pion", "u2", "小红", "dm2")

    reopened = Identity(home.pairing_dir, clock=clock)
    assert reopened.approved() == reopened.owners() == [owner]
    assert reopened.pending() == identity.pending()
    assert reopened.role("pion", "u1") is Role.OWNER
    assert reopened.request_code("pion", "u2", "小红", "dm2") is None

    files = list(home.pairing_dir.iterdir())
    assert any(path.suffix == ".json" for path in files)
    for path in files:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    state_text = "".join(
        json.dumps(json.loads(path.read_text()), ensure_ascii=False)
        for path in files if path.suffix == ".json"
    )
    assert '"kind": "user"' in state_text


def test_successful_approval_resets_failed_attempts(identity):
    for cycle in range(2):
        for _ in range(4):
            with pytest.raises(PairingError, match="^配对码无效或已过期$"):
                identity.approve("pion", "bad")
        user = f"u{cycle}"
        code = identity.request_code("pion", user, user, "dm")
        assert identity.approve("pion", code).user_id == user


def test_concurrent_instances_enforce_pending_limit(home, clock):
    ready = Barrier(4)

    def request(number):
        identity = Identity(home.pairing_dir, clock=clock)
        user = str(number)
        ready.wait(timeout=5)
        return identity.request_code("pion", user, user, user)

    with ThreadPoolExecutor(max_workers=4) as pool:
        codes = {code for code in pool.map(request, range(4)) if code is not None}
    assert len(codes) == 3
    assert {record.code for record in Identity(home.pairing_dir, clock=clock).pending()} == codes


def test_approving_a_pending_code_updates_an_existing_owners_chat(home, clock):
    pairing = Identity(home.pairing_dir, clock=clock)
    code = pairing.request_code("pion", "u1", "小明", "dm1")

    configured = Identity(home.pairing_dir, {"pion": {"u1"}}, clock)
    configured.owner_add("pion", "u1")
    assert configured.owners() == [Approved("pion", "u1", "", "", clock.now)]
    record = configured.approve("pion", code, owner=True)
    assert configured.owners() == [record]
    assert record.chat_id == "dm1"


def test_group_pending_counts_toward_channel_limit(identity, clock):
    assert identity.request_code("fake", "same-id", "用户", "dm")
    code = identity.request_group_code("fake", "same-id", "同 ID 的群")
    assert code is not None
    assert code != identity.pending("fake")[0].code
    assert identity.request_group_code("fake", "g2", "第二群")
    assert identity.request_code("fake", "another", "另一用户", "dm2") is None
    assert identity.request_group_code("fake", "g3", "第三群") is None
    assert identity.request_group_code("other", "g3", "第三群")
    clock.now += 3600
    assert identity.pending_groups("fake") == []
    with pytest.raises(PairingError, match="配对码无效或已过期"):
        identity.approve("fake", code)


def test_approve_group_code_with_owner_flag_rejected(identity, clock):
    from pion_agent.identity import ApprovedGroup, PendingGroup

    code = identity.request_group_code("fake", "g1", "测试群")
    with pytest.raises(PairingError, match="^群不能被指定为主人$"):
        identity.approve("fake", code, owner=True)
    assert identity.owners() == identity.approved_groups() == []
    assert identity.pending_groups() == [PendingGroup("fake", "g1", "测试群", code, clock.now + 3600)]
    record = ApprovedGroup("fake", "g1", "测试群", clock.now)
    assert identity.approve("fake", code.lower()) == record
    assert identity.group_approved("fake", "g1")
    assert identity.approved_groups("fake") == [record]
    assert identity.approved_groups("other") == identity.approved() == []


def test_old_identity_file_loads(identity, home, clock):
    record = {
        "kind": "user", "channel": "fake", "user_id": "u1",
        "user_name": "旧主人", "chat_id": "dm", "approved_at": 9000,
    }
    (home.pairing_dir / "identity.json").write_text(json.dumps({
        "pending": [], "approved": [record], "owners": [record],
        "issued_at": {"fake": {"u2": clock.now}}, "failures": {},
    }))
    assert identity.role("fake", "u1") is Role.OWNER
    assert not identity.group_approved("fake", "dm")
    assert identity.pending_groups() == identity.approved_groups() == []
    assert identity.request_code("fake", "u2", "旧用户", "dm2") is None
    code = identity.request_group_code("fake", "u2", "新群")
    identity.approve("fake", code)
    assert identity.group_approved("fake", "u2")
    assert identity.owners() == [Approved("fake", "u1", "旧主人", "dm", 9000)]


def test_allow_groups_from_config(home):
    identity = Identity(home.pairing_dir, allow_groups={"fake": ["g1"]})
    assert identity.group_approved("fake", "g1")
    assert not identity.group_approved("other", "g1")
    assert identity.role("fake", "g1") is Role.UNKNOWN
    assert identity.request_group_code("fake", "g1", "群") is None
    assert identity.pending_groups() == []
