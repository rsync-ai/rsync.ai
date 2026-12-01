"""
Phase 13a tests — `/v1/generate` discovery-session fast path.

Covers:
  - Fast path returns None (falls through) when:
      * session_id missing
      * session not found in store
      * contract.can_generate=False
      * protocol != graphql
  - Fast path renders ConnectorSpec from contract via build_graphql_spec
  - Fast path writes versioned-layout artifacts (latest.json + versions/<v>/...)
  - Fast path skips disk write when save_artifacts=False
  - Builder errors surface as success=False with error_stage
  - Response carries protocol, operation_count, quality_tier, workflow_stages
  - Generated metadata loads cleanly via the orchestrator's discovery layout

VERSION: 1.0.0
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from schemas.contract import (
    Dimension,
    Fact,
    FactSource,
    empty_contract,
)
from utils.session_store import (
    InMemorySessionStore,
    _reset_store_for_tests,
)
from utils import vendor_registry


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolated_store():
    """Each test gets a fresh in-memory session store + empty vendor registry."""
    _reset_store_for_tests(InMemorySessionStore())
    vendor_registry._reset_cache_for_tests()
    yield
    _reset_store_for_tests(None)
    vendor_registry._reset_cache_for_tests()


@pytest.fixture
def graphql_contract_in_store():
    """Build a complete GraphQL contract and write it into the session store."""
    from utils.session_store import get_session_store
    import asyncio

    contract = empty_contract("sess-graphql-1", "shopify")
    for dim, value in (
        (Dimension.PROTOCOL, "graphql"),
        (Dimension.BASE_URL, "https://{shop}.myshopify.com/admin/api/2024-10/graphql.json"),
        (Dimension.AUTH_TYPE, "shopify"),
        (Dimension.OPERATIONS, ["order", "orders"]),
    ):
        contract.set_fact(Fact(
            dimension=dim, value=value, confidence=1.0, source=FactSource.VENDOR_YAML,
        ))
    contract.set_fact(Fact(
        dimension=Dimension.RUNTIME_FIELDS,
        value=[
            {"name": "shop", "required": True},
            {"name": "access_token", "required": True, "secret": True},
        ],
        confidence=1.0, source=FactSource.VENDOR_YAML,
    ))
    contract.metadata["supported_auth_methods"] = [
        {
            "method": "custom_header",
            "header_name": "X-Shopify-Access-Token",
            "header_prefix": "",
            "config_keys": ["access_token"],
        },
    ]
    contract.evaluate()
    assert contract.can_generate is True

    async def _put():
        store = await get_session_store()
        await store.put(contract)

    asyncio.run(_put())
    return contract


# ---------------------------------------------------------------------------
# Fast-path branching (None means "fall through to agentic pipeline")
# ---------------------------------------------------------------------------


class TestFastPathBranching:
    @pytest.mark.asyncio
    async def test_returns_none_when_session_id_missing(self):
        from agents.session_fast_path import try_session_fast_path
        result = await try_session_fast_path(
            api_name="shopify", session_id=None, canonical_id="shopify",
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_session_not_found(self):
        from agents.session_fast_path import try_session_fast_path
        result = await try_session_fast_path(
            api_name="shopify", session_id="not-a-real-session",
            canonical_id="shopify",
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_can_generate_false(self):
        from utils.session_store import get_session_store
        from agents.session_fast_path import try_session_fast_path

        c = empty_contract("incomplete-sess", "x")
        c.evaluate()  # missing critical dims
        assert c.can_generate is False
        store = await get_session_store()
        await store.put(c)

        result = await try_session_fast_path(
            api_name="x", session_id="incomplete-sess", canonical_id="x",
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_for_non_graphql_protocol(self):
        from utils.session_store import get_session_store
        from agents.session_fast_path import try_session_fast_path

        c = empty_contract("rest-sess", "stripe")
        for dim, val in (
            (Dimension.PROTOCOL, "rest"),
            (Dimension.BASE_URL, "https://api.stripe.com/v1"),
            (Dimension.AUTH_TYPE, "bearer"),
            (Dimension.OPERATIONS, ["list_charges"]),
        ):
            c.set_fact(Fact(dimension=dim, value=val, confidence=1.0,
                            source=FactSource.USER_PROVIDED))
        c.evaluate()
        assert c.can_generate is True
        store = await get_session_store()
        await store.put(c)

        result = await try_session_fast_path(
            api_name="stripe", session_id="rest-sess", canonical_id="stripe",
        )
        # REST falls through (Phase 13a only wires graphql)
        assert result is None


# ---------------------------------------------------------------------------
# Fast-path rendering
# ---------------------------------------------------------------------------


class TestFastPathRendering:
    @pytest.mark.asyncio
    async def test_renders_graphql_spec_dry_run(self, graphql_contract_in_store):
        """save_artifacts=False → no files written, but generation succeeds."""
        from agents.session_fast_path import try_session_fast_path

        resp = await try_session_fast_path(
            api_name="shopify", session_id="sess-graphql-1",
            canonical_id="shopify", save_artifacts=False,
        )
        assert resp is not None
        assert resp["success"] is True
        assert resp["connector_name"] == "shopify"
        assert resp["protocol"] == "graphql"
        assert resp["operation_count"] >= 1
        assert resp["quality_tier"] == "silver"
        stages = {s["name"]: s["status"] for s in resp["workflow_stages"]}
        assert stages["build"] == "completed"
        assert stages["persist"] == "skipped"

    @pytest.mark.asyncio
    async def test_renders_and_writes_versioned_layout(
        self, graphql_contract_in_store, tmp_path,
    ):
        """save_artifacts=True writes connector.py + metadata.json + latest.json
        in the layout the orchestrator's server_manager expects."""
        from agents.session_fast_path import try_session_fast_path

        resp = await try_session_fast_path(
            api_name="shopify", session_id="sess-graphql-1",
            canonical_id="shopify", save_artifacts=True,
            output_dir=str(tmp_path / "shopify"),
        )
        assert resp is not None and resp["success"], resp.get("error_message")

        out = tmp_path / "shopify"
        assert (out / "connector.py").exists()
        assert (out / "requirements.txt").exists()
        assert (out / "Dockerfile").exists()
        assert (out / "__init__.py").exists()
        assert (out / "metadata.json").exists()

        # Versioned layout — orchestrator's server_manager looks for latest.json
        # → current_version → versions/<v>/metadata.json
        latest = json.loads((out / "latest.json").read_text())
        assert latest["current_version"] == "v1.0.0"
        assert (out / "versions" / "v1.0.0" / "metadata.json").exists()

        # Generated connector.py must parse as valid Python
        import ast
        ast.parse((out / "connector.py").read_text())

        # And metadata must be parseable JSON
        meta = json.loads((out / "metadata.json").read_text())
        assert meta.get("connector_type") or meta.get("name")

    @pytest.mark.asyncio
    async def test_builder_error_surfaces_with_stage(
        self, graphql_contract_in_store,
    ):
        """If the builder raises, we return success=False with error_stage,
        not a 500 — important for the frontend's error UX."""
        from agents.session_fast_path import try_session_fast_path

        with patch(
            "generator.builder.ConnectorBuilder.build",
            side_effect=RuntimeError("synthetic builder failure"),
        ):
            resp = await try_session_fast_path(
                api_name="shopify", session_id="sess-graphql-1",
                canonical_id="shopify", save_artifacts=False,
            )

        assert resp is not None
        assert resp["success"] is False
        assert resp["error_stage"] == "builder"
        assert "synthetic builder failure" in (resp.get("error_message") or "")


