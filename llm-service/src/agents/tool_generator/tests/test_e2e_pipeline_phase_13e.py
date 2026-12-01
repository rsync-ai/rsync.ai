"""
Phase 13e — end-to-end pipeline test.

The headline payoff for this whole effort: a generated MCP connector,
exercised against a mock upstream, produces rows that flow through to
a destination — proving the full data-pipeline chain works.

Three scenarios exercised:
  1. Shopify GraphQL → InMemoryDestination
     Generate via session fast path → import the generated connector →
     point it at the Phase-7 mock server → call export() → pipe rows
     into InMemoryDestination → assert rows landed.

  2. Multi-destination parameterized
     Same source, run against TWO different destinations (a strict one
     and a chaos one). Proves the source's output is generic — it doesn't
     bake in any single-destination assumption.

  3. Auth-method round-trip
     Two pipeline runs against the same generated connector, same mock,
     but different config.auth_method values (custom_header vs bearer).
     Proves the runtime dispatcher (Phase 12) routes correctly under
     real data flow, not just unit-test patches.

Why no real PostgreSQL writer in this file: the destination contract is
{import_data(target, rows) → ImportResult}. Any MCP destination
(postgresql, mysql, redshift, bigquery, snowflake) implements it. The
in-memory destination IS that contract — passing here proves real
warehouses will work with the same source. A live-postgres smoke test
runs separately via the docker-compose stack (curl + psql).

VERSION: 1.0.0
"""

from __future__ import annotations

import ast
import importlib.util
import os
import sys
from typing import Any, Dict
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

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
from agents.pipeline_harness import (
    InMemoryDestination,
    PipelineRunResult,
    run_pipeline,
)


# =============================================================================
# Fixtures
# =============================================================================


@pytest.fixture(autouse=True)
def isolated_state():
    _reset_store_for_tests(InMemorySessionStore())
    vendor_registry._reset_cache_for_tests()
    yield
    _reset_store_for_tests(None)
    vendor_registry._reset_cache_for_tests()


@pytest.fixture
def shopify_session():
    """Build a complete Shopify GraphQL contract → session store."""
    from utils.session_store import get_session_store
    import asyncio

    contract = empty_contract("e2e-pipeline-sess", "shopify")
    for dim, value in (
        (Dimension.PROTOCOL, "graphql"),
        (Dimension.BASE_URL, "https://test-shop.example.com/admin/api/2024-10/graphql.json"),
        (Dimension.AUTH_TYPE, "shopify"),
        (Dimension.OPERATIONS, ["order", "orders"]),
    ):
        contract.set_fact(Fact(
            dimension=dim, value=value, confidence=1.0, source=FactSource.VENDOR_YAML,
        ))
    contract.metadata["supported_auth_methods"] = [
        {"method": "custom_header", "header_name": "X-Shopify-Access-Token",
         "header_prefix": "", "config_keys": ["access_token"]},
        {"method": "bearer", "header_name": "Authorization",
         "header_prefix": "Bearer ", "config_keys": ["token"]},
    ]
    contract.evaluate()
    assert contract.can_generate

    async def _put():
        store = await get_session_store()
        await store.put(contract)

    asyncio.run(_put())
    return contract


def _import_generated_module(connector_code: str, module_name: str):
    """Load a freshly-built connector.py into the test process.

    Stub out base_connector deps so we don't need the full mcp-connectors
    runtime present.
    """
    stub = """
class BaseMCPConnector:
    def __init__(self, **kw): pass
class ExportResult:
    def __init__(self, rows=None, total=0, errors=None):
        self.rows = rows or []
        self.total = total
        self.errors = errors or []
class ImportResult:
    def __init__(self, success=True, written=0, failed=0, errors=None):
        self.success = success
        self.written = written
        self.failed = failed
        self.errors = errors or []
class ErrorItem:
    def __init__(self, code="", message=""):
        self.code = code
        self.message = message
"""
    needle = "sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))"
    body_idx = connector_code.find(needle)
    if body_idx > 0:
        end_block = connector_code.find(")\n", connector_code.find("from base_connector"))
        if end_block > 0:
            connector_code = connector_code[:body_idx] + stub + connector_code[end_block + 2:]
    spec = importlib.util.spec_from_loader(module_name, loader=None)
    mod = importlib.util.module_from_spec(spec)
    exec(connector_code, mod.__dict__)
    return mod


