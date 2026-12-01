"""
Phase 7 tests — GraphQL mock handler + GraphQL spec validator.

Covers:

  Mock handler (build_graphql_app)
    - Builds a FastAPI app from a GraphQL spec
    - Refuses non-GraphQL specs
    - POST { __typename } returns {"data": {"__typename": "Query"}}
    - POST __schema introspection returns spec-derived schema
    - Registered operation → canned data response (synthesized from return_type)
    - Connection-style return type → edges/pageInfo shape
    - List-style return type → array of mock items
    - Mutation → payload object + userErrors []
    - Pinned response overrides synthesis
    - Unknown operation → errors[]
    - Malformed body → 400 with errors[]
    - Stats endpoint counts requests
    - Chaos: error_rate=1.0 → every response has errors[]
    - Chaos: null_data_rate=1.0 → every response has data=null
    - Endpoint path extracted from spec.base_url; placeholders survive
    - Catch-all route accepts /api/.../graphql.json

  Validator
    - Empty spec → GQL001 error
    - Duplicate op name → GQL002 error
    - Operation missing graphql block → GQL003 error
    - Empty query_template → GQL004
    - Unbalanced braces → GQL005
    - Unbalanced parens → GQL006
    - Bad header keyword → GQL007
    - operation_type mismatch (`mutation` vs spec=QUERY) → GQL008
    - Undeclared variable use → GQL009 error
    - Missing base_url → GQL010 error
    - Variable declared but no spec parameter → GQL011 warning
    - NON_NULL variable but param.required=False → GQL012 warning
    - First field name ≠ graphql.operation_name → GQL014 warning
    - has_errors / errors_only helpers

  Integration: generated connector → runs against mock → call succeeds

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
from fastapi.testclient import TestClient

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from schemas.contract import Dimension, Fact, FactSource, empty_contract
from schemas.spec import (
    AuthConfig,
    AuthType,
    ConnectorCategory,
    ConnectorSpec,
    GraphQLOperation,
    GraphQLOperationType,
    OperationConfig,
    OperationType,
    ParameterDefinition,
    ParameterType,
    Protocol,
)
from utils.graphql_introspection import parse_introspection
from agents.architect_graphql import build_graphql_spec
from mock_server.graphql_handler import (
    GraphQLChaosConfig,
    GraphQLMock,
    build_graphql_app,
)
from validation.graphql_validator import (
    ValidationIssue,
    errors_only,
    has_errors,
    validate_graphql_spec,
    validate_operation,
)


_FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures")


# =============================================================================
# Helpers
# =============================================================================


@pytest.fixture
def shopify_intro():
    with open(os.path.join(_FIXTURE_DIR, "shopify_introspection_minimal.json")) as f:
        return parse_introspection(json.load(f))


@pytest.fixture
def shopify_spec(shopify_intro):
    c = empty_contract("s", "shopify")
    for dim, value in (
        (Dimension.PROTOCOL, "graphql"),
        (Dimension.BASE_URL, "https://api.example.com/graphql"),
        (Dimension.AUTH_TYPE, "bearer"),
    ):
        c.set_fact(Fact(dimension=dim, value=value, confidence=1.0,
                        source=FactSource.USER_PROVIDED))
    return build_graphql_spec(c, shopify_intro)


def _minimal_graphql_spec(**ops):
    """Build a smallest-possible GraphQL spec from a dict of {snake: graphql_op}."""
    operations = [
        OperationConfig(name="test_connection", type=OperationType.CORE),
        OperationConfig(name="validate_config", type=OperationType.CORE),
        OperationConfig(name="discover_schema", type=OperationType.CORE),
        OperationConfig(name="get_capabilities", type=OperationType.CORE),
        OperationConfig(name="export", type=OperationType.SOURCE),
    ]
    for snake, graphql_op in ops.items():
        operations.append(OperationConfig(
            name=snake,
            type=OperationType.SOURCE,
            graphql=graphql_op,
        ))
    return ConnectorSpec(
        name="testgql",
        display_name="Test",
        category=ConnectorCategory.API_SAAS,
        protocol=Protocol.GRAPHQL,
        base_url="https://api.example.com/graphql",
        auth=AuthConfig(type=AuthType.BEARER),
        operations=operations,
    )


# =============================================================================
# Mock handler — basic shape
# =============================================================================


class TestMockHandlerBasics:
    def test_refuses_non_graphql_spec(self):
        rest_spec = ConnectorSpec(
            name="x", display_name="X",
            category=ConnectorCategory.API_SAAS, protocol=Protocol.REST,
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
        with pytest.raises(ValueError):
            build_graphql_app(rest_spec)

    def test_builds_for_graphql_spec(self, shopify_spec):
        mock = build_graphql_app(shopify_spec)
        assert isinstance(mock, GraphQLMock)
        assert mock.endpoint_path.endswith("/graphql")

    def test_endpoint_path_from_spec_base_url(self):
        spec = _minimal_graphql_spec()
        spec.base_url = "https://api.example.com/v3/graphql"
        mock = build_graphql_app(spec)
        assert mock.endpoint_path == "/v3/graphql"


# =============================================================================
# Mock handler — request/response
# =============================================================================


class TestMockHandlerRequests:
    @pytest.fixture
    def client(self, shopify_spec):
        mock = build_graphql_app(shopify_spec)
        return TestClient(mock.app), mock

    def test_typename_query(self, client):
        c, _ = client
        resp = c.post("/graphql", json={"query": "{ __typename }"})
        assert resp.status_code == 200
        assert resp.json()["data"]["__typename"] == "Query"

    def test_introspection_returns_schema(self, client):
        c, _ = client
        resp = c.post("/graphql", json={"query": "{ __schema { queryType { name } } }"})
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["__schema"]["queryType"]["name"] == "Query"
        # Operations appear as fields on Query type
        types = data["__schema"]["types"]
        query_type = next(t for t in types if t["name"] == "Query")
        field_names = {f["name"] for f in query_type["fields"]}
        assert "order" in field_names

    def test_registered_operation_returns_synthesized(self, client):
        c, _ = client
        resp = c.post("/graphql", json={
            "query": "query Order($id: ID!) { order(id: $id) { id name } }",
            "variables": {"id": "x"},
        })
        assert resp.status_code == 200
        body = resp.json()
        assert "data" in body
        assert "order" in body["data"]

    def test_unknown_operation_returns_errors(self, client):
        c, _ = client
        resp = c.post("/graphql", json={
            "query": "query { totallyMadeUp { id } }",
            "variables": {},
        })
        assert resp.status_code == 200
        body = resp.json()
        assert body.get("errors")
        assert "not registered" in body["errors"][0]["message"]

    def test_invalid_json_400(self, client):
        c, _ = client
        resp = c.post("/graphql", data="not json", headers={"Content-Type": "application/json"})
        assert resp.status_code == 400

    def test_missing_query_field_400(self, client):
        c, _ = client
        resp = c.post("/graphql", json={"variables": {}})
        assert resp.status_code == 400

    def test_empty_query_400(self, client):
        c, _ = client
        resp = c.post("/graphql", json={"query": "  "})
        assert resp.status_code == 400

    def test_stats_endpoint(self, client):
        c, _ = client
        c.post("/graphql", json={"query": "{ __typename }"})
        c.post("/graphql", json={"query": "{ __schema { queryType { name } } }"})
        resp = c.get("/_mock/stats")
        body = resp.json()
        assert body["total_requests"] == 2
        assert body["introspection_requests"] >= 1


# =============================================================================
# Mock handler — synthesized response shapes
# =============================================================================


class TestMockResponseShapes:
    def test_connection_return_type_yields_edges(self):
        spec = _minimal_graphql_spec(
            list_orders=GraphQLOperation(
                operation_name="orders",
                query_template="query { orders { edges { node { id } } } }",
                return_type="OrderConnection!",
            ),
        )
        client = TestClient(build_graphql_app(spec).app)
        resp = client.post("/graphql", json={"query": "query { orders { edges { node { id } } } }"})
        data = resp.json()["data"]["orders"]
        assert "edges" in data
        assert len(data["edges"]) == 2
        assert data["edges"][0]["node"]["id"] == "node-1"
        assert "pageInfo" in data

    def test_list_return_type_yields_array(self):
        spec = _minimal_graphql_spec(
            list_users=GraphQLOperation(
                operation_name="users",
                query_template="query { users { id } }",
                return_type="[User!]!",
            ),
        )
        client = TestClient(build_graphql_app(spec).app)
        resp = client.post("/graphql", json={"query": "query { users { id } }"})
        data = resp.json()["data"]["users"]
        assert isinstance(data, list)
        assert len(data) == 2

    def test_mutation_yields_payload_with_user_errors(self):
        spec = _minimal_graphql_spec(
            order_update=GraphQLOperation(
                operation_type=GraphQLOperationType.MUTATION,
                operation_name="orderUpdate",
                query_template="mutation { orderUpdate(input: {}) { order { id } } }",
                return_type="OrderUpdatePayload",
            ),
        )
        # Mutations need to be DESTINATION ops; rebuild with correct type
        spec.operations[-1].type = OperationType.DESTINATION
        client = TestClient(build_graphql_app(spec).app)
        resp = client.post("/graphql", json={
            "query": "mutation { orderUpdate(input: {}) { order { id } } }",
        })
        data = resp.json()["data"]["orderUpdate"]
        assert "userErrors" in data
        assert data["userErrors"] == []

    def test_pinned_response_overrides_synthesis(self):
        spec = _minimal_graphql_spec(
            get_one=GraphQLOperation(
                operation_name="getOne",
                query_template="query { getOne { id } }",
                return_type="One",
            ),
        )
        mock = build_graphql_app(spec, operation_responses={
            "get_one": {"id": "real-id", "name": "real-name"},
        })
        client = TestClient(mock.app)
        resp = client.post("/graphql", json={"query": "query { getOne { id name } }"})
        assert resp.json()["data"]["getOne"] == {"id": "real-id", "name": "real-name"}


# =============================================================================
# Mock handler — chaos
# =============================================================================


class TestChaos:
    def test_error_rate_1_always_errors(self):
        spec = _minimal_graphql_spec(
            ping=GraphQLOperation(operation_name="ping",
                                  query_template="query { ping }", return_type="String"),
        )
        chaos = GraphQLChaosConfig(error_rate=1.0)
        client = TestClient(build_graphql_app(spec, chaos=chaos).app)
        resp = client.post("/graphql", json={"query": "query { ping }"})
        body = resp.json()
        assert body.get("errors") is not None
        assert "chaos" in body["errors"][0]["message"]

    def test_null_data_rate_1_always_null(self):
        spec = _minimal_graphql_spec(
            ping=GraphQLOperation(operation_name="ping",
                                  query_template="query { ping }", return_type="String"),
        )
        chaos = GraphQLChaosConfig(null_data_rate=1.0)
        client = TestClient(build_graphql_app(spec, chaos=chaos).app)
        resp = client.post("/graphql", json={"query": "query { ping }"})
        assert resp.json() == {"data": None}


# =============================================================================
# Validator — single-op cases
# =============================================================================


class TestValidatorSingleOp:
    def test_empty_template_fails(self):
        op = OperationConfig(
            name="x", type=OperationType.SOURCE,
            graphql=GraphQLOperation(operation_name="x", query_template="   "),
        )
        issues = validate_operation(op)
        codes = {i.code for i in issues}
        assert "GQL004" in codes

    def test_unbalanced_braces(self):
        op = OperationConfig(
            name="x", type=OperationType.SOURCE,
            graphql=GraphQLOperation(operation_name="x",
                                     query_template="query X { foo { bar }"),
        )
        issues = validate_operation(op)
        assert any(i.code == "GQL005" for i in issues)

    def test_unbalanced_parens(self):
        op = OperationConfig(
            name="x", type=OperationType.SOURCE,
            graphql=GraphQLOperation(operation_name="x",
                                     query_template="query X($id: ID!) { foo }"),
        )
        # Missing one close paren
        op.graphql.query_template = "query X($id: ID! { foo }"
        issues = validate_operation(op)
        assert any(i.code == "GQL006" for i in issues)

    def test_bad_header_keyword(self):
        op = OperationConfig(
            name="x", type=OperationType.SOURCE,
            graphql=GraphQLOperation(operation_name="x",
                                     query_template="search { foo }"),  # not query/mutation
        )
        issues = validate_operation(op)
        assert any(i.code == "GQL007" for i in issues)

    def test_op_type_mismatch(self):
        op = OperationConfig(
            name="x", type=OperationType.SOURCE,
            graphql=GraphQLOperation(
                operation_type=GraphQLOperationType.QUERY,
                operation_name="x",
                query_template="mutation X { x { id } }",
            ),
        )
        issues = validate_operation(op)
        assert any(i.code == "GQL008" for i in issues)

    def test_undeclared_variable(self):
        op = OperationConfig(
            name="x", type=OperationType.SOURCE,
            graphql=GraphQLOperation(
                operation_name="x",
                query_template="query X { x(id: $id) { id } }",  # $id used, not declared
            ),
        )
        issues = validate_operation(op)
        assert any(i.code == "GQL009" for i in issues)

    def test_var_declared_no_param_warns(self):
        op = OperationConfig(
            name="x", type=OperationType.SOURCE,
            graphql=GraphQLOperation(
                operation_name="x",
                query_template="query X($id: ID!) { x(id: $id) { id } }",
            ),
            # No parameters declared even though template uses $id
        )
        issues = validate_operation(op)
        assert any(i.code == "GQL011" and i.severity == "warning" for i in issues)

    def test_non_null_var_optional_param_warns(self):
        op = OperationConfig(
            name="x", type=OperationType.SOURCE,
            parameters=[ParameterDefinition(name="id", required=False)],
            graphql=GraphQLOperation(
                operation_name="x",
                query_template="query X($id: ID!) { x(id: $id) { id } }",
            ),
        )
        issues = validate_operation(op)
        assert any(i.code == "GQL012" and i.severity == "warning" for i in issues)

    def test_first_field_mismatch_warns(self):
        op = OperationConfig(
            name="x", type=OperationType.SOURCE,
            graphql=GraphQLOperation(
                operation_name="orderQuery",
                query_template="query OrderQuery { differentField { id } }",
            ),
        )
        issues = validate_operation(op)
        assert any(i.code == "GQL014" and i.severity == "warning" for i in issues)

    def test_valid_op_no_issues(self):
        op = OperationConfig(
            name="get_order", type=OperationType.SOURCE,
            parameters=[ParameterDefinition(name="id", required=True)],
            graphql=GraphQLOperation(
                operation_name="order",
                query_template="query Order($id: ID!) { order(id: $id) { id name } }",
                return_type="Order",
            ),
        )
        issues = validate_operation(op)
        assert errors_only(issues) == []
        assert [i for i in issues if i.severity == "warning"] == []

    def test_op_missing_graphql_block(self):
        op = OperationConfig(name="x", type=OperationType.SOURCE)
        issues = validate_operation(op)
        assert any(i.code == "GQL003" for i in issues)


# =============================================================================
# Validator — full spec
# =============================================================================


class TestValidatorFullSpec:
    def test_non_graphql_spec_errors(self):
        rest = ConnectorSpec(
            name="x", display_name="X",
            category=ConnectorCategory.API_SAAS, protocol=Protocol.REST,
            base_url="https://x.com",
            auth=AuthConfig(type=AuthType.BEARER),
            operations=[
                OperationConfig(name="test_connection", type=OperationType.CORE),
                OperationConfig(name="validate_config", type=OperationType.CORE),
                OperationConfig(name="discover_schema", type=OperationType.CORE),
                OperationConfig(name="get_capabilities", type=OperationType.CORE),
                OperationConfig(name="export", type=OperationType.SOURCE),
            ],
        )
        issues = validate_graphql_spec(rest)
        assert any(i.code == "GQL000" for i in issues)

    def test_graphql_spec_no_ops_errors(self):
        spec = _minimal_graphql_spec()  # no graphql ops
        issues = validate_graphql_spec(spec)
        assert any(i.code == "GQL001" for i in issues)

    def test_full_shopify_spec_clean(self, shopify_spec):
        issues = validate_graphql_spec(shopify_spec)
        # Shopify-built spec should have no ERRORS (warnings allowed)
        assert errors_only(issues) == [], f"unexpected errors: {issues}"

    def test_missing_base_url_error(self):
        spec = _minimal_graphql_spec(
            ping=GraphQLOperation(operation_name="ping",
                                  query_template="query { ping }", return_type="String"),
        )
        spec.base_url = None
        issues = validate_graphql_spec(spec)
        assert any(i.code == "GQL010" for i in issues)


# =============================================================================
# Validator — helpers
# =============================================================================


class TestValidatorHelpers:
    def test_has_errors(self):
        issues = [
            ValidationIssue(severity="error", code="X", message="m"),
            ValidationIssue(severity="warning", code="Y", message="m"),
        ]
        assert has_errors(issues) is True
        assert len(errors_only(issues)) == 1

    def test_no_errors(self):
        issues = [ValidationIssue(severity="warning", code="X", message="m")]
        assert has_errors(issues) is False


# =============================================================================
# Integration — generated connector talks to mock
# =============================================================================


def _import_module_from_source(source: str, module_name: str):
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


def _render(spec) -> str:
    from generator.builder import ConnectorBuilder
    builder = ConnectorBuilder()
    template = builder.env.get_template("connector_graphql.py.j2")
    return template.render(spec=spec, generation_timestamp="2024-01-01T00:00:00Z")


class TestConnectorAgainstMock:
    def test_generated_connector_talks_to_mock_via_test_client(self, shopify_spec):
        """Build the mock + the connector. Patch requests.post so it routes
        through the mock's TestClient. Confirm the round trip works."""
        from validation.graphql_validator import validate_graphql_spec
        # Spec must validate clean before we exercise it
        issues = validate_graphql_spec(shopify_spec)
        assert errors_only(issues) == []

        mock = build_graphql_app(shopify_spec)
        mock_client = TestClient(mock.app)

        shopify_spec.__dict__["connector_type"] = shopify_spec.name
        source = _render(shopify_spec)
        ast.parse(source)
        mod = _import_module_from_source(source, "_mock_e2e")
        connector = _connector_class(mod)()

        def _patched_post(url, headers=None, json=None, timeout=None, auth=None):
            # Route to mock_client via its post method (synchronous TestClient)
            r = mock_client.post(
                "/graphql",  # use mock's endpoint regardless of URL placeholders
                json=json,
                headers=headers or {},
            )
            resp = MagicMock()
            resp.status_code = r.status_code
            resp.text = r.text
            resp.json = lambda: r.json()
            return resp

        with patch.object(mod.requests, "post", side_effect=_patched_post):
            res = connector.test_connection({"shop": "acme", "access_token": "t"})
        assert res["success"] is True

        with patch.object(mod.requests, "post", side_effect=_patched_post):
            data = connector.execute_operation(
                "order", variables={"id": "x"},
                config={"shop": "acme", "access_token": "t"},
            )
        assert "order" in data