class TestOAuthProviderRegistration:
    """The OAuth providers.json writeback must preserve the friendly display
    name. Using spec.name (the lowercase identifier) downcased 'Pipedrive' →
    'pipedrive' on merge."""

    def test_provider_name_uses_display_name_not_id(self, tmp_path):
        from agents.session_fast_path import _upsert_oauth_provider_safe
        from schemas.spec import (
            AuthConfig, AuthType, ConnectorCategory, ConnectorSpec,
            OperationConfig, OperationType, Protocol, SupportedAuthMethod,
        )

        oauth_dir = tmp_path / "mcp-connectors" / "oauth"
        oauth_dir.mkdir(parents=True)
        providers = oauth_dir / "providers.json"
        providers.write_text(json.dumps({
            "pipedrive": {
                "name": "Pipedrive",
                "auth_url": "https://oauth.pipedrive.com/oauth/authorize",
                "token_url": "https://oauth.pipedrive.com/oauth/token",
                "category": "crm",
            }
        }))
        out = tmp_path / "mcp-connectors" / "public" / "pipedrive"
        out.mkdir(parents=True)

        core = ("test_connection", "validate_config", "discover_schema", "get_capabilities")
        spec = ConnectorSpec(
            name="pipedrive",
            display_name="Pipedrive",
            category=ConnectorCategory.API_SAAS,
            protocol=Protocol.REST,
            base_url="https://api.pipedrive.com/v1",
            auth=AuthConfig(
                type=AuthType.API_KEY,
                header_name="x-api-token",
                supported_methods=[SupportedAuthMethod(
                    method=AuthType.OAUTH2, header_name="Authorization",
                    header_prefix="Bearer", config_keys=["access_token"],
                )],
            ),
            operations=[OperationConfig(name=n, type=OperationType.CORE) for n in core]
            + [OperationConfig(name="export", type=OperationType.SOURCE)],
        )

        _upsert_oauth_provider_safe(out, spec)

        reg = json.loads(providers.read_text())
        assert reg["pipedrive"]["name"] == "Pipedrive"  # not downcased to "pipedrive"


# NOTE: An end-to-end test of /v1/generate via TestClient is exercised against
# the live tool-generator container via the Phase 13a smoke test (curl from
# the test runner) rather than via FastAPI TestClient. The reason: the
# integration.py module has relative imports that only resolve when loaded
# as src.agents.tool_generator.agents.integration (the production layout) —
# our test sys.path inserts tool_generator/ as a top-level package, which
# breaks `..schemas` paths inside orchestrator.py.
