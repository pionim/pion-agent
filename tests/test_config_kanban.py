import re

import pytest

from pion_agent.config import load_config
from pion_agent.errors import UserFacingError
from pion_agent.paths import resolve_home


def test_kanban_defaults(home):
    config = load_config(home)
    assert config.kanban_dispatch is True
    assert config.kanban_dispatch_interval == 30
    assert config.kanban_max_workers == config.kanban_failure_limit == 3
    assert config.kanban_heartbeat_timeout == 300
    assert config.kanban_max_runtime == 3600
    assert config.kanban_auto_review is False
    assert config.kanban_reviewer is None
    assert config.kanban_subscribe_mode == "notify"
    assert config.kanban_notify_interval == 10
    named = resolve_home("worker", {"PION_AGENT_HOME": str(home.root)})
    assert load_config(named).kanban_dispatch is False


@pytest.mark.parametrize(("profile", "value"), [("default", False), ("worker", True)])
def test_kanban_explicit_values(home, profile, value):
    selected = resolve_home(profile, {"PION_AGENT_HOME": str(home.root)})
    selected.ensure()
    selected.config_file.write_text(
        f"kanban:\n  dispatch_in_gateway: {str(value).lower()}\n"
        "  auto_review: true\n  reviewer: reviewer-1\n  subscribe_mode: both\n"
        "  dispatch_interval: 1\n  max_workers: 2\n  failure_limit: 4\n"
        "  heartbeat_timeout: 5\n  max_runtime: 6\n  notify_interval: 7\n",
        encoding="utf-8",
    )
    config = load_config(selected)
    assert config.kanban_dispatch is value
    assert config.kanban_auto_review is True
    assert config.kanban_reviewer == "reviewer-1"
    assert config.kanban_subscribe_mode == "both"
    assert config.kanban_dispatch_interval == 1
    assert config.kanban_max_workers == 2
    assert config.kanban_failure_limit == 4
    assert config.kanban_heartbeat_timeout == 5
    assert config.kanban_max_runtime == 6
    assert config.kanban_notify_interval == 7


@pytest.mark.parametrize(("key", "value"), [
    ("dispatch_in_gateway", "1"), ("auto_review", '"false"'),
    ("dispatch_interval", "0"), ("max_workers", "true"), ("failure_limit", "-1"),
    ("heartbeat_timeout", ".inf"), ("max_runtime", "1.5"), ("notify_interval", "null"),
    ("reviewer", '""'), ("reviewer", '"../worker"'), ("subscribe_mode", "other"),
])
def test_invalid_kanban_value_reports_key(home, key, value):
    home.config_file.write_text(f"kanban:\n  {key}: {value}\n", encoding="utf-8")
    with pytest.raises(UserFacingError, match=re.escape(f"kanban.{key}")):
        load_config(home)


def test_kanban_section_must_be_mapping(home):
    home.config_file.write_text("kanban: []\n", encoding="utf-8")
    with pytest.raises(UserFacingError, match="kanban"):
        load_config(home)
