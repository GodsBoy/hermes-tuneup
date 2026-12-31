"""tuneup's trigger is the one a real Hermes session on the same route compacts at.

The reference is a real AIAgent, built from the route Hermes' own runtime resolver returns, so an
output reservation tuneup works out wrongly cannot also end up in the expected value.
"""

from __future__ import annotations

import socket
import sys
from unittest import mock

import pytest

import run_agent
from hermes_cli.config import load_config
from hermes_cli.runtime_provider import resolve_runtime_provider
from providers import get_provider_profile

from tuneup import hermes_adapter as adapter
from tuneup.routes import build_routes

PLACEHOLDER_KEY = "placeholder-not-a-key"


@pytest.fixture
def offline(monkeypatch):
    attempts = []

    def _blocked(*args, **kwargs):
        attempts.append(args)
        raise OSError("network blocked by test")

    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(socket, "getaddrinfo", _blocked)
    # The Anthropic SDK is an optional extra of Hermes; a session only needs it to send requests.
    monkeypatch.setitem(sys.modules, "anthropic", mock.MagicMock())
    return attempts


def _session_compressor(model: str, provider: str):
    runtime = resolve_runtime_provider(
        requested=provider, explicit_api_key=PLACEHOLDER_KEY, target_model=model
    )
    agent = run_agent.AIAgent(
        model=model,
        provider=runtime["provider"],
        base_url=runtime["base_url"],
        api_mode=runtime["api_mode"],
        api_key=PLACEHOLDER_KEY,
        quiet_mode=True,
        skip_memory=True,
        skip_context_files=True,
        enabled_toolsets=[],
    )
    return agent.context_compressor


ROUTES = [
    ("claude-opus-5-5", "anthropic"),
    ("MiniMax-M3", "minimax"),
    ("gemini-3-pro", "gemini"),
    ("kimi-k3", "kimi-coding"),
    ("some/model", "nvidia"),
    ("claude-opus-5-5", "opencode-zen"),
    ("anthropic/claude-opus-5.5", "openrouter"),
    ("deepseek-chat", "deepseek"),
    ("gpt-6.1-sol", "openai-codex"),
]


@pytest.mark.parametrize("model, provider", ROUTES)
def test_trigger_and_reservation_match_a_real_session(make_profile, offline, model, provider):
    if get_provider_profile(provider) is None:
        pytest.skip(f"this Hermes does not ship {provider}")
    home = make_profile(
        "default", f"model: {{default: {model}, provider: {provider}}}\ncompression: {{threshold: 0.5}}\n"
    )
    session = _session_compressor(model, provider)
    offline.clear()  # only tuneup's own attempts count from here
    preview = adapter.preview_trigger(adapter.load_profile_config(home), model, provider, session.context_length)
    assert preview.output_reservation == session.max_tokens
    assert preview.tokens == session.threshold_tokens
    assert offline == []


# Endpoints set in config.yaml decide the wire, so they decide the reservation too.
CONFIGURED_ENDPOINTS = {
    "a plain custom endpoint on the Messages wire": """
        model: {default: claude-opus-5-5, provider: custom, base_url: "https://relay.example/anthropic"}
    """,
    "a plain custom endpoint on the chat wire": """
        model: {default: claude-opus-5-5, provider: custom, base_url: "https://relay.example/v1"}
    """,
    "a named provider with its own API mode": """
        model: {default: claude-opus-5-5, provider: relay}
        providers: {relay: {base_url: "https://relay.example/v1", api_mode: anthropic_messages}}
    """,
    "a legacy custom provider with its own API mode": """
        model: {default: claude-opus-5-5, provider: "custom:relay"}
        custom_providers: [{name: relay, base_url: "https://relay.example/v1", api_mode: anthropic_messages}]
    """,
    "the second of two custom providers that share a URL": """
        model: {default: claude-opus-5-5, provider: "custom:messages"}
        custom_providers:
          - {name: chat, base_url: "https://relay.example/v1", api_mode: chat_completions}
          - {name: messages, base_url: "https://relay.example/v1", api_mode: anthropic_messages}
    """,
    "a built-in provider pointed at a chat relay": """
        model: {default: MiniMax-M3, provider: minimax, base_url: "https://relay.example/v1"}
    """,
}