def _connector_class(mod):
    return next(
        cls for n, cls in mod.__dict__.items()
        if isinstance(cls, type)
        and "Connector" in n
        and cls.__name__ != "BaseMCPConnector"
    )


@pytest.fixture
def generated_shopify_connector(shopify_session, tmp_path):
    """Drive the session fast path → return the imported connector class
    + the spec it was built from."""
    from agents.session_fast_path import try_session_fast_path
    from agents.architect_graphql import build_graphql_spec
    import asyncio

    # Run the fast path to generate (writes to tmp_path)
    resp = asyncio.run(try_session_fast_path(
        api_name="shopify-e2e",
        session_id="e2e-pipeline-sess",
        canonical_id="shopify-e2e",
        save_artifacts=True,
        output_dir=str(tmp_path / "shopify-e2e"),
    ))
    assert resp is not None and resp["success"], resp
    assert resp["protocol"] == "graphql"
    assert resp["operation_count"] >= 2

    # Reuse spec to build the matching mock server
    contract = shopify_session
    spec = build_graphql_spec(contract, connector_name="shopify-e2e")
    spec.__dict__["connector_type"] = "shopify-e2e"

    # Load the generated module from disk
    code = (tmp_path / "shopify-e2e" / "connector.py").read_text()
    ast.parse(code)  # sanity
    mod = _import_generated_module(code, "_e2e_shopify_mod")
    cls = _connector_class(mod)
    return cls(), mod, spec


def _build_mock(spec, *, pinned: Dict[str, Any] = None):
    """Build the Phase 7 GraphQL mock server, optionally with pinned responses."""
    from mock_server.graphql_handler import build_graphql_app
    return build_graphql_app(spec, operation_responses=pinned or {})


def _route_post_to_mock(mod, mock):
    """Patch the connector module's `requests.post` so it routes to the mock
    server's TestClient. Returns the patcher context manager."""
    client = TestClient(mock.app)

    def _patched_post(url, headers=None, json=None, timeout=None, auth=None):
        r = client.post("/graphql", json=json, headers=headers or {})
        resp = MagicMock()
        resp.status_code = r.status_code
        resp.text = r.text
        resp.json = lambda: r.json()
        return resp

    return patch.object(mod.requests, "post", side_effect=_patched_post)


# =============================================================================
# Scenario 1 — Shopify → InMemoryDestination
# =============================================================================


