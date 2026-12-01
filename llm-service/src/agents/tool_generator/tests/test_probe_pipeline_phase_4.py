"""
Phase 4 tests — discoverer probe pipeline (URL/HTML protocol detection +
GraphQL doc parsing + optional live introspection).

Covers:
  - HTML fetch is best-effort: 200 OK, non-200, network error, no httpx,
    invalid URL → all return None safely
  - Probe pipeline orchestration:
      * Skipped when vendor registry already filled critical facts
      * Skipped when no docs_url supplied
      * Detects protocol from URL alone, HTML alone, both combined
      * GraphQL detection populates OPERATIONS via doc parser
      * REST detection does NOT call doc parser
      * User-supplied protocol_hint takes precedence over weak signal
      * Live introspection only runs when explicitly enabled AND ops
        not already high-confidence
  - End-to-end with start_discovery: unknown vendor + Shopify-like docs
    yields graphql + populated operations
  - Critical-facts gate: probe doesn't overwrite vendor-supplied facts
  - Evidence chain stored in contract.metadata for UI display

VERSION: 1.0.0
"""

from __future__ import annotations

import os
import sys
from unittest.mock import AsyncMock, patch

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from schemas.contract import (
    CRITICAL_DIMENSIONS,
    Dimension,
    Fact,
    FactSource,
    empty_contract,
)
from agents.discoverer import (
    _fetch_html,
    _has_complete_critical_facts,
    _probe_pipeline,
    start_discovery,
)
from utils import vendor_registry
from utils.session_store import _reset_store_for_tests


# =============================================================================
# Fixture HTML pages
# =============================================================================


SHOPIFY_DOCS_PAGE = """
<html><body>
<h1>order query</h1>
<pre><code class="language-graphql">type Query {
  order(id: ID!): Order
  orders(first: Int): [Order!]!
}
type Mutation {
  orderUpdate(input: OrderInput!): OrderUpdatePayload
}
type Order { id: ID! name: String! }
scalar Money
enum OrderStatus { OPEN CLOSED CANCELLED }
</code></pre>
<pre><code class="language-graphql">query getOrder($id: ID!) {
  order(id: $id) { id name }
}</code></pre>
</body></html>
"""

GITHUB_GRAPHQL_DOCS = """
<pre><code class="language-graphql">type Query {
  viewer: User!
  repository(owner: String!, name: String!): Repository
}
type User { login: String! }
type Repository { name: String! }
</code></pre>
"""

STRIPE_REST_DOCS = """
<h1>Charges</h1>
<p>POST /v1/charges</p>
<pre>curl https://api.stripe.com/v1/charges -d amount=2000</pre>
"""


def _fake_resp(status_code: int, text: str = "", content_type: str = "text/html"):
    """A streamed httpx response (the discoverer reads bodies via aiter_bytes)."""
    resp = type("R", (), {})()
    resp.status_code = status_code
    resp.text = text
    resp.headers = {"content-type": content_type}
    resp.charset_encoding = "utf-8"

    async def _aiter_bytes():
        if text:
            yield text.encode("utf-8")

    resp.aiter_bytes = _aiter_bytes
    return resp


class _StreamOf:
    """What ``client.stream(...)`` returns: enters to the response, or raises."""

    def __init__(self, item):
        self._item = item

    async def __aenter__(self):
        if isinstance(self._item, BaseException):
            raise self._item
        return self._item

    async def __aexit__(self, *a):
        return False


def _patched_get(side_effects):
    """Patch _httpx so each AsyncClient.stream GET yields the next side-effect."""
    items = iter(side_effects)
    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = None
    mock_client.stream = lambda *a, **kw: _StreamOf(next(items))

    mod = type("Mod", (), {})
    mod.AsyncClient = lambda *a, **kw: mock_client
    return patch("agents.discoverer._httpx", return_value=mod)


# =============================================================================
# _fetch_html
# =============================================================================