@pytest.mark.parametrize("config", CONFIGURED_ENDPOINTS.values(), ids=CONFIGURED_ENDPOINTS.keys())
def test_a_configured_endpoint_decides_the_reservation(make_profile, offline, config):
    loaded = adapter.load_profile_config(make_profile("default", config))
    model, provider = loaded["model"]["default"], loaded["model"]["provider"]
    session = _session_compressor(model, provider)
    offline.clear()
    preview = adapter.preview_trigger(loaded, model, provider, session.context_length)
    assert preview.output_reservation == session.max_tokens
    assert preview.tokens == session.threshold_tokens
    assert offline == []


def _reservation(route) -> int | None:
    return route.factors["output_reservation"]


def test_fallback_and_subagent_endpoints_are_their_own(make_profile, offline):
    """The same model is priced by where each route sends it, not by the main route's endpoint."""
    config = adapter.load_profile_config(
        make_profile(
            "default",
            """
            model: {default: claude-opus-5-5, provider: custom, base_url: "https://relay.example/v1"}
            fallback_providers:
              - {model: claude-opus-5-5, provider: custom, base_url: "https://relay.example/anthropic"}
            delegation:
              {model: claude-opus-5-5, provider: custom, base_url: "https://relay.example/anthropic"}
            """,
        )
    )
    routes = {r.role: r for r in build_routes(config)}
    direct = adapter.preview_trigger({}, "claude-opus-5-5", "anthropic", 1_000_000)
    assert _reservation(routes["main"]) is None
    assert _reservation(routes["fallback"]) == direct.output_reservation
    assert _reservation(routes["delegation"]) == direct.output_reservation


def test_an_inheriting_subagent_uses_the_main_endpoint(make_profile, offline):
    config = adapter.load_profile_config(
        make_profile(
            "default",
            'model: {default: claude-opus-5-5, provider: custom, base_url: "https://relay.example/anthropic"}\n',
        )
    )
    routes = {r.role: r for r in build_routes(config)}
    assert _reservation(routes["delegation"]) == _reservation(routes["main"])


def test_a_mixture_of_agents_route_resolves_no_key(make_profile, offline, monkeypatch):
    import hermes_cli.runtime_provider as runtime_provider

    config = {
        "moa": {
            "default_preset": "duo",
            "presets": {
                "duo": {
                    "aggregator": {"provider": "minimax", "model": "MiniMax-M3"},
                    "references": [{"provider": "openai-codex", "model": "gpt-6.1-sol"}],
                }
            },
        }
    }
    resolved = []
    monkeypatch.setattr(runtime_provider, "resolve_runtime_provider", lambda *a, **k: resolved.append(k) or {})
    preview = adapter.preview_trigger(config, "duo", "moa", 1_000_000)
    aggregator = adapter.preview_trigger({}, "MiniMax-M3", "minimax", 1_000_000)
    assert preview.output_reservation == aggregator.output_reservation
    assert resolved == []
    assert offline == []


def test_previewing_a_trigger_writes_nothing_into_the_active_home(make_profile, offline):
    home = make_profile("default", "model: {default: claude-opus-5-5, provider: anthropic}\n")
    config = adapter.load_profile_config(home)
    load_config()  # Hermes sets up a new home on its first read; every real run starts after that
    before = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    adapter.preview_trigger(config, "claude-opus-5-5", "anthropic", 1_000_000)
    adapter.preview_trigger(config, "some/model", "nvidia", 256_000)
    assert {p: p.read_bytes() for p in home.rglob("*") if p.is_file()} == before
