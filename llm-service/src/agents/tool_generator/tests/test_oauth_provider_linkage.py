"""Generic OAuth provider linkage (the "pipedrive gap") — pure unit layer.

A spec that declares oauth2 *as a secondary method* (e.g. pipedrive: primary
api_key + secondary oauth2) used to ship ``oauth_provider=None`` because the
architect's snake(api_name) fallback only fired when oauth2 was the PRIMARY type.
The connection modal then rendered a dead paste-token box instead of a Connect
button. The fix links a provider whenever oauth2 is offered AND the connector
name matches a registered provider — registry-gated on EXACT membership so we
never emit a provider id that 400s at /v1/oauth/authorize.

These layers import only leaf modules (registry + architect), so they stay in
the merge gate.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

# Make the tool_generator `schemas`/`utils`/`agents` packages importable when
# pytest runs from the repo root — mirrors the bootstrap the sibling tests use.
_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from utils.auth_inferrer import registered_oauth_provider, _load_oauth_registry
from schemas.contract import empty_contract
from schemas.spec import AuthType
from agents.architect_rest import _build_auth_config


# ── The gate: registered_oauth_provider ─────────────────────────────────────

@pytest.mark.parametrize("name,expected", [
    ("pipedrive", "pipedrive"),       # exact
    ("Pipedrive", "pipedrive"),       # case-insensitive
    ("github-rest", "github"),        # protocol suffix stripped
    ("github_graphql", "github"),     # snake + suffix stripped
    ("linear", "linear"),             # newly registered (Phase B registry hygiene)
    ("linear-graphql", "linear"),
])
def test_registered_provider_matches_registry(name, expected):
    assert registered_oauth_provider(name) == expected


@pytest.mark.parametrize("name", ["", "totallyunknownapi", "foobar-rest", "petstore"])
def test_unregistered_name_returns_none(name):
    # petstore is intentionally NOT in OAUTH_PROVIDERS (degenerate providers.json
    # entry, no real auth flow) — the gate must not link it.
    assert registered_oauth_provider(name) is None


# ── Registry hygiene: every linkable provider must be serveable ──────────────

def _providers_json_keys() -> set:
    pj = Path(__file__).resolve().parents[5] / "shared" / "mcp-connectors" / "oauth" / "providers.json"
    return set(json.loads(pj.read_text()).keys())


def test_every_registry_provider_is_in_providers_json():
    """OAUTH_PROVIDERS (the linkage gate) MUST be a subset of providers.json
    (what the connection modal actually serves) — else the gate could link a
    provider the frontend can't resolve, 400ing at authorize time."""
    registry = set(_load_oauth_registry().keys())
    served = _providers_json_keys()
    missing = registry - served
    assert not missing, f"providers in OAUTH_PROVIDERS but not providers.json: {sorted(missing)}"


def test_linear_now_in_registry():
    assert "linear" in _load_oauth_registry(), "Phase B should have added linear to OAUTH_PROVIDERS"


# ── The architect wiring: linkage + per-method mirror ────────────────────────

def _contract_with_methods(api_name, methods):
    c = empty_contract("test-session", api_name)
    c.metadata["supported_auth_methods"] = methods
    return c


def test_pipedrive_oauth2_secondary_gets_linked():
    """The core fix: api_key primary + oauth2 secondary, name in the registry →
    top-level AND per-method oauth_provider linked to the registry key."""
    c = _contract_with_methods("pipedrive", [
        {"method": "api_key", "config_keys": ["api_key"]},
        {"method": "oauth2", "config_keys": ["access_token"]},
    ])
    auth = _build_auth_config(c)
    assert auth.oauth_provider == "pipedrive"
    oauth_methods = [m for m in auth.supported_methods if m.method == AuthType.OAUTH2]
    assert oauth_methods and oauth_methods[0].oauth_provider == "pipedrive"


def test_unregistered_oauth2_secondary_stays_unlinked():
    """An unregistered name with oauth2 as a SECONDARY method must NOT invent a
    provider — the modal shows 'OAuth not configured', not a 400ing Connect."""
    c = _contract_with_methods("totallyunknownapi", [
        {"method": "api_key", "config_keys": ["api_key"]},
        {"method": "oauth2", "config_keys": ["access_token"]},
    ])
    auth = _build_auth_config(c)
    assert auth.oauth_provider is None
    oauth_methods = [m for m in auth.supported_methods if m.method == AuthType.OAUTH2]
    assert oauth_methods and not oauth_methods[0].oauth_provider


def test_oauth2_primary_keeps_last_resort_provider():
    """When oauth2 is the PRIMARY method, AuthConfig.validate requires a
    non-empty provider, so the snake(api_name) last resort is preserved even for
    an unregistered name (registerable-but-unconnectable beats failing gen)."""
    c = _contract_with_methods("myoauthapi", [
        {"method": "oauth2", "config_keys": ["access_token"]},
    ])
    auth = _build_auth_config(c)
    assert auth.oauth_provider == "myoauthapi"