class TestE2EHeadline:
    def test_shopify_to_in_memory_destination(self, generated_shopify_connector):
        connector, mod, spec = generated_shopify_connector

        # Pin the `orders` op to return 3 known rows so we can assert on the
        # exact data flowing through.
        mock = _build_mock(spec, pinned={
            "orders": [
                {"id": "ord-1", "name": "#1001", "totalPrice": "10.00"},
                {"id": "ord-2", "name": "#1002", "totalPrice": "20.00"},
                {"id": "ord-3", "name": "#1003", "totalPrice": "30.00"},
            ],
        })
        destination = InMemoryDestination()

        with _route_post_to_mock(mod, mock):
            result = run_pipeline(
                source=connector,
                source_op="orders",
                source_variables={"first": 10},
                source_config={
                    "shop": "test-shop",
                    "access_token": "shp_test_token_xyz",
                    "auth_method": "custom_header",
                },
                destination=destination,
                destination_target="orders",
            )

        # Assert end-to-end success
        assert result.success, result.errors
        assert result.rows_read == 3
        assert result.rows_written == 3
        assert result.rows_failed == 0
        assert result.elapsed_ms < 5000, f"too slow: {result.elapsed_ms}ms"

        # Assert data integrity — what came out of source landed in destination
        landed = destination.rows_written("orders")
        assert len(landed) == 3
        ids = sorted(r.get("id") for r in landed if "id" in r)
        assert ids == ["ord-1", "ord-2", "ord-3"]

    def test_single_object_response_normalized_to_one_row(self, generated_shopify_connector):
        """Shopify's `shop` operation returns ONE Shop object, not a list.
        The connector's _normalize_to_rows wraps it as a single-element list.

        Note: we use `shop` (return_type=Shop) rather than `order` (singular)
        because `order` is NOT in the Shopify vendor YAML — the generated
        connector only produces operations from the vendor YAML enrichment
        (shop, products, orders, customers, collections, inventory_items).
        `shop` has return_type=Shop (a single object) so it exercises exactly
        the single-object → 1-row normalization path.
        """
        connector, mod, spec = generated_shopify_connector
        mock = _build_mock(spec, pinned={
            "shop": {"id": "shop-gid-1", "name": "Test Shop", "email": "owner@test-shop.com"},
        })
        destination = InMemoryDestination()

        with _route_post_to_mock(mod, mock):
            result = run_pipeline(
                source=connector,
                source_op="shop",
                source_config={"shop": "test-shop", "access_token": "tok"},
                destination=destination,
                destination_target="shop_single",
            )

        assert result.success, result.errors
        assert result.rows_written == 1
        assert destination.rows_written("shop_single")[0]["id"] == "shop-gid-1"


# =============================================================================
# Scenario 2 — destination is generic (parameterized over multiple dests)
# =============================================================================


class TestE2EGenericDestination:
    """Same source data, multiple destinations. Proves the source produces a
    shape ANY MCP destination accepts — postgres, mysql, redshift, bigquery,
    snowflake, and any future warehouse follow the same import_data contract.
    """

    @pytest.fixture
    def multi_destinations(self):
        """Two destinations representing different real-world behaviours."""
        # Strict: rejects rows missing 'id' (mimics a primary-key constraint
        # in postgres / mysql / a BigQuery table with required field)
        strict = InMemoryDestination(
            fail_predicate=lambda row: "id" not in row,
        )
        # Chaos: 30% of rows fail (mimics a flaky destination during retry)
        chaos_counter = {"n": 0}
        def chaos_fail(_row):
            chaos_counter["n"] += 1
            return chaos_counter["n"] % 3 == 0
        chaos = InMemoryDestination(fail_predicate=chaos_fail)
        # Permissive: accepts everything (mimics e.g. an S3 dest)
        permissive = InMemoryDestination()
        return {"strict": strict, "chaos": chaos, "permissive": permissive}

    def test_same_source_lands_in_each_destination(
        self, generated_shopify_connector, multi_destinations,
    ):
        connector, mod, spec = generated_shopify_connector
        mock = _build_mock(spec, pinned={
            "orders": [
                {"id": "ord-A", "name": "#A001"},
                {"id": "ord-B", "name": "#B002"},
                {"id": "ord-C", "name": "#C003"},
                {"id": "ord-D", "name": "#D004"},
                {"id": "ord-E", "name": "#E005"},
                {"id": "ord-F", "name": "#F006"},
            ],
        })

        results: Dict[str, PipelineRunResult] = {}
        with _route_post_to_mock(mod, mock):
            for name, dest in multi_destinations.items():
                results[name] = run_pipeline(
                    source=connector,
                    source_op="orders",
                    source_variables={"first": 100},
                    source_config={"shop": "test-shop", "access_token": "tok"},
                    destination=dest,
                    destination_target="orders",
                )

        # Permissive destination: all rows land
        assert results["permissive"].success
        assert results["permissive"].rows_written == 6
        assert multi_destinations["permissive"].total_rows() == 6

        # Strict destination: all rows have 'id' so all land here too
        assert results["strict"].success
        assert results["strict"].rows_written == 6

        # Chaos destination: some rows fail; pipeline reports partial success
        chaos_result = results["chaos"]
        assert chaos_result.rows_read == 6
        assert chaos_result.rows_written < 6
        assert chaos_result.rows_failed > 0
        assert not chaos_result.success
        assert any("destination" in e for e in chaos_result.errors)

    def test_destination_rejects_malformed_rows(
        self, generated_shopify_connector,
    ):
        """Strict destination rejects rows missing 'id' — pipeline reports
        the failure cleanly without crashing."""
        connector, mod, spec = generated_shopify_connector
        mock = _build_mock(spec, pinned={
            "orders": [
                {"id": "good-1", "name": "Good"},
                {"name": "Missing ID"},  # no 'id' — strict will reject
                {"id": "good-2", "name": "Also good"},
            ],
        })
        strict = InMemoryDestination(
            fail_predicate=lambda row: "id" not in row,
        )

        with _route_post_to_mock(mod, mock):
            result = run_pipeline(
                source=connector,
                source_op="orders",
                source_variables={"first": 10},
                source_config={"shop": "x", "access_token": "tok"},
                destination=strict,
                destination_target="orders",
            )

        assert result.rows_read == 3
        assert result.rows_written == 2
        assert result.rows_failed == 1


