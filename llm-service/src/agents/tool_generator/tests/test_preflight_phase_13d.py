"""
Phase 13d tests — pre-flight validation of generated connectors.

Covers:

  preflight_check() — pure function
    - Healthy code + metadata + spec → passed=True, no issues
    - Syntax error in connector.py → PRE001 error
    - Non-syntax parse error → PRE002 error
    - Invalid metadata JSON → PRE010 error
    - Metadata not an object → PRE011 error
    - Missing required keys → PRE012 error
    - Missing both name + id → PRE013 error
    - Missing configuration_schema → PRE014 warning (not blocking)
    - GraphQL spec with broken query template → graphql_validator error
      surfaces with original GQL### code
    - Non-graphql spec → graphql validator skipped silently
    - Errors trigger quality_tier_suggestion="draft"
    - Warnings alone don't trigger quality_tier downgrade

  Fast-path integration
    - When preflight passes: response has quality_tier="silver" +
      no preflight_issues key + workflow stage "preflight: completed"
    - When preflight fails: the connector is refused — success=False,
      preflight_issues populated, error_message + error_stage set, and
      nothing written, so a working version on disk is never replaced
      (2026-10-05; it used to be saved as a "draft" with success=True)

VERSION: 1.0.0
"""

from __future__ import annotations

import json
import os
import sys
from unittest.mock import patch

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from agents.preflight import (
    PreflightIssue,
    PreflightResult,
    issues_to_response_dict,
    preflight_check,
)
from schemas.contract import (
    Dimension,
    Fact,
    FactSource,
    empty_contract,
)
from schemas.spec import (
    AuthConfig,
    AuthType,
    ConnectorCategory,
    ConnectorSpec,
    GraphQLOperation,
    OperationConfig,
    OperationType,
    Protocol,
)
from utils.session_store import (
    InMemorySessionStore,
    _reset_store_for_tests,
)
from utils import vendor_registry


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

VALID_CODE = """
import requests

def test_connection(config):
    return {"success": True}
"""

VALID_METADATA = json.dumps({
    "id": "acme",
    "name": "Acme",
    "connector_type": "acme",
    "version": "1.0.0",
    "supports_source": True,
    "configuration_schema": {"type": "object", "properties": {}},
}, indent=2)


def _graphql_spec(*, query_template: str = None) -> ConnectorSpec:
    """Build a minimal valid GraphQL spec; optionally inject a bad query."""
    op = GraphQLOperation(
        operation_name="ping",
        query_template=query_template or "query { ping }",
        return_type="String",
    )
    return ConnectorSpec(
        name="acme",
        display_name="Acme",
        category=ConnectorCategory.API_SAAS,
        protocol=Protocol.GRAPHQL,
        base_url="https://api.example.com/graphql",
        auth=AuthConfig(type=AuthType.BEARER),
        operations=[
            OperationConfig(name="test_connection", type=OperationType.CORE),
            OperationConfig(name="validate_config", type=OperationType.CORE),
            OperationConfig(name="discover_schema", type=OperationType.CORE),
            OperationConfig(name="get_capabilities", type=OperationType.CORE),
            OperationConfig(name="export", type=OperationType.SOURCE),
            OperationConfig(name="ping", type=OperationType.SOURCE, graphql=op),
        ],
    )


def _rest_spec() -> ConnectorSpec:
    return ConnectorSpec(
        name="acme",
        display_name="Acme",
        category=ConnectorCategory.API_SAAS,
        protocol=Protocol.REST,
        base_url="https://api.example.com",
        auth=AuthConfig(type=AuthType.BEARER),
        operations=[
            OperationConfig(name="test_connection", type=OperationType.CORE),
            OperationConfig(name="validate_config", type=OperationType.CORE),
            OperationConfig(name="discover_schema", type=OperationType.CORE),
            OperationConfig(name="get_capabilities", type=OperationType.CORE),
            OperationConfig(name="export", type=OperationType.SOURCE),
        ],
    )


# ---------------------------------------------------------------------------
# preflight_check unit tests
# ---------------------------------------------------------------------------


class TestPreflightHappyPath:
    def test_healthy_inputs_pass(self):
        result = preflight_check(
            connector_code=VALID_CODE,
            metadata_json=VALID_METADATA,
            spec=_graphql_spec(),
        )
        assert result.passed is True
        assert result.errors == []
        assert result.quality_tier_suggestion is None

    def test_no_spec_skips_graphql_validation(self):
        result = preflight_check(
            connector_code=VALID_CODE,
            metadata_json=VALID_METADATA,
            spec=None,
        )
        assert result.passed is True

    def test_rest_spec_skips_graphql_validation(self):
        # Even a REST spec with no graphql ops should pass — the validator
        # only runs for protocol=graphql.
        result = preflight_check(
            connector_code=VALID_CODE,
            metadata_json=VALID_METADATA,
            spec=_rest_spec(),
        )
        assert result.passed is True


