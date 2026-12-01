"""OAuth2 flow-type capture — pipeline-driving layers (in-container, not the gate).

These exercise the real spec-first pipeline (build_contract_from_spec →
build_rest_spec) and the provider-registry upsert, so they import the generator
``agents`` package. That package name collides with the repo-root ``agents`` in
the full CI llm-service lane, so this file is in the ci.yml ``--ignore`` list and
runs via the in-container Tier-1 loop (see docs/runbook.md). The pure layers stay
in the gate in ``test_oauth_flow_capture.py``.

  3. discoverer build_contract_from_spec stores contract.metadata['oauth_flow']
  4. architect  build_rest_spec sets auth.grant_type + endpoints
  5. registry   both provider-upsert paths write grant_type + refresh_url
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import types
from pathlib import Path

# Bootstrap so `schemas`/`utils`/`agents` resolve to the tool_generator package
# when pytest is invoked from the tool_generator dir (the in-container loop).
_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from schemas.spec import AuthConfig, AuthType


def _cc_spec() -> dict:
    """Minimal OpenAPI 3.x declaring an OAuth2 clientCredentials flow."""
    return {
        "openapi": "3.0.0",
        "info": {"title": "Widgets CC", "version": "1.0"},
        "servers": [{"url": "https://api.widgets.test"}],
        "paths": {
            "/widgets": {
                "get": {
                    "operationId": "listWidgets",
                    "responses": {"200": {"description": "ok"}},
                }
            }
        },
        "components": {
            "securitySchemes": {
                "oauth2cc": {
                    "type": "oauth2",
                    "flows": {
                        "clientCredentials": {
                            "tokenUrl": "https://api.widgets.test/oauth/token",
                            "refreshUrl": "https://api.widgets.test/oauth/token",
                            "scopes": {"read": "Read widgets"},
                        }
                    },
                }
            }
        },
        "security": [{"oauth2cc": ["read"]}],
    }


def _ac_spec() -> dict:
    """OpenAPI 3.x declaring an OAuth2 authorizationCode flow with all 3 URLs."""
    return {
        "openapi": "3.0.0",
        "info": {"title": "Widgets AC", "version": "1.0"},
        "servers": [{"url": "https://api.widgets.test"}],
        "paths": {
            "/widgets": {
                "get": {
                    "operationId": "listWidgets",
                    "responses": {"200": {"description": "ok"}},
                }
            }
        },
        "components": {
            "securitySchemes": {
                "oauth2ac": {
                    "type": "oauth2",
                    "flows": {
                        "authorizationCode": {
                            "authorizationUrl": "https://api.widgets.test/oauth/authorize",
                            "tokenUrl": "https://api.widgets.test/oauth/token",
                            "refreshUrl": "https://api.widgets.test/oauth/refresh",
                            "scopes": {"read": "Read", "write": "Write"},
                        }
                    },
                }
            }
        },
        "security": [{"oauth2ac": ["read"]}],
    }


# --------------------------------------------------------------------------- #
# 3. discoverer — build_contract_from_spec stores the flow on contract.metadata
# --------------------------------------------------------------------------- #
def test_build_contract_stores_oauth_flow():
    from agents.discoverer import build_contract_from_spec

    contract = asyncio.run(
        build_contract_from_spec(
            "widgets_cc",
            openapi_spec=json.dumps(_cc_spec()),
            base_url="https://api.widgets.test",
        )
    )
    assert contract is not None
    flow = contract.metadata.get("oauth_flow")
    assert flow is not None, "spec-declared OAuth flow was dropped by the discoverer"
    assert flow["flow_type"] == "client_credentials"
    assert flow["token_url"] == "https://api.widgets.test/oauth/token"


# --------------------------------------------------------------------------- #
# 4. architect — build_rest_spec sets auth.grant_type + endpoints
# --------------------------------------------------------------------------- #
def test_build_rest_spec_propagates_client_credentials():
    from agents.discoverer import build_contract_from_spec
    from agents.architect_rest import build_rest_spec

    contract = asyncio.run(
        build_contract_from_spec(
            "widgets_cc",
            openapi_spec=json.dumps(_cc_spec()),
            base_url="https://api.widgets.test",
        )
    )
    rest = build_rest_spec(contract)
    assert rest.auth.type == AuthType.OAUTH2
    assert rest.auth.grant_type == "client_credentials"
    assert rest.auth.token_url == "https://api.widgets.test/oauth/token"
    assert rest.auth.refresh_url == "https://api.widgets.test/oauth/token"


def test_build_rest_spec_propagates_authorization_code():
    from agents.discoverer import build_contract_from_spec
    from agents.architect_rest import build_rest_spec

    contract = asyncio.run(
        build_contract_from_spec(
            "widgets_ac",
            openapi_spec=json.dumps(_ac_spec()),
            base_url="https://api.widgets.test",
        )
    )
    rest = build_rest_spec(contract)
    assert rest.auth.type == AuthType.OAUTH2
    assert rest.auth.grant_type == "authorization_code"
    assert rest.auth.authorize_url == "https://api.widgets.test/oauth/authorize"
    assert rest.auth.token_url == "https://api.widgets.test/oauth/token"
    assert rest.auth.refresh_url == "https://api.widgets.test/oauth/refresh"
    assert set(rest.auth.oauth_scopes or []) >= {"read", "write"}


# --------------------------------------------------------------------------- #
# 5. registry — provider upsert writes grant_type + refresh_url
# --------------------------------------------------------------------------- #
def test_provider_upsert_writes_grant_type(tmp_path: Path):
    from agents.session_fast_path import _upsert_oauth_provider_safe

    providers_json = tmp_path / "oauth" / "providers.json"
    providers_json.parent.mkdir(parents=True)
    providers_json.write_text("{}\n")
    output_dir = tmp_path / "connectors" / "widgets-cc"
    output_dir.mkdir(parents=True)

    auth = AuthConfig(
        type=AuthType.OAUTH2,
        oauth_provider="widgets-cc",
        grant_type="client_credentials",
        token_url="https://api.widgets.test/oauth/token",
        refresh_url="https://api.widgets.test/oauth/token",
        oauth_scopes=["read"],
    )
    spec = types.SimpleNamespace(
        auth=auth, name="widgets-cc", display_name="Widgets CC",
        base_url="https://api.widgets.test",
    )
    _upsert_oauth_provider_safe(output_dir, spec)

    entry = json.loads(providers_json.read_text())["widgets-cc"]
    assert entry["grant_type"] == "client_credentials"
    assert entry["refresh_url"] == "https://api.widgets.test/oauth/token"


def test_provider_upsert_from_metadata_writes_grant_type(tmp_path: Path):
    """The deploy path (DeploymentService) only has metadata.json, not a spec."""
    from agents.session_fast_path import _upsert_oauth_provider_from_metadata

    providers_json = tmp_path / "oauth" / "providers.json"
    providers_json.parent.mkdir(parents=True)
    providers_json.write_text("{}\n")
    output_dir = tmp_path / "connectors" / "widgets-cc"
    output_dir.mkdir(parents=True)

    metadata = {
        "auth_type": "oauth2",
        "oauth_provider": "widgets-cc",
        "authorize_url": "https://api.widgets.test/oauth/authorize",
        "token_url": "https://api.widgets.test/oauth/token",
        "refresh_url": "https://api.widgets.test/oauth/refresh",
        "grant_type": "authorization_code",
        "oauth_scopes": ["read", "write"],
        "base_url": "https://api.widgets.test",
    }
    _upsert_oauth_provider_from_metadata(output_dir, metadata)

    entry = json.loads(providers_json.read_text())["widgets-cc"]
    assert entry["grant_type"] == "authorization_code"
    assert entry["refresh_url"] == "https://api.widgets.test/oauth/refresh"