class TestFetchHtml:
    @pytest.mark.asyncio
    async def test_200_ok_returns_text(self):
        with _patched_get([_fake_resp(200, "<html>hi</html>")]):
            html = await _fetch_html("https://example.com")
        assert html == "<html>hi</html>"

    @pytest.mark.asyncio
    async def test_non_200_returns_none(self):
        with _patched_get([_fake_resp(404)]):
            html = await _fetch_html("https://example.com/nope")
        assert html is None

    @pytest.mark.asyncio
    async def test_network_error_returns_none(self):
        with _patched_get([ConnectionError("dns")]):
            html = await _fetch_html("https://broken.example.com")
        assert html is None

    @pytest.mark.asyncio
    async def test_invalid_url_short_circuits(self):
        # No httpx call should be made for garbage URLs
        with _patched_get([_fake_resp(200, "should not see this")]):
            html = await _fetch_html("not a url")
        assert html is None

    @pytest.mark.asyncio
    async def test_empty_url(self):
        assert await _fetch_html("") is None
        assert await _fetch_html(None) is None  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_non_html_content_rejected(self):
        with _patched_get([_fake_resp(200, "{}", content_type="application/json")]):
            html = await _fetch_html("https://example.com/data.json")
        assert html is None

    @pytest.mark.asyncio
    async def test_no_httpx_returns_none(self):
        with patch("agents.discoverer._httpx", return_value=None):
            html = await _fetch_html("https://example.com")
        assert html is None


# =============================================================================
# _has_complete_critical_facts
# =============================================================================


class TestHasCompleteCriticalFacts:
    def test_empty_contract_incomplete(self):
        c = empty_contract("s", "x")
        assert _has_complete_critical_facts(c) is False

    def test_high_conf_three_dims_complete(self):
        c = empty_contract("s", "x")
        for dim in (Dimension.PROTOCOL, Dimension.BASE_URL, Dimension.AUTH_TYPE):
            c.set_fact(Fact(
                dimension=dim, value="v",
                confidence=0.95, source=FactSource.VENDOR_YAML,
            ))
        assert _has_complete_critical_facts(c) is True

    def test_low_conf_one_dim_incomplete(self):
        c = empty_contract("s", "x")
        c.set_fact(Fact(
            dimension=Dimension.PROTOCOL, value="rest",
            confidence=0.5, source=FactSource.HEURISTIC,
        ))
        c.set_fact(Fact(
            dimension=Dimension.BASE_URL, value="https://x.com",
            confidence=0.95, source=FactSource.VENDOR_YAML,
        ))
        c.set_fact(Fact(
            dimension=Dimension.AUTH_TYPE, value="bearer",
            confidence=0.95, source=FactSource.VENDOR_YAML,
        ))
        # Protocol is below 0.9 → incomplete
        assert _has_complete_critical_facts(c) is False


# =============================================================================
# _probe_pipeline — direct tests
# =============================================================================