class TestSyntaxErrors:
    def test_syntax_error_blocks(self):
        result = preflight_check(
            connector_code="def broken( :",
            metadata_json=VALID_METADATA,
        )
        assert result.passed is False
        assert any(i.code == "PRE001" for i in result.errors)
        assert result.quality_tier_suggestion == "draft"

    def test_empty_code_passes_syntax(self):
        # Empty file is valid Python — passes syntax (other checks may catch issues)
        result = preflight_check(
            connector_code="",
            metadata_json=VALID_METADATA,
        )
        # No syntax error from empty file
        assert all(i.code not in ("PRE001", "PRE002") for i in result.errors)


class TestMetadataErrors:
    def test_invalid_json_blocks(self):
        result = preflight_check(
            connector_code=VALID_CODE,
            metadata_json="not even close to json {",
        )
        assert result.passed is False
        assert any(i.code == "PRE010" for i in result.errors)

    def test_metadata_not_an_object(self):
        result = preflight_check(
            connector_code=VALID_CODE,
            metadata_json='["array", "instead"]',
        )
        assert result.passed is False
        assert any(i.code == "PRE011" for i in result.errors)

    def test_missing_required_keys(self):
        bad_meta = json.dumps({
            "name": "Acme",
            "id": "acme",
            # missing connector_type / version / supports_source
        })
        result = preflight_check(
            connector_code=VALID_CODE,
            metadata_json=bad_meta,
        )
        err = next(i for i in result.errors if i.code == "PRE012")
        assert "connector_type" in err.message
        assert "version" in err.message
        assert "supports_source" in err.message

    def test_missing_both_name_and_id(self):
        bad_meta = json.dumps({
            "connector_type": "acme",
            "version": "1.0.0",
            "supports_source": True,
            "configuration_schema": {},
        })
        result = preflight_check(
            connector_code=VALID_CODE,
            metadata_json=bad_meta,
        )
        assert any(i.code == "PRE013" for i in result.errors)

    def test_missing_configuration_schema_warns_not_errors(self):
        bad_meta = json.dumps({
            "id": "acme",
            "name": "Acme",
            "connector_type": "acme",
            "version": "1.0.0",
            "supports_source": True,
            # no configuration_schema or config_schema
        })
        result = preflight_check(
            connector_code=VALID_CODE,
            metadata_json=bad_meta,
        )
        # PRE014 is a warning, not an error
        assert any(i.code == "PRE014" and i.severity == "warning" for i in result.warnings)
        assert result.passed is True   # warnings alone don't fail preflight

    def test_legacy_config_schema_alias_accepted(self):
        meta = json.dumps({
            "id": "acme",
            "name": "Acme",
            "connector_type": "acme",
            "version": "1.0.0",
            "supports_source": True,
            "config_schema": {"type": "object"},  # legacy key
        })
        result = preflight_check(
            connector_code=VALID_CODE,
            metadata_json=meta,
        )
        assert result.passed is True
        assert not any(i.code == "PRE014" for i in result.warnings)


class TestGraphQLValidatorIntegration:
    def test_broken_query_template_surfaces_error(self):
        """A spec with mismatched braces gets caught by the GraphQL validator
        and surfaces as a preflight error with the original GQL### code."""
        spec = _graphql_spec(
            query_template="query Ping { ping {",  # unbalanced braces
        )
        result = preflight_check(
            connector_code=VALID_CODE,
            metadata_json=VALID_METADATA,
            spec=spec,
        )
        assert result.passed is False
        gql_errors = [i for i in result.errors if i.stage == "graphql_validator"]
        assert len(gql_errors) >= 1
        # GraphQL validator codes are GQL00x
        assert all(e.code.startswith("GQL") for e in gql_errors)

    def test_warnings_preserved_separately(self):
        """First-field-name mismatch is a GraphQL validator warning — should
        appear as preflight warning, not error."""
        spec = _graphql_spec()
        spec.operations[-1].graphql.operation_name = "fooBar"
        spec.operations[-1].graphql.query_template = "query FooBar { differentField }"
        result = preflight_check(
            connector_code=VALID_CODE,
            metadata_json=VALID_METADATA,
            spec=spec,
        )
        # The mismatch produces a warning, not an error → preflight still passes
        assert result.passed is True
        assert any(i.code.startswith("GQL") and i.severity == "warning" for i in result.warnings)


class TestResponseProjection:
    def test_issues_to_response_dict(self):
        issues = [
            PreflightIssue(severity="error", code="PRE001", message="x", stage="syntax"),
            PreflightIssue(severity="warning", code="PRE014", message="y", stage="metadata"),
        ]
        out = issues_to_response_dict(issues)
        assert out == [
            {"code": "PRE001", "severity": "error", "stage": "syntax", "message": "x"},
            {"code": "PRE014", "severity": "warning", "stage": "metadata", "message": "y"},
        ]


# ---------------------------------------------------------------------------
# Integration: pre-flight runs inside the session fast path
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolated_store():
    _reset_store_for_tests(InMemorySessionStore())
    vendor_registry._reset_cache_for_tests()
    yield
    _reset_store_for_tests(None)
    vendor_registry._reset_cache_for_tests()


