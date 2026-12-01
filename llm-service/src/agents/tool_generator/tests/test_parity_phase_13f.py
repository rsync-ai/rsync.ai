"""
Phase 13f tests — fast-path parity with the legacy orchestrator pipeline.

Audit found that fast-path generated connectors were missing artifacts that
make built-in connectors first-class citizens in the UI:
  - logo download (Simple Icons / Devicons / Worldvectorlogo / Clearbit)
  - OAuth provider registration in shared/mcp-connectors/oauth/providers.json
  - rich latest.json with timestamps + changelog
  - status="active" instead of forever-stuck "draft"

Covers:
  - Fast path now writes a richer latest.json (changelog + updated_at + all_versions)
  - Status is promoted to "active" on successful pre-flight
  - A failed pre-flight refuses the connector and writes nothing (2026-10-05;
    it used to be written with status "draft")
  - OAuth provider registration: skipped for non-oauth specs
  - OAuth provider registration: triggered for spec.auth.type=oauth2
  - OAuth provider registration: triggered when supported_methods includes oauth2
  - OAuth provider registration: handles missing providers.json gracefully
  - Logo download: best-effort, never raises (works offline)
  - Logo download: tries connector_id, display_name, and stripped base name
  - All side-effects fail-safe — generation succeeds even if helpers fail

VERSION: 1.0.0
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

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
from schemas.spec import (
    AuthConfig,
    AuthType,
    ConnectorCategory,
    ConnectorSpec,
    GraphQLOperation,
    OperationConfig,
    OperationType,
    Protocol,
    SupportedAuthMethod,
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
def isolated_state():
    _reset_store_for_tests(InMemorySessionStore())
    vendor_registry._reset_cache_for_tests()
    yield
    _reset_store_for_tests(None)
    vendor_registry._reset_cache_for_tests()


@pytest.fixture
def graphql_session():
    """Build a complete GraphQL contract → session store."""
    from utils.session_store import get_session_store
    import asyncio

    contract = empty_contract("parity-sess", "shopify")
    for dim, value in (
        (Dimension.PROTOCOL, "graphql"),
        (Dimension.BASE_URL, "https://{shop}.myshopify.com/admin/api/2024-10/graphql.json"),
        (Dimension.AUTH_TYPE, "shopify"),
        (Dimension.OPERATIONS, ["order"]),
    ):
        contract.set_fact(Fact(
            dimension=dim, value=value, confidence=1.0, source=FactSource.VENDOR_YAML,
        ))
    contract.metadata["supported_auth_methods"] = [
        {"method": "custom_header", "header_name": "X-Shopify-Access-Token",
         "header_prefix": "", "config_keys": ["access_token"]},
    ]
    contract.evaluate()
    asyncio.run(_put_to_store(contract))
    return contract


async def _put_to_store(contract):
    from utils.session_store import get_session_store
    store = await get_session_store()
    await store.put(contract)


# ---------------------------------------------------------------------------
# latest.json richness
# ---------------------------------------------------------------------------


class TestLatestJsonRichness:
    @pytest.mark.asyncio
    async def test_latest_json_has_changelog_and_timestamps(
        self, graphql_session, tmp_path,
    ):
        from agents.session_fast_path import try_session_fast_path

        # Don't actually download a logo or upsert OAuth (focus the test on latest.json)
        with patch("agents.session_fast_path._download_logo_safe") as no_logo, \
             patch("agents.session_fast_path._upsert_oauth_provider_safe") as no_oauth:
            no_logo.return_value = None
            no_oauth.return_value = None
            resp = await try_session_fast_path(
                api_name="shopify-rich",
                session_id="parity-sess",
                canonical_id="shopify-rich",
                save_artifacts=True,
                output_dir=str(tmp_path / "shopify-rich"),
            )
        assert resp["success"]

        latest = json.loads((tmp_path / "shopify-rich" / "latest.json").read_text())
        # Phase 13f shape — matches session_fast_path's _write_latest_json
        assert latest["current_version"] == "v1.0.0"
        assert "updated_at" in latest
        assert latest["all_versions"] == ["v1.0.0"]
        assert latest["deprecated_versions"] == []
        assert "changelog" in latest
        assert "v1.0.0" in latest["changelog"]
        v1 = latest["changelog"]["v1.0.0"]
        assert "released" in v1
        assert v1["validation_passed"] is True
        assert v1["breaking_changes"] is False


# ---------------------------------------------------------------------------
# Status promotion
# ---------------------------------------------------------------------------


class TestStatusPromotion:
    @pytest.mark.asyncio
    async def test_passing_preflight_writes_active_status(
        self, graphql_session, tmp_path,
    ):
        from agents.session_fast_path import try_session_fast_path
        with patch("agents.session_fast_path._download_logo_safe"), \
             patch("agents.session_fast_path._upsert_oauth_provider_safe"):
            resp = await try_session_fast_path(
                api_name="shopify-active",
                session_id="parity-sess",
                canonical_id="shopify-active",
                save_artifacts=True,
                output_dir=str(tmp_path / "shopify-active"),
            )
        assert resp["success"]
        meta = json.loads((tmp_path / "shopify-active" / "metadata.json").read_text())
        assert meta["status"] == "active"
        assert meta["quality_tier"] == "silver"

    @pytest.mark.asyncio
    async def test_failed_preflight_writes_nothing(
        self, graphql_session, tmp_path,
    ):
        """Builder emits broken Python → preflight catches it → the connector
        is refused and no metadata.json is written."""
        from agents.session_fast_path import try_session_fast_path
        from generator.builder import GeneratedConnector

        broken = GeneratedConnector(
            name="shopify-bad",
            code="def syntax_err( :::",
            metadata=json.dumps({
                "id": "shopify-bad",
                "name": "Shopify Bad",
                "connector_type": "shopify-bad",
                "version": "1.0.0",
                "supports_source": True,
                "configuration_schema": {},
            }),
            requirements="requests",
            dockerfile="FROM python:3.11",
        )
        with patch("generator.builder.ConnectorBuilder.build", return_value=broken), \
             patch("agents.session_fast_path._download_logo_safe"), \
             patch("agents.session_fast_path._upsert_oauth_provider_safe"):
            resp = await try_session_fast_path(
                api_name="shopify-bad",
                session_id="parity-sess",
                canonical_id="shopify-bad",
                save_artifacts=True,
                output_dir=str(tmp_path / "shopify-bad"),
            )
        assert resp["success"] is False
        assert resp["error_stage"] == "preflight"
        assert not (tmp_path / "shopify-bad" / "metadata.json").exists()


# ---------------------------------------------------------------------------
# OAuth provider registration
# ---------------------------------------------------------------------------


def _spec_with_oauth(**overrides) -> ConnectorSpec:
    return ConnectorSpec(
        name="acme-oauth",
        display_name="Acme OAuth",
        category=ConnectorCategory.API_SAAS,
        protocol=Protocol.GRAPHQL,
        base_url="https://api.acme.com/graphql",
        auth=AuthConfig(
            type=AuthType.OAUTH2,
            oauth_provider="acme",
            oauth_scopes=["read", "write"],
            authorize_url="https://acme.com/oauth/authorize",
            token_url="https://acme.com/oauth/token",
            **overrides,
        ),
        operations=[
            OperationConfig(name="test_connection", type=OperationType.CORE),
            OperationConfig(name="validate_config", type=OperationType.CORE),
            OperationConfig(name="discover_schema", type=OperationType.CORE),
            OperationConfig(name="get_capabilities", type=OperationType.CORE),
            OperationConfig(name="export", type=OperationType.SOURCE),
        ],
    )


def _spec_bearer_only() -> ConnectorSpec:
    return ConnectorSpec(
        name="acme-bearer",
        display_name="Acme",
        category=ConnectorCategory.API_SAAS,
        protocol=Protocol.GRAPHQL,
        base_url="https://api.acme.com/graphql",
        auth=AuthConfig(type=AuthType.BEARER),
        operations=[
            OperationConfig(name="test_connection", type=OperationType.CORE),
            OperationConfig(name="validate_config", type=OperationType.CORE),
            OperationConfig(name="discover_schema", type=OperationType.CORE),
            OperationConfig(name="get_capabilities", type=OperationType.CORE),
            OperationConfig(name="export", type=OperationType.SOURCE),
        ],
    )


def _make_oauth_layout(tmp_path: Path) -> Path:
    """Mirror shared/mcp-connectors layout for the OAuth-walk-up logic."""
    (tmp_path / "mcp-connectors" / "oauth").mkdir(parents=True)
    (tmp_path / "mcp-connectors" / "public" / "acme-oauth").mkdir(parents=True)
    (tmp_path / "mcp-connectors" / "oauth" / "providers.json").write_text("{}")
    return tmp_path / "mcp-connectors" / "public" / "acme-oauth"


class TestOAuthRegistration:
    def test_skipped_when_no_oauth_in_spec(self, tmp_path):
        """A pure bearer-auth spec must NOT touch providers.json."""
        from agents.session_fast_path import _upsert_oauth_provider_safe
        out = _make_oauth_layout(tmp_path)
        before = (tmp_path / "mcp-connectors" / "oauth" / "providers.json").read_text()
        _upsert_oauth_provider_safe(out, _spec_bearer_only())
        after = (tmp_path / "mcp-connectors" / "oauth" / "providers.json").read_text()
        assert before == after

    def test_registers_when_oauth2_declared(self, tmp_path):
        from agents.session_fast_path import _upsert_oauth_provider_safe
        out = _make_oauth_layout(tmp_path)
        _upsert_oauth_provider_safe(out, _spec_with_oauth())
        registry = json.loads(
            (tmp_path / "mcp-connectors" / "oauth" / "providers.json").read_text()
        )
        assert "acme" in registry
        entry = registry["acme"]
        assert entry["client_id_env"] == "ACME_CLIENT_ID"
        assert entry["client_secret_env"] == "ACME_CLIENT_SECRET"
        assert entry["auth_url"] == "https://acme.com/oauth/authorize"
        assert entry["token_url"] == "https://acme.com/oauth/token"
        assert entry["scopes"] == "read write"
        assert entry["base_url"] == "https://api.acme.com/graphql"

    def test_registers_when_supported_methods_includes_oauth2(self, tmp_path):
        """Phase 12 multi-auth: even if the default type isn't OAuth, when
        supported_methods includes oauth2 the connector COULD be used with
        OAuth at runtime — register it."""
        from agents.session_fast_path import _upsert_oauth_provider_safe

        spec = _spec_bearer_only()
        spec.auth = AuthConfig(
            type=AuthType.BEARER,                  # default is bearer
            supported_methods=[
                SupportedAuthMethod(
                    method=AuthType.BEARER,
                    header_name="Authorization",
                    header_prefix="Bearer ",
                    config_keys=["access_token"],
                ),
                SupportedAuthMethod(
                    method=AuthType.OAUTH2,        # but oauth2 is also supported
                    header_name="Authorization",
                    header_prefix="Bearer ",
                    config_keys=["oauth_token"],
                ),
            ],
        )
        out = _make_oauth_layout(tmp_path)
        _upsert_oauth_provider_safe(out, spec)
        registry = json.loads(
            (tmp_path / "mcp-connectors" / "oauth" / "providers.json").read_text()
        )
        assert "acme-bearer" in registry  # provider id derived from spec.name

    def test_handles_missing_providers_json(self, tmp_path):
        """If we can't find providers.json by walking up, log + skip — never raise."""
        from agents.session_fast_path import _upsert_oauth_provider_safe
        # No oauth/ directory anywhere
        out = tmp_path / "mcp-connectors" / "public" / "acme-oauth"
        out.mkdir(parents=True)
        # Should not raise
        _upsert_oauth_provider_safe(out, _spec_with_oauth())

    def test_preserves_existing_entries(self, tmp_path):
        """Registering one provider shouldn't clobber others or non-generator fields."""
        from agents.session_fast_path import _upsert_oauth_provider_safe
        out = _make_oauth_layout(tmp_path)
        existing_json = tmp_path / "mcp-connectors" / "oauth" / "providers.json"
        existing_json.write_text(json.dumps({
            "github": {
                "name": "GitHub",
                "auth_url": "https://github.com/login/oauth/authorize",
                "client_id_env": "GITHUB_CLIENT_ID",
                "_generator_internal_field": "preserved",
            },
        }))
        _upsert_oauth_provider_safe(out, _spec_with_oauth())
        registry = json.loads(existing_json.read_text())
        # New entry added
        assert "acme" in registry
        # Existing untouched
        assert registry["github"]["client_id_env"] == "GITHUB_CLIENT_ID"
        assert registry["github"]["_generator_internal_field"] == "preserved"