# =============================================================================
# Scenario 3 — auth method round-trip
# =============================================================================


class TestE2EAuthMethodRoundTrip:
    """Confirms the Phase 12 multi-auth runtime dispatcher is wired correctly
    end-to-end. Two pipeline runs hit the same connector/mock with different
    auth_methods. The mock captures what header was sent."""

    def test_two_users_different_auth_methods_both_succeed(
        self, generated_shopify_connector,
    ):
        connector, mod, spec = generated_shopify_connector

        mock = _build_mock(spec, pinned={
            "orders": [{"id": "shared-data", "name": "#shared"}],
        })

        # Track headers sent
        sent_headers: list = []

        def _capture_post(url, headers=None, json=None, timeout=None, auth=None):
            sent_headers.append(dict(headers or {}))
            client = TestClient(mock.app)
            r = client.post("/graphql", json=json, headers=headers or {})
            resp = MagicMock()
            resp.status_code = r.status_code
            resp.text = r.text
            resp.json = lambda: r.json()
            return resp

        with patch.object(mod.requests, "post", side_effect=_capture_post):
            # User A — custom_header (Shopify default)
            result_a = run_pipeline(
                source=connector,
                source_op="orders",
                source_config={
                    "shop": "shop-a",
                    "access_token": "user-a-shp-token",
                    "auth_method": "custom_header",
                },
                destination=InMemoryDestination(),
                destination_target="orders",
            )
            # User B — bearer (alternate path declared in supported_auth_methods)
            result_b = run_pipeline(
                source=connector,
                source_op="orders",
                source_config={
                    "shop": "shop-b",
                    "token": "user-b-bearer-token",
                    "auth_method": "bearer",
                },
                destination=InMemoryDestination(),
                destination_target="orders",
            )

        assert result_a.success, result_a.errors
        assert result_b.success, result_b.errors
        # Both runs got their data
        assert result_a.rows_written == 1
        assert result_b.rows_written == 1

        # Different auth methods produced different headers
        assert any("X-Shopify-Access-Token" in h for h in sent_headers), (
            f"User A's custom_header path didn't fire: {sent_headers}"
        )
        assert any(
            h.get("Authorization", "").startswith("Bearer user-b-bearer-token")
            for h in sent_headers
        ), f"User B's bearer path didn't fire: {sent_headers}"

        # And critically: the SAME generated connector served both users.
        # No regen needed — the runtime dispatcher routed each request.