@pytest.fixture
def shopify_session():
    """Build a complete contract → session that drives the fast path."""
    from utils.session_store import get_session_store
    import asyncio

    contract = empty_contract("preflight-sess", "shopify")
    for dim, value in (
        (Dimension.PROTOCOL, "graphql"),
        (Dimension.BASE_URL, "https://{shop}.myshopify.com/admin/api/2024-10/graphql.json"),
        (Dimension.AUTH_TYPE, "shopify"),
        (Dimension.OPERATIONS, ["ping"]),
    ):
        contract.set_fact(Fact(
            dimension=dim, value=value, confidence=1.0, source=FactSource.VENDOR_YAML,
        ))
    contract.metadata["supported_auth_methods"] = [
        {"method": "custom_header", "header_name": "X-Shopify-Access-Token",
         "header_prefix": "", "config_keys": ["access_token"]},
    ]
    contract.evaluate()
    asyncio.run((async_put := _put(contract)))
    return contract


async def _put(contract):
    from utils.session_store import get_session_store
    store = await get_session_store()
    await store.put(contract)


class TestFastPathIntegration:
    @pytest.mark.asyncio
    async def test_healthy_generation_includes_preflight_stage(self, shopify_session, tmp_path):
        from agents.session_fast_path import try_session_fast_path
        resp = await try_session_fast_path(
            api_name="shopify-preflight",
            session_id="preflight-sess",
            canonical_id="shopify-preflight",
            save_artifacts=True,
            output_dir=str(tmp_path / "shopify-preflight"),
        )
        assert resp is not None and resp["success"] is True
        # Phase 13d: preflight stage in the workflow
        stages = {s["name"]: s["status"] for s in resp["workflow_stages"]}
        assert stages.get("preflight") == "completed"
        # Healthy generation → no preflight_issues key in response
        assert "preflight_issues" not in resp
        # Quality stays silver (no downgrade)
        assert resp["quality_tier"] == "silver"

    @pytest.mark.asyncio
    async def test_preflight_failure_refuses_the_connector(self, shopify_session, tmp_path):
        """Force the builder to emit broken Python; preflight should catch it
        and refuse the connector before anything is written."""
        from agents.session_fast_path import try_session_fast_path

        # Patch the builder so it returns a GeneratedConnector with broken code
        from generator.builder import GeneratedConnector
        broken = GeneratedConnector(
            name="shopify-broken",
            code="def syntax_error( :::",   # invalid Python
            metadata=VALID_METADATA,
            requirements="requests==2.31.0",
            dockerfile="FROM python:3.11",
        )
        with patch("generator.builder.ConnectorBuilder.build", return_value=broken):
            resp = await try_session_fast_path(
                api_name="shopify-broken",
                session_id="preflight-sess",
                canonical_id="shopify-broken",
                save_artifacts=True,
                output_dir=str(tmp_path / "shopify-broken"),
            )

        assert resp is not None
        assert resp["success"] is False
        assert resp["status"] == "failed"
        assert resp.get("error_stage") == "preflight"
        assert "preflight_issues" in resp
        codes = [i["code"] for i in resp["preflight_issues"]]
        assert "PRE001" in codes                    # syntax error code

        # Nothing written: a refused connector never replaces a working one
        assert not (tmp_path / "shopify-broken").exists()

        stages = {s["name"]: s["status"] for s in resp["workflow_stages"]}
        assert stages["preflight"] == "failed"
        assert stages["persist"] == "skipped"

    @pytest.mark.asyncio
    async def test_preflight_warnings_dont_downgrade_tier(self, shopify_session, tmp_path):
        """Builder produces metadata WITHOUT configuration_schema → PRE014
        warning. quality_tier should stay silver."""
        from agents.session_fast_path import try_session_fast_path
        from generator.builder import GeneratedConnector

        # Strip configuration_schema from the metadata
        meta_no_schema = json.dumps({
            "id": "shopify-warn",
            "name": "Shopify Warn",
            "connector_type": "shopify-warn",
            "version": "1.0.0",
            "supports_source": True,
        })
        warn_only = GeneratedConnector(
            name="shopify-warn",
            code=VALID_CODE,
            metadata=meta_no_schema,
            requirements="requests==2.31.0",
            dockerfile="FROM python:3.11",
        )
        with patch("generator.builder.ConnectorBuilder.build", return_value=warn_only):
            resp = await try_session_fast_path(
                api_name="shopify-warn",
                session_id="preflight-sess",
                canonical_id="shopify-warn",
                save_artifacts=True,
                output_dir=str(tmp_path / "shopify-warn"),
            )

        assert resp["success"] is True
        # Warnings present but quality stays silver
        assert resp["quality_tier"] == "silver"
        assert "preflight_issues" in resp
        assert all(i["severity"] == "warning" for i in resp["preflight_issues"])
        # No error_stage when only warnings
        assert resp.get("error_stage") is None
