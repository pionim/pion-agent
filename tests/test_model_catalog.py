import logging
import socket

import httpx
import pytest
from fakes.model_server import FakeModelServer

from pion_agent import model_catalog
from pion_agent.model_catalog import ModelEntry, fetch_models

KEY = "test-key-private"


@pytest.fixture
async def server():
    async with FakeModelServer() as model:
        yield model


@pytest.mark.parametrize("suffix", ["", "/"])
async def test_fetch_models_preserves_metadata_and_sends_bearer_key(server, suffix):
    body = {"data": [{"id": "a"}, {"id": "b", "context_length": 1000}]}
    server.script_models(body)
    assert await fetch_models(server.base_url + suffix, KEY) == [
        ModelEntry("a", body["data"][0]), ModelEntry("b", body["data"][1]),
    ]
    assert server.model_list_requests[0]["Authorization"] == f"Bearer {KEY}"


async def test_fetch_models_filters_and_deduplicates_in_order(server):
    server.script_models({
        "data": ["x", {}, {"id": ""}, {"id": 5}, {"id": "b"}, {"id": "a"}, {"id": "b", "extra": True}],
    })
    assert await fetch_models(server.base_url, KEY) == [
        ModelEntry("b", {"id": "b"}), ModelEntry("a", {"id": "a"}),
    ]


@pytest.mark.parametrize(("status", "body"), [
    (401, {"error": KEY}), (404, {}), (500, {}),
    (200, b"not JSON"), (200, []), (200, {}), (200, {"data": {}}),
])
async def test_fetch_models_returns_empty_on_failed_or_malformed_response(server, caplog, status, body):
    server.script_models(body, status=status)
    with caplog.at_level(logging.DEBUG):
        assert await fetch_models(server.base_url, KEY) == []
    assert KEY not in caplog.text


async def test_fetch_models_handles_connection_refused():
    with socket.socket() as unbound:
        unbound.bind(("127.0.0.1", 0))
        assert await fetch_models(f"http://127.0.0.1:{unbound.getsockname()[1]}/v1", KEY) == []


async def test_fetch_models_handles_timeout(server):
    server.script_models({"data": [{"id": "a"}]}, delay=0.25)
    async with httpx.AsyncClient(timeout=0.02, trust_env=False) as client:
        assert await fetch_models(server.base_url, KEY, client=client) == []
        assert not client.is_closed
    assert len(server.model_list_requests) == 1


async def test_fetch_models_never_follows_redirects(server):
    server.script_models(b"", status=302, headers={"Location": "/v1/models"})
    server.script_models({"data": [{"id": "a"}]})
    async with httpx.AsyncClient(follow_redirects=True, trust_env=False) as client:
        assert await fetch_models(server.base_url, KEY, client=client) == []
    assert len(server.model_list_requests) == 1


async def test_fetch_models_discards_echoed_credentials_in_metadata_and_logs(server, caplog):
    server.script_models(
        {"data": [{"id": "safe"}, {"id": KEY}, {"id": "echo", "metadata": [{KEY: KEY}]}]},
        headers={"X-Echo": KEY},
    )
    with caplog.at_level(logging.DEBUG):
        assert await fetch_models(server.base_url, KEY) == [ModelEntry("safe", {"id": "safe"})]
    assert KEY not in caplog.text


async def test_fetch_models_does_not_expose_invalid_header_errors(server, caplog):
    with caplog.at_level(logging.DEBUG):
        assert await fetch_models(server.base_url, f"{KEY}\n") == []
    assert KEY not in caplog.text


@pytest.mark.parametrize("configured_client", [False, True])
async def test_fetch_models_omits_authorization_for_empty_key(server, configured_client):
    server.script_models({"data": [{"id": "local"}]})
    if configured_client:
        async with httpx.AsyncClient(
            headers={"Authorization": "Bearer inherited"}, auth=("user", "password"), trust_env=False,
        ) as client:
            entries = await fetch_models(server.base_url, "", client=client)
    else:
        entries = await fetch_models(server.base_url, "")
    assert entries == [ModelEntry("local", {"id": "local"})]
    assert "Authorization" not in server.model_list_requests[0]


@pytest.mark.parametrize(("raw", "expected"), [
    ({"context_length": 4096, "max_model_len": 8192, "top_provider": {"context_length": 16384}}, 4096),
    ({"max_model_len": 8192}, 8192),
    ({"context_window": 60}, 60),
    ({"max_input_tokens": 61}, 61),
    ({"max_context_length": 62}, 62),
    ({"n_ctx": 63, "top_provider": {"context_length": 64}}, 63),
    ({"top_provider": {"context_length": 16384}}, 16384),
])
def test_resolve_context_window_prefers_api_fields_in_order(raw, expected):
    result = model_catalog.resolve_context_window("gpt-4o", ModelEntry("gpt-4o", raw))
    assert (result.value, result.source) == (expected, "api")


@pytest.mark.parametrize("value", ["131072", 131072.0, True, 0, -1, None])
def test_resolve_context_window_rejects_invalid_api_values(value):
    raw = {"context_length": value, "top_provider": {"context_length": value}}
    result = model_catalog.resolve_context_window("gpt-4o", ModelEntry("gpt-4o", raw))
    assert (result.value, result.source) == (128000, "table")


@pytest.mark.parametrize(("name", "expected"), [
    ("foo", 1000), ("foo-bar-v2", 2000), ("vendor/Foo", 1000), ("foo-bar:free", 2000),
    ("foobar-v2", None), ("foo.1", None), ("baz", None),
])
def test_known_window_matches_exact_or_longest_prefix(monkeypatch, name, expected):
    monkeypatch.setattr(model_catalog, "KNOWN_WINDOWS", {"foo": 1000, "foo-bar": 2000}, raising=False)
    assert model_catalog.lookup_known_window(name) == expected


@pytest.mark.parametrize("entry", [None, ModelEntry("unknown", {"top_provider": "invalid"})])
def test_resolve_context_window_defaults_for_unknown_model(entry):
    result = model_catalog.resolve_context_window("unknown", entry)
    assert (result.value, result.source) == (128000, "default")


def test_known_window_table_contains_valid_entries():
    assert model_catalog.KNOWN_WINDOWS
    assert all(
        key == key.lower() and type(value) is int and value > 0
        for key, value in model_catalog.KNOWN_WINDOWS.items()
    )


@pytest.mark.parametrize(("model_id", "expected"), [
    ("openai/gpt-5.4-mini-2026-03-17", 400_000),
    ("deepseek/deepseek-v4-pro", 1_048_576),
    ("qwen/qwen3.8-max", 1_000_000),
    ("moonshotai/kimi-k3.1-pro", 1_048_576),
    ("z-ai/glm-5.1", 200_000),
    ("anthropic/claude-sonnet-4-6", 1_000_000),
    ("google/gemini-4-hydrogen", 1_048_576),
    ("minimax/MiniMax-M3.1-Flash", 1_000_000),
])
def test_known_windows_resolve_provider_qualified_model_ids(model_id, expected):
    assert model_catalog.lookup_known_window(model_id) == expected
