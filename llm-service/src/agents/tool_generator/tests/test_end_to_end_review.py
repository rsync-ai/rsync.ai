"""
End-to-end review tests — exercise the full pipeline against the same data
to catch any integration gaps between phases.

Two scenarios:
  A. **Curated vendor path (Shopify Admin GraphQL)**:
     vendor_apis.yaml → start_discovery → confirm operations → build_graphql_spec
     → render template → import generated module → mock HTTP → call test_connection
     and a real query operation. End-to-end success.

  B. **Unknown vendor with docs_url path**:
     start_discovery(docs_url=...) → probe pipeline parses HTML → contract
     populated → build_graphql_spec → render → exec.

  C. **Lazy mode runtime**:
     Synthesise a 60-op schema → build → render → import → confirm dispatcher
     works even though no per-op methods exist.

  D. **Spec round-trip preserves metadata**:
     build → model_dump → model_validate → metadata['lazy_ops'] survives.

VERSION: 1.0.0
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import sys
from typing import Any, Dict
from unittest.mock import MagicMock, patch

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from schemas.contract import Dimension, Fact, FactSource, empty_contract
from schemas.spec import ConnectorSpec, Protocol
from utils import vendor_registry
from utils.graphql_introspection import (
    GraphQLField,
    GraphQLTypeDef,
    IntrospectionResult,
    TypeRef,
    parse_introspection,
)
from utils.session_store import _reset_store_for_tests, InMemorySessionStore
from agents.architect_graphql import LAZY_OPS_THRESHOLD, build_graphql_spec


_FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures")


# =============================================================================
# Helpers
# =============================================================================


def _render(spec) -> str:
    from generator.builder import ConnectorBuilder
    builder = ConnectorBuilder()
    template = builder.env.get_template("connector_graphql.py.j2")
    return template.render(
        spec=spec,
        generation_timestamp="2024-01-01T00:00:00Z",
    )


def _import_module_from_source(source: str, module_name: str = "_e2e_test"):
    """Compile generated source into a real importable module."""
    stub = """
class BaseMCPConnector:
    def __init__(self, **kw): pass
class ExportResult:
    def __init__(self, rows=None, total=0, errors=None): self.rows=rows or []; self.total=total; self.errors=errors or []
class ImportResult:
    def __init__(self, success=True, written=0, failed=0, errors=None): self.success=success; self.written=written; self.failed=failed; self.errors=errors or []
class ErrorItem:
    def __init__(self, code="", message=""): self.code=code; self.message=message
"""
    needle = "sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))"
    body_idx = source.find(needle)
    if body_idx > 0:
        end_block = source.find(")\n", source.find("from base_connector"))
        if end_block > 0:
            source = source[:body_idx] + stub + source[end_block + 2:]

    spec_obj = importlib.util.spec_from_loader(module_name, loader=None)
    mod = importlib.util.module_from_spec(spec_obj)
    exec(source, mod.__dict__)
    return mod


def _connector_class(mod):
    return next(
        cls for name, cls in mod.__dict__.items()
        if isinstance(cls, type)
        and "Connector" in name
        and cls.__name__ != "BaseMCPConnector"
    )


def _mock_post_response(status_code: int, json_payload):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = json.dumps(json_payload) if isinstance(json_payload, dict) else str(json_payload)
    resp.json = lambda: json_payload
    return resp


# =============================================================================
# Scenario A — curated vendor (Shopify Admin GraphQL)
# =============================================================================


class TestE2E_ShopifyCuratedVendor:
    @pytest.fixture(autouse=True)
    def setup_registry(self, tmp_path, monkeypatch):
        yaml_path = tmp_path / "vendors.yaml"
        yaml_path.write_text("""\
shopify:
  display_name: Shopify
  category: ecommerce
  apis:
    - id: admin-graphql
      name: "Admin GraphQL"
      protocol: graphql
      endpoint_template: "https://{shop}.myshopify.com/admin/api/2024-10/graphql.json"
      docs_url: "https://shopify.dev/docs/api/admin-graphql"
      auth_preset: shopify
      recommended: true
      runtime_config_fields:
        - name: shop
          required: true
          description: "Shop subdomain"
          validation_regex: "^[a-z0-9][a-z0-9-]*[a-z0-9]$"
        - name: access_token
          required: true
          secret: true
