"""OAuth2 flow-type capture — PURE unit layer (runs in the CI gate).

Today a spec that declares an OAuth2 flow has its flow type and authorize/token/
refresh URLs detected by ``security_scheme_to_auth_type`` (openapi_discovery.py)
and then *dropped*. This file holds the layers that import only leaf modules
(no generator pipeline, no FastAPI app), so it stays in the merge gate:

  1. schema    AuthConfig carries grant_type + refresh_url
  2. discovery oauth_flow_from_schemes() surfaces the flow auth_schemes_by_type drops
  6. runtime   build_token_exchange_data() honors the provider grant_type

The pipeline-driving layers (discoverer storage, architect propagation, provider
registry upsert) live in ``test_oauth_flow_capture_integration.py`` — they import
the real generator pipeline, so they run in-container, not the gate.
"""
from __future__ import annotations

import os
import sys

import pytest

# Make `schemas`, `utils` importable when pytest runs from the repo root (CI)
# rather than the tool_generator dir — mirrors the sys.path bootstrap the other
# tests in this package use (no conftest provides it).
_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from schemas.spec import AuthConfig, AuthType


def _oauth2_scheme(flows: dict):
    from utils.openapi_discovery import SecurityScheme, AuthSchemeType

    return SecurityScheme(
        name="oauth2", scheme_type=AuthSchemeType.OAUTH2, oauth2_flows=flows
    )


# --------------------------------------------------------------------------- #
# 1. schema — AuthConfig carries grant_type + refresh_url
# --------------------------------------------------------------------------- #
def test_authconfig_accepts_grant_type_and_refresh_url():
    ac = AuthConfig(
        type=AuthType.OAUTH2,
        oauth_provider="widgets",
        grant_type="client_credentials",
        token_url="https://api.widgets.test/oauth/token",
        refresh_url="https://api.widgets.test/oauth/token",
    )
    assert ac.grant_type == "client_credentials"
    assert ac.refresh_url == "https://api.widgets.test/oauth/token"


def test_authconfig_defaults_grant_type_none_for_non_oauth():
    ac = AuthConfig(type=AuthType.BEARER)
    assert ac.grant_type is None
    assert ac.refresh_url is None


def test_authconfig_rejects_unknown_grant_type():
    with pytest.raises(Exception):
        AuthConfig(
            type=AuthType.OAUTH2, oauth_provider="widgets", grant_type="totally_bogus"
        )


# --------------------------------------------------------------------------- #
# 2. discovery — oauth_flow_from_schemes() surfaces the flow it already computes
# --------------------------------------------------------------------------- #
def test_oauth_flow_from_schemes_client_credentials():
    from utils.openapi_discovery import oauth_flow_from_schemes

    flow = oauth_flow_from_schemes(
        [
            _oauth2_scheme(
                {
                    "clientCredentials": {
                        "tokenUrl": "https://api.widgets.test/oauth/token",
                        "refreshUrl": "https://api.widgets.test/oauth/token",
                        "scopes": {"read": "Read widgets"},
                    }
                }
            )
        ]
    )
    assert flow is not None
    assert flow["flow_type"] == "client_credentials"
    assert flow["token_url"] == "https://api.widgets.test/oauth/token"
    assert flow["refresh_url"] == "https://api.widgets.test/oauth/token"
    assert not flow.get("authorize_url")
    assert "read" in flow["scopes"]


def test_oauth_flow_from_schemes_authorization_code():
    from utils.openapi_discovery import oauth_flow_from_schemes

    flow = oauth_flow_from_schemes(
        [
            _oauth2_scheme(
                {
                    "authorizationCode": {
                        "authorizationUrl": "https://api.widgets.test/oauth/authorize",
                        "tokenUrl": "https://api.widgets.test/oauth/token",
                        "refreshUrl": "https://api.widgets.test/oauth/refresh",
                        "scopes": {"read": "Read", "write": "Write"},
                    }
                }
            )
        ]
    )
    assert flow["flow_type"] == "authorization_code"
    assert flow["authorize_url"] == "https://api.widgets.test/oauth/authorize"
    assert flow["token_url"] == "https://api.widgets.test/oauth/token"
    assert flow["refresh_url"] == "https://api.widgets.test/oauth/refresh"


def test_oauth_flow_from_schemes_none_when_no_oauth():
    from utils.openapi_discovery import (
        oauth_flow_from_schemes,
        SecurityScheme,
        AuthSchemeType,
    )

    flow = oauth_flow_from_schemes(
        [SecurityScheme(name="k", scheme_type=AuthSchemeType.API_KEY)]
    )
    assert flow is None


# --------------------------------------------------------------------------- #
# 6. runtime — the token-exchange request honors the provider grant_type
#    (pure helper in utils.oauth_exchange — no FastAPI app import needed)
# --------------------------------------------------------------------------- #
def test_exchange_request_client_credentials_omits_code():
    from utils.oauth_exchange import build_token_exchange_data

    data = build_token_exchange_data(
        provider={"grant_type": "client_credentials"},
        code="ignored-auth-code",
        redirect_uri="https://app.rsync.ai/callback",
        client_id="cid",
        client_secret="secret",
    )
    assert data["grant_type"] == "client_credentials"
    assert "code" not in data
    assert "redirect_uri" not in data
    assert data["client_id"] == "cid"
    assert data["client_secret"] == "secret"


def test_exchange_request_authorization_code_includes_code():
    from utils.oauth_exchange import build_token_exchange_data

    data = build_token_exchange_data(
        provider={"grant_type": "authorization_code"},
        code="the-auth-code",
        redirect_uri="https://app.rsync.ai/callback",
        client_id="cid",
        client_secret="secret",
    )
    assert data["grant_type"] == "authorization_code"
    assert data["code"] == "the-auth-code"
    assert data["redirect_uri"] == "https://app.rsync.ai/callback"


def test_exchange_request_defaults_to_authorization_code():
    from utils.oauth_exchange import build_token_exchange_data

    data = build_token_exchange_data(
        provider={},  # no grant_type declared → preserve legacy default
        code="the-auth-code",
        redirect_uri="https://app.rsync.ai/callback",
        client_id="cid",
        client_secret="secret",
    )
    assert data["grant_type"] == "authorization_code"
    assert data["code"] == "the-auth-code"
