"""
Phase 13b backend tests — verify metadata.json carries supported_auth_methods.

The frontend AuthMethodPicker depends on this field surfacing in the
metadata.json that the orchestrator/api-gateway return to the connection UI.
If the template drops it, the picker never appears and users get the legacy
single-auth form.

Covers:
  - Generated metadata.json includes supported_auth_methods when the spec has them
  - A CREDENTIALED spec that declares no supported_methods still gets an array,
    derived from its flat auth fields by AuthConfig.declared_methods. The
    original premise here was the opposite — omit the field for backward compat
    so old single-auth REST connectors kept an array-free metadata.json — and
    that is superseded by the auth contract (user decision 2026-06-20,
    llm-service/tests/test_connector_auth_contract.py): auth_type != "none"
    now REQUIRES a non-empty array, so an omission is the defect, not the
    compatible choice.
  - auth_type == "none" still emits no array; a public API has no credential
    for the picker to offer, and the contract exempts it.
  - Each method's serialised shape matches the contract the frontend consumes
    (method/header_name/header_prefix/config_keys/description)

VERSION: 1.0.0
"""

from __future__ import annotations

import json
import os
import sys

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from schemas.spec import (
    AuthConfig,
    AuthType,
    ConnectorCategory,
    ConnectorSpec,
    OperationConfig,
    OperationType,
    Protocol,
    SupportedAuthMethod,
)


def _build_metadata(spec: ConnectorSpec) -> dict:
    """Render the metadata template against `spec` and parse the result."""
    from generator.builder import ConnectorBuilder
    builder = ConnectorBuilder()
    template = builder.env.get_template("metadata.json.j2")
    spec.__dict__["connector_type"] = spec.name
    rendered = template.render(spec=spec, generation_timestamp="2026-05-10T00:00:00Z")
    # Test the file actually parses as JSON — catches comma/structure regressions
    return json.loads(rendered)


def _minimal_spec(*, supported_methods=None, auth_type=AuthType.BEARER) -> ConnectorSpec:
    """Build the smallest valid ConnectorSpec for testing the metadata template."""
    return ConnectorSpec(
        name="acme",
        display_name="Acme",
        category=ConnectorCategory.API_SAAS,
        protocol=Protocol.GRAPHQL,
        base_url="https://api.acme.com/graphql",
        auth=AuthConfig(
            type=auth_type,
            supported_methods=supported_methods or [],
        ),
        operations=[
            OperationConfig(name="test_connection", type=OperationType.CORE),
            OperationConfig(name="validate_config", type=OperationType.CORE),
            OperationConfig(name="discover_schema", type=OperationType.CORE),
            OperationConfig(name="get_capabilities", type=OperationType.CORE),
            OperationConfig(name="export", type=OperationType.SOURCE),
        ],
    )


class TestMetadataSupportedAuthMethods:
    def test_derived_from_flat_auth_when_no_supported_methods(self):
        """A credentialed spec with no explicit methods still declares one.

        The scaffolder and every other single-auth producer leave
        supported_methods empty, so without the derivation their metadata.json
        would carry no array and fail the auth contract.
        """
        spec = _minimal_spec()
        meta = _build_metadata(spec)
        assert meta["auth_type"] == "bearer"
        assert meta["supported_auth_methods"] == [{
            "method": "bearer",
            "header_name": "Authorization",
            "header_prefix": "Bearer",
            "config_keys": ["access_token", "token", "api_key"],
            "description": "",
        }]

    def test_omitted_when_the_connector_needs_no_credential(self):
        """auth_type "none" declares nothing — the contract exempts it."""
        spec = _minimal_spec(auth_type=AuthType.NONE)
        meta = _build_metadata(spec)
        assert meta["auth_type"] == "none"
        assert "supported_auth_methods" not in meta

    def test_single_method_emitted(self):
        spec = _minimal_spec(supported_methods=[
            SupportedAuthMethod(
                method=AuthType.CUSTOM_HEADER,
                header_name="X-Shopify-Access-Token",
                header_prefix="",
                config_keys=["access_token"],
                description="Shopify Admin token",
            ),
        ])
        meta = _build_metadata(spec)
        assert "supported_auth_methods" in meta
        assert len(meta["supported_auth_methods"]) == 1
        m = meta["supported_auth_methods"][0]
        assert m == {
            "method": "custom_header",
            "header_name": "X-Shopify-Access-Token",
            "header_prefix": "",
            "config_keys": ["access_token"],
            "description": "Shopify Admin token",
        }

    def test_multiple_methods_emitted_in_order(self):
        spec = _minimal_spec(supported_methods=[
            SupportedAuthMethod(
                method=AuthType.BEARER,
                header_name="Authorization",
                header_prefix="Bearer ",
                config_keys=["access_token", "pat"],
            ),
            SupportedAuthMethod(
                method=AuthType.OAUTH2,
                header_name="Authorization",
                header_prefix="Bearer ",
                config_keys=["oauth_token"],
            ),
            SupportedAuthMethod(
                method=AuthType.API_KEY,
                header_name="X-Custom-Key",
                config_keys=["api_key"],
            ),
        ])
        meta = _build_metadata(spec)
        methods = meta["supported_auth_methods"]
        assert [m["method"] for m in methods] == ["bearer", "oauth2", "api_key"]
        # Header info baked in correctly
        bearer = methods[0]
        assert bearer["header_name"] == "Authorization"
        assert bearer["header_prefix"] == "Bearer "
        assert bearer["config_keys"] == ["access_token", "pat"]
        # API key uses different header
        api_key = methods[2]
        assert api_key["header_name"] == "X-Custom-Key"
        assert api_key["config_keys"] == ["api_key"]

    def test_special_characters_in_strings_escaped(self):
        """The template uses tojson; verify quotes/special chars don't break JSON."""
        spec = _minimal_spec(supported_methods=[
            SupportedAuthMethod(
                method=AuthType.BEARER,
                header_name='X-Custom"Quoted',
                config_keys=["token"],
                description="Has a 'quote' and a \\backslash",
            ),
        ])
        # Just parsing as JSON proves escaping works
        meta = _build_metadata(spec)
        m = meta["supported_auth_methods"][0]
        assert m["header_name"] == 'X-Custom"Quoted'
        assert "quote" in m["description"]
        assert "backslash" in m["description"]

    def test_metadata_json_still_valid_with_field(self):
        """Catch any malformed-JSON regressions from the template insertion."""
        spec = _minimal_spec(supported_methods=[
            SupportedAuthMethod(method=AuthType.BEARER, config_keys=["t"]),
        ])
        meta = _build_metadata(spec)
        # Round-trip through json.dumps to confirm structure is fully serialisable
        assert json.loads(json.dumps(meta))["name"] == "Acme"