""")
        monkeypatch.setenv("VENDOR_APIS_YAML", str(yaml_path))
        monkeypatch.setenv("LEARNED_APIS_JSONL", str(tmp_path / "data" / "x.jsonl"))
        vendor_registry._reset_cache_for_tests()
        _reset_store_for_tests(InMemorySessionStore())
        yield
        vendor_registry._reset_cache_for_tests()
        _reset_store_for_tests(None)

    @pytest.fixture
    def shopify_intro(self):
        with open(os.path.join(_FIXTURE_DIR, "shopify_introspection_minimal.json")) as f:
            return parse_introspection(json.load(f))

    @pytest.mark.asyncio
    async def test_full_chain_to_executable_connector(self, shopify_intro):
        from agents.discoverer import start_discovery, confirm_answers

        # Step 1: Discovery — vendor registry fills protocol/base_url/auth/runtime_fields
        contract = await start_discovery(
            api_name="shopify",
            api_variant_id="admin-graphql",
        )

        # Critical facts pre-filled by vendor registry
        assert contract.get(Dimension.PROTOCOL).value == "graphql"
        assert contract.get(Dimension.BASE_URL).value.startswith("https://{shop}")
        assert contract.get(Dimension.AUTH_TYPE).value == "shopify"
        assert contract.get(Dimension.RUNTIME_FIELDS).is_present
        # Phase 12: this fixture vendor entry has supported_auth_methods declared,
        # so the auth dimension is satisfied via metadata (multi-auth path).
        # Operations may or may not be auto-populated depending on whether the
        # docs URL was fetchable — in this offline test it stays missing.
        # Either way, we then confirm operations explicitly:
        if not contract.get(Dimension.OPERATIONS).is_present:
            contract = await confirm_answers(contract, {
                "operations": ["order", "orders", "orderUpdate"],
            })
        assert contract.can_generate is True

        # Step 3: Architect — build the spec from contract + introspection
        spec = build_graphql_spec(
            contract,
            introspection=shopify_intro,
            connector_name="shopify_admin_gql",
            display_name="Shopify Admin",
        )
        assert spec.protocol == Protocol.GRAPHQL
        assert spec.metadata.get("lazy_ops") is False
        assert "Money" in (spec.metadata.get("custom_scalars") or [])
        # Architect generated graphql operations from introspection
        graphql_ops = [o for o in spec.operations if o.graphql is not None]
        names = {o.name for o in graphql_ops}
        assert "order" in names
        assert "orders" in names
        assert "order_update" in names

        # Step 4: Build / render template
        spec.__dict__["connector_type"] = spec.name
        source = _render(spec)
        ast.parse(source)  # Valid Python

        # Step 5: Import generated code as a module
        mod = _import_module_from_source(source, module_name="_shopify_e2e")
        ConnectorCls = _connector_class(mod)
        connector = ConnectorCls()

        # Step 6: Exercise test_connection with mocked HTTP
        captured: Dict[str, Any] = {}

        def _fake_post(url, headers=None, json=None, timeout=None, auth=None):
            captured["url"] = url
            captured["headers"] = dict(headers)
            captured["json"] = json
            return _mock_post_response(200, {"data": {"__typename": "QueryRoot"}})

        with patch.object(mod.requests, "post", side_effect=_fake_post):
            res = connector.test_connection({"shop": "acme", "access_token": "shptoken"})

        # Endpoint placeholder substituted
        assert "acme.myshopify.com" in captured["url"]
        # Auth header set with shopify preset → X-Shopify-Access-Token
        assert "X-Shopify-Access-Token" in captured["headers"]
        assert captured["headers"]["X-Shopify-Access-Token"].endswith("shptoken")
        # Body sent as proper JSON envelope
        assert captured["json"]["query"] == "{ __typename }"
        assert res["success"] is True

        # Step 7: Exercise a real query operation (`order(id: ID!) → Order`)
        def _fake_post_order(url, headers=None, json=None, timeout=None, auth=None):
            captured["query"] = json["query"]
            captured["variables"] = json["variables"]
            return _mock_post_response(200, {"data": {"order": {
                "id": "gid://shopify/Order/123",
                "name": "#1001",
            }}})

        with patch.object(mod.requests, "post", side_effect=_fake_post_order):
            data = connector.execute_operation(
                "order",
                variables={"id": "gid://shopify/Order/123"},
                config={"shop": "acme", "access_token": "shptoken"},
            )

        # Real GraphQL query was sent (auto-generated from introspection)
        assert "$id: ID!" in captured["query"]
        assert "order(id: $id)" in captured["query"]
        assert captured["variables"] == {"id": "gid://shopify/Order/123"}
        # Data returned
        assert data["order"]["name"] == "#1001"


# =============================================================================
# Scenario B — unknown vendor + docs_url
# =============================================================================


class TestE2E_DocsBased:
    """Path for vendors NOT in vendor_apis.yaml. Probe pipeline does the work."""

    @pytest.fixture(autouse=True)
    def setup_empty_registry(self, tmp_path, monkeypatch):
        # Empty YAML so no Tier-1 hits
        monkeypatch.setenv("VENDOR_APIS_YAML", str(tmp_path / "empty.yaml"))
        monkeypatch.setenv("LEARNED_APIS_JSONL", str(tmp_path / "data" / "x.jsonl"))
        vendor_registry._reset_cache_for_tests()
        _reset_store_for_tests(InMemorySessionStore())
        yield
        vendor_registry._reset_cache_for_tests()
        _reset_store_for_tests(None)

    SHOPIFY_HTML_FRAGMENT = """
