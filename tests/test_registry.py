import pytest

from pion_agent.config import Config


def test_duplicate_name_is_rejected(monkeypatch):
    from pion_agent.channels import registry

    monkeypatch.setattr(registry, "_factories", {})
    registry.register_channel("fake", lambda *_: None)
    with pytest.raises(ValueError):
        registry.register_channel("fake", lambda *_: None)
    assert registry.registered_names() == ["fake"]


def test_factory_returning_none_is_skipped(home, monkeypatch):
    from fakes.channel import FakeChannel

    from pion_agent.channels import registry

    monkeypatch.setattr(registry, "_factories", {})
    channel = FakeChannel()
    config = Config({}, None, None)
    secrets = {}

    def enabled(received_home, received_config, received_secrets):
        assert received_home is home
        assert received_config is config
        assert received_secrets is secrets
        return channel

    registry.register_channel("disabled", lambda *_: None)
    registry.register_channel("fake", enabled)
    assert registry.build_channels(home, config, secrets) == [channel]


def test_local_name_is_reserved(monkeypatch):
    from pion_agent.channels import registry

    monkeypatch.setattr(registry, "_factories", {})
    with pytest.raises(ValueError):
        registry.register_channel("local", lambda *_: None)
    assert "local" not in registry.registered_names()