class TestProbePipeline:
    @pytest.mark.asyncio
    async def test_no_docs_url_skips_fetch(self):
        c = empty_contract("s", "acme")
        # Should not raise, should not change facts
        await _probe_pipeline(
            c,
            docs_url=None,
            protocol_hint=None,
            enable_live_introspection=False,
        )
        assert c.get(Dimension.PROTOCOL).source == FactSource.MISSING

    @pytest.mark.asyncio
    async def test_url_path_alone_detects_graphql(self):
        c = empty_contract("s", "acme")
        # No HTML returned, but URL contains /graphql → enough signal
        with _patched_get([_fake_resp(404)]):
            await _probe_pipeline(
                c,
                docs_url="https://api.x.com/graphql",
                protocol_hint=None,
                enable_live_introspection=False,
            )
        f = c.get(Dimension.PROTOCOL)
        assert f.value == "graphql"
        assert f.source == FactSource.HEURISTIC
        assert f.confidence >= 0.5

    @pytest.mark.asyncio
    async def test_shopify_docs_html_populates_operations(self):
        c = empty_contract("s", "acme")
        with _patched_get([_fake_resp(200, SHOPIFY_DOCS_PAGE)]):
            await _probe_pipeline(
                c,
                docs_url="https://shopify.dev/docs/api/admin-graphql",
                protocol_hint=None,
                enable_live_introspection=False,
            )
        assert c.get(Dimension.PROTOCOL).value == "graphql"
        ops_fact = c.get(Dimension.OPERATIONS)
        assert ops_fact.is_present
        assert ops_fact.source == FactSource.DOC_PARSE
        names = ops_fact.value
        assert "order" in names
        assert "orders" in names
        assert "orderUpdate" in names
        # Custom scalar surfaces in metadata
        summary = c.metadata.get("operations_summary") or {}
        assert "Money" in summary.get("custom_scalars", [])
        assert "OrderStatus" in summary.get("enums", [])

    @pytest.mark.asyncio
    async def test_rest_html_does_not_populate_operations(self):
        c = empty_contract("s", "acme")
        with _patched_get([_fake_resp(200, STRIPE_REST_DOCS)]):
            await _probe_pipeline(
                c,
                docs_url="https://stripe.com/docs/api",
                protocol_hint=None,
                enable_live_introspection=False,
            )
        # No GraphQL signals → protocol stays MISSING (low conf < 0.5)
        assert not c.get(Dimension.PROTOCOL).is_present
        # Operations not populated for REST in this phase
        assert not c.get(Dimension.OPERATIONS).is_present

    @pytest.mark.asyncio
    async def test_protocol_hint_used_for_op_extraction_when_no_signal(self):
        """Even when protocol detector is unsure, an explicit GraphQL hint
        should still drive doc parsing for operations."""
        c = empty_contract("s", "acme")
        # HTML has SDL but no GraphQL URL signal
        html_only = "<pre><code>type Query { foo: String! }</code></pre>"
        with _patched_get([_fake_resp(200, html_only)]):
            await _probe_pipeline(
                c,
                docs_url="https://random.example.com/api",  # no /graphql in URL
                protocol_hint="graphql",
                enable_live_introspection=False,
            )
        # Doc parser would have run because protocol_hint says graphql
        ops = c.get(Dimension.OPERATIONS)
        # The block has SDL keyword `type` but only one — heuristic threshold
        # for HTML detection is 2 SDL hits. So protocol detector won't fire,
        # but the explicit hint routes us to doc parsing.
        assert ops.is_present
        assert "foo" in ops.value

    @pytest.mark.asyncio
    async def test_evidence_chain_recorded_in_metadata(self):
        c = empty_contract("s", "acme")
        with _patched_get([_fake_resp(200, SHOPIFY_DOCS_PAGE)]):
            await _probe_pipeline(
                c,
                docs_url="https://api.x.com/graphql",
                protocol_hint=None,
                enable_live_introspection=False,
            )
        evid = c.metadata.get("protocol_evidence") or []
        assert len(evid) >= 2  # url_path + html_sdl + maybe html_query_blocks
        signals = {e["signal"] for e in evid}
        assert "url_path" in signals or "html_sdl" in signals

    @pytest.mark.asyncio
    async def test_live_introspection_disabled_by_default(self):
        c = empty_contract("s", "acme")
        # Even though URL hits /graphql and ops are missing, live probe
        # should NOT run when enable_live_introspection=False
        with _patched_get([_fake_resp(404)]):  # no HTML to parse
            await _probe_pipeline(
                c,
                docs_url="https://api.x.com/graphql",
                protocol_hint=None,
                enable_live_introspection=False,
            )
        # Protocol set from URL signal, but operations not introspected
        assert c.get(Dimension.PROTOCOL).value == "graphql"
        assert not c.get(Dimension.OPERATIONS).is_present
        # Source is HEURISTIC, not INTROSPECTION
        assert c.get(Dimension.PROTOCOL).source == FactSource.HEURISTIC

    @pytest.mark.asyncio
    async def test_live_introspection_enabled_populates_via_introspect(self):
        """When enable_live_introspection=True and the URL contains /graphql,
        the live probe runs and (on success) populates OPERATIONS at
        confidence 1.0 with source=INTROSPECTION."""
        c = empty_contract("s", "acme")

        # Mock HTML fetch returning 404 (no doc parse path)
        # Mock live probe to succeed
        mock_introspect_result = type("R", (), {})()
        mock_introspect_result.success = True
        mock_introspect_result.fallback_used = False

        # Build a lightweight fake IntrospectionResult
        from utils.graphql_introspection import GraphQLField, IntrospectionResult, TypeRef
        fake = IntrospectionResult(
            query_type_name="Query",
            queries=[
                GraphQLField(name="viewer",
                             return_type=TypeRef(name="User", display="User", kind="OBJECT")),
            ],
            mutations=[],
        )
        mock_introspect_result.result = fake

        async def fake_introspect(endpoint, headers=None, timeout_seconds=15.0):
            return mock_introspect_result

        with _patched_get([_fake_resp(404)]), \
             patch("agents.discoverer.introspect", new=fake_introspect):
            await _probe_pipeline(
                c,
                docs_url="https://api.x.com/graphql",
                protocol_hint=None,
                enable_live_introspection=True,
            )
        ops = c.get(Dimension.OPERATIONS)
        assert ops.is_present
        assert ops.source == FactSource.INTROSPECTION
        assert ops.confidence == 1.0
        assert "viewer" in ops.value


# =============================================================================
# start_discovery integration tests
# =============================================================================