# ---------------------------------------------------------------------------
# Logo download — best-effort, must never crash generation
# ---------------------------------------------------------------------------


class TestLogoDownload:
    def test_unavailable_downloader_doesnt_raise(self, tmp_path):
        """When logo_downloader can't be imported (offline / dev env without
        the helper), generation must still succeed."""
        from agents.session_fast_path import _download_logo_safe
        out = tmp_path / "out"
        out.mkdir()
        # Patch the import to fail
        with patch.dict(sys.modules, {"utils.logo_downloader": None}):
            # Should not raise even though the helper is missing
            _download_logo_safe("totally-fake-vendor-xyz", out, _spec_bearer_only())

    def test_tries_multiple_candidate_names(self, tmp_path):
        """When the canonical id is `shopify-pf`, the helper should also try
        the display_name and the stripped base ('shopify') so the parent
        vendor's logo gets used.

        Inject a fake `utils.logo_downloader` module into sys.modules — the
        global `src/utils/logo_downloader.py` isn't on the test sys.path.
        """
        from agents.session_fast_path import _download_logo_safe
        import types
        out = tmp_path / "out"
        out.mkdir()

        attempted: list[str] = []
        def fake_download(name, _output_dir):
            attempted.append(name)
            return (True, "logo.svg") if name == "shopify" else (False, None)

        # Phase 13f: the helper tries both module paths because in production
        # `utils` resolves to the tool-generator's local utils package, not
        # src/utils. Mock both so the test works regardless of which one
        # Python finds first.
        fake_module = types.ModuleType("logo_downloader_stub")
        fake_module.download_logo = fake_download
        with patch.dict(sys.modules, {
            "src.utils.logo_downloader": fake_module,
            "utils.logo_downloader": fake_module,
        }):
            spec = _spec_bearer_only()
            spec.display_name = "Shopify"
            _download_logo_safe("shopify-pf", out, spec)

        # Tried at least the canonical id and the stripped base.
        # display_name may or may not appear depending on order; we
        # short-circuit on first success.
        assert "shopify-pf" in attempted
        # The helper stops after the first success; "shopify" succeeded so
        # it must have been attempted (and succeeded).
        assert "shopify" in attempted

    def test_failure_silent(self, tmp_path):
        """All candidate names fail → no exception, just log."""
        from agents.session_fast_path import _download_logo_safe
        import types
        out = tmp_path / "out"
        out.mkdir()
        fake_module = types.ModuleType("logo_downloader_stub")
        fake_module.download_logo = lambda *_: (False, None)
        with patch.dict(sys.modules, {
            "src.utils.logo_downloader": fake_module,
            "utils.logo_downloader": fake_module,
        }):
            _download_logo_safe("anything", out, _spec_bearer_only())
        # No exception means pass