<html><body>
<pre><code class="language-graphql">type Query {
  order(id: ID!): Order
  orders(first: Int): [Order!]!
}
type Mutation {
  orderUpdate(input: OrderInput!): OrderUpdatePayload
}
type Order { id: ID! name: String! }
scalar Money
enum OrderStatus { OPEN CLOSED }
</code></pre>
</body></html>
"""

    @pytest.mark.asyncio
    async def test_unknown_vendor_with_docs_url_full_chain(self, monkeypatch):
        from agents.discoverer import start_discovery, confirm_answers

        # Mock _fetch_html so the probe pipeline gets our HTML
        async def fake_fetch(url, timeout=10.0):
            return self.SHOPIFY_HTML_FRAGMENT

        monkeypatch.setattr("agents.discoverer._fetch_html", fake_fetch)

        contract = await start_discovery(
            api_name="anonymous-shopify",
            docs_url="https://anon.example.com/docs/api/admin-graphql/",
        )

        # Probe pipeline detected GraphQL + extracted operations from HTML
        assert contract.get(Dimension.PROTOCOL).value == "graphql"
        ops = contract.get(Dimension.OPERATIONS)
        assert ops.is_present
        assert "order" in ops.value
        assert "orderUpdate" in ops.value

        # User must still confirm base_url + auth (probe doesn't deduce these)
        assert not contract.get(Dimension.BASE_URL).is_present
        contract = await confirm_answers(contract, {
            "base_url": "https://api.anonexample.com/graphql",
            "auth_type": "bearer",
        })
        assert contract.can_generate is True

        # Build spec without introspection — fallback path
        spec = build_graphql_spec(contract, introspection=None,
                                  connector_name="anon_shopify")
        assert spec.protocol == Protocol.GRAPHQL
        assert any(o.name == "order_update" for o in spec.operations if o.graphql is not None)

        # Render to valid Python
        spec.__dict__["connector_type"] = spec.name
        source = _render(spec)
        ast.parse(source)


# =============================================================================
# Scenario C — lazy mode runtime
# =============================================================================


class TestE2E_LazyMode:
    def test_lazy_mode_dispatcher_runs(self):
        """Build a 55-op spec, render, import, confirm execute_operation works
        even though there are no per-op methods."""
        many = [
            GraphQLField(
                name=f"op{i}",
                return_type=TypeRef(name="String", display="String", kind="SCALAR"),
            )
            for i in range(LAZY_OPS_THRESHOLD + 5)
        ]
        intro = IntrospectionResult(
            query_type_name="Query",
            queries=many,
            types={"Query": GraphQLTypeDef(name="Query", kind="OBJECT", fields=many)},
        )
        contract = empty_contract("s", "biggie")
        contract.set_fact(Fact(dimension=Dimension.PROTOCOL, value="graphql",
                              confidence=1.0, source=FactSource.USER_PROVIDED))
        contract.set_fact(Fact(dimension=Dimension.BASE_URL,
                              value="https://api.example.com/graphql",
                              confidence=1.0, source=FactSource.USER_PROVIDED))
        contract.set_fact(Fact(dimension=Dimension.AUTH_TYPE, value="bearer",
                              confidence=1.0, source=FactSource.USER_PROVIDED))

        spec = build_graphql_spec(contract, intro)
        assert spec.metadata["lazy_ops"] is True

        spec.__dict__["connector_type"] = spec.name
        source = _render(spec)
        ast.parse(source)

        # No per-op methods rendered — only the dispatcher
        assert "def op0(" not in source
        assert "def op42(" not in source
        assert "def execute_operation(" in source

        # Import + run dispatch
        mod = _import_module_from_source(source, module_name="_lazy_e2e")
        connector = _connector_class(mod)()

        captured: Dict[str, Any] = {}

        def _fake_post(url, headers=None, json=None, timeout=None, auth=None):
            captured["query"] = json["query"]
            return _mock_post_response(200, {"data": {"op42": "hello"}})

        with patch.object(mod.requests, "post", side_effect=_fake_post):
            data = connector.execute_operation("op42", {}, {"access_token": "t"})
        assert data == {"op42": "hello"}
        # Confirm the registered query template was used
        assert "op42" in captured["query"]


# =============================================================================
# Scenario D — spec round-trips preserve metadata
# =============================================================================


class TestE2E_SpecRoundTrip:
    def test_metadata_survives_json_round_trip(self):
        """Critical for any system that persists specs to disk and reloads —
        e.g., the connector registry. Without this, lazy-mode rendering
        breaks for connectors loaded from JSON."""
        contract = empty_contract("s", "biggie")
        contract.set_fact(Fact(dimension=Dimension.PROTOCOL, value="graphql",
                              confidence=1.0, source=FactSource.USER_PROVIDED))
        contract.set_fact(Fact(dimension=Dimension.BASE_URL,
                              value="https://api.x.com/graphql",
                              confidence=1.0, source=FactSource.USER_PROVIDED))
        contract.set_fact(Fact(dimension=Dimension.AUTH_TYPE, value="bearer",
                              confidence=1.0, source=FactSource.USER_PROVIDED))

        many = [GraphQLField(
            name=f"op{i}",
            return_type=TypeRef(name="String", display="String", kind="SCALAR"),
        ) for i in range(LAZY_OPS_THRESHOLD + 5)]
        intro = IntrospectionResult(
            query_type_name="Query",
            queries=many,
            types={"Query": GraphQLTypeDef(name="Query", kind="OBJECT", fields=many)},
        )

        spec = build_graphql_spec(contract, intro)
        assert spec.metadata["lazy_ops"] is True

        # Round-trip
        as_json = spec.model_dump(mode="json")
        restored = ConnectorSpec.model_validate(as_json)

        assert restored.metadata["lazy_ops"] is True
        assert restored.metadata["graphql_operation_count"] == LAZY_OPS_THRESHOLD + 5
        assert "custom_scalars" in restored.metadata or restored.metadata.get("custom_scalars") == []


def _empty_intro() -> IntrospectionResult:
    return IntrospectionResult(query_type_name="Query", types={})