@pytest.fixture
def empty_registry(tmp_path, monkeypatch):
    """Point vendor_apis.yaml at a non-existent path → no Tier-1 hits."""
    monkeypatch.setenv("VENDOR_APIS_YAML", str(tmp_path / "empty.yaml"))
    monkeypatch.setenv("LEARNED_APIS_JSONL", str(tmp_path / "data" / "learned.jsonl"))
    vendor_registry._reset_cache_for_tests()
    yield
    vendor_registry._reset_cache_for_tests()


class TestStartDiscoveryWithProbe:
    @pytest.mark.asyncio
    async def test_unknown_vendor_with_shopify_docs(self, empty_registry):
        with _patched_get([_fake_resp(200, SHOPIFY_DOCS_PAGE)]):
            c = await start_discovery(
                api_name="shopifycustom",
                docs_url="https://shopify.dev/docs/api/admin-graphql/latest/queries/order",
            )

        assert c.get(Dimension.PROTOCOL).value == "graphql"
        ops = c.get(Dimension.OPERATIONS)
        assert ops.is_present
        assert "order" in ops.value
        # Vendor registry didn't help, so no VENDOR fact
        assert not c.get(Dimension.VENDOR).is_present

    @pytest.mark.asyncio
    async def test_unknown_vendor_no_docs_full_question_set(self, empty_registry):
        c = await start_discovery(api_name="totally-unknown")
        question_dims = {q.dimension for q in c.questions}
        # All four critical questions should be present
        assert Dimension.PROTOCOL in question_dims
        assert Dimension.BASE_URL in question_dims
        assert Dimension.AUTH_TYPE in question_dims
        assert Dimension.OPERATIONS in question_dims

    @pytest.mark.asyncio
    async def test_known_vendor_runs_probe_for_operations(self, tmp_path, monkeypatch):
        """Phase 12: even when vendor lookup pre-fills protocol/base_url/auth,
        the probe pipeline should still run to discover operations from docs.
        (The previous behaviour skipped the probe entirely, which left the user
        manually typing operation names.)"""
        yaml_path = tmp_path / "vendors.yaml"
        yaml_path.write_text("""\
shopify:
  display_name: Shopify
  apis:
    - id: admin-graphql
      protocol: graphql
      endpoint_template: "https://{shop}.myshopify.com/admin/api/2024-10/graphql.json"
      auth_preset: shopify
      runtime_config_fields:
        - name: shop
          required: true
""")
        monkeypatch.setenv("VENDOR_APIS_YAML", str(yaml_path))
        monkeypatch.setenv("LEARNED_APIS_JSONL", str(tmp_path / "data" / "x.jsonl"))
        vendor_registry._reset_cache_for_tests()

        # If probe pipeline runs, get() will be called. We assert it doesn't.
        get_called = []

        def fake_httpx():
            mod = type("Mod", (), {})
            mock_client = AsyncMock()
            mock_client.__aenter__.return_value = mock_client
            mock_client.__aexit__.return_value = None
            def _track_get(*a, **kw):
                get_called.append(a)
                return _StreamOf(_fake_resp(200, ""))
            mock_client.stream = _track_get
            mod.AsyncClient = lambda *a, **kw: mock_client
            return mod

        with patch("agents.discoverer._httpx", side_effect=fake_httpx):
            contract = await start_discovery(
                api_name="shopify",
                api_variant_id="admin-graphql",
                docs_url="https://shopify.dev/docs/api",
            )

        # Probe DID run to look for operations (≥1 GET call).
        assert len(get_called) >= 1, "probe should have fetched docs URL for operation discovery"
        # Vendor still pre-filled protocol/base_url/auth from YAML
        assert contract.get(Dimension.PROTOCOL).value == "graphql"
        assert contract.get(Dimension.BASE_URL).value.startswith("https://{shop}")
        vendor_registry._reset_cache_for_tests()

    @pytest.mark.asyncio
    async def test_user_protocol_hint_overrides_probe_value(self, empty_registry):
        """If user explicitly says REST, that should win over a GraphQL
        URL signal (user knows their API)."""
        with _patched_get([_fake_resp(404)]):
            c = await start_discovery(
                api_name="acme",
                docs_url="https://api.x.com/graphql/v1",  # GraphQL URL signal
                protocol_hint="rest",                     # explicit override
            )
        f = c.get(Dimension.PROTOCOL)
        assert f.value == "rest"
        assert f.source == FactSource.USER_PROVIDED
        assert f.confidence == 1.0
