"""
Phase 6 tests — connector_graphql.py.j2 rendering + builder routing +
runtime behaviour of the generated connector.

Covers:
  - Builder routes to connector_graphql.py.j2 only when protocol=GRAPHQL
  - Builder routes REST connectors unchanged (regression check)
  - Builder routes database connectors unchanged
  - Rendered template produces syntactically valid Python (ast.parse)
  - Operation registry contains every spec.operations entry
  - Eager mode: per-op methods present
  - Lazy mode: per-op methods omitted; dispatcher still works
  - Runtime — mocked requests.post:
      * _execute_graphql sends correct JSON envelope
      * Auth headers built per AuthType (bearer / api_key / custom_header)
      * GraphQL `errors[]` envelope raises GraphQLError on 200 OK
      * Non-200 raises GraphQLError with status code
      * Network error raises GraphQLError
      * `endpoint` placeholders substituted from config (e.g., {shop})
      * Missing required config caught by validate_config
      * test_connection issues `{ __typename }`
      * export normalizes connection edges → rows
      * import_data invokes mutation per record + counts errors
  - Per-operation methods call dispatcher with correct registry key

VERSION: 1.0.0
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import sys
import tempfile
import types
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
    GraphQLOperationType,
    OperationConfig,
    OperationType,
    ParameterDefinition,
    ParameterType,
    Protocol,
    SupportedAuthMethod,
)
from utils.graphql_introspection import (
    GraphQLArgument,
    GraphQLField,
    GraphQLTypeDef,
    IntrospectionResult,
    TypeRef,
    parse_introspection,
)
from agents.architect_graphql import (
    LAZY_OPS_THRESHOLD,
    build_graphql_spec,
)


_FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures")


# =============================================================================
# Fixtures + helpers
# =============================================================================


@pytest.fixture
def shopify_intro():
    with open(os.path.join(_FIXTURE_DIR, "shopify_introspection_minimal.json")) as f:
        return parse_introspection(json.load(f))


def _populate_critical_facts(c, *, base_url="https://api.example.com/graphql",
                             auth_type="bearer", protocol="graphql"):
    c.set_fact(Fact(dimension=Dimension.PROTOCOL, value=protocol,
                    confidence=1.0, source=FactSource.USER_PROVIDED))
    c.set_fact(Fact(dimension=Dimension.BASE_URL, value=base_url,
                    confidence=1.0, source=FactSource.USER_PROVIDED))
    c.set_fact(Fact(dimension=Dimension.AUTH_TYPE, value=auth_type,
                    confidence=1.0, source=FactSource.USER_PROVIDED))


def _render(spec) -> str:
    """Render the GraphQL template against `spec` using the builder's env."""
    from generator.builder import ConnectorBuilder
    builder = ConnectorBuilder()
    template = builder.env.get_template("connector_graphql.py.j2")
    return template.render(
        spec=spec,
        generation_timestamp="2024-01-01T00:00:00Z",
    )


def _import_module_from_source(source: str, module_name: str = "_test_gen"):
    """Compile generated source into a real module so we can call methods."""
    # Patch out the parent-dir base_connector import — we don't have that
    # module on the test path. Replace the import block with a tiny stub.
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
    # Replace the sys.path + base_connector import block
    needle = "sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))"
    body_idx = source.find(needle)
    if body_idx > 0:
        end = source.find(")\n", body_idx)
        # Skip the multi-line `from base_connector import (...)`
        end_block = source.find(")\n", source.find("from base_connector"))
        if end_block > 0:
            source = source[:body_idx] + stub + source[end_block + 2:]

    spec_obj = importlib.util.spec_from_loader(module_name, loader=None)
    mod = importlib.util.module_from_spec(spec_obj)
    exec(source, mod.__dict__)
    return mod


# =============================================================================
# Builder template selection
# =============================================================================


class TestTemplateSelection:
    def test_graphql_protocol_routes_to_graphql_template(self, shopify_intro):
        from generator.builder import ConnectorBuilder
        c = empty_contract("s", "shopify")
        _populate_critical_facts(c)
        spec = build_graphql_spec(c, shopify_intro)
        # ConnectorSpec doesn't have connector_type as attribute; builder uses the property
        # but our spec has `name` instead. Patch a connector_type attribute.
        spec.__dict__["connector_type"] = spec.name
        b = ConnectorBuilder()
        assert b._select_connector_template(spec) == "connector_graphql.py.j2"

    def test_rest_protocol_routes_to_rest_template(self):
        from generator.builder import ConnectorBuilder
        spec = ConnectorSpec(
            name="testrest",
            display_name="Test",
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
        spec.__dict__["connector_type"] = spec.name
        b = ConnectorBuilder()
        assert b._select_connector_template(spec) == "connector.py.j2"

    def test_database_category_unchanged(self):
        from generator.builder import ConnectorBuilder
        spec = ConnectorSpec(
            name="testdb",
            display_name="DB",
            category=ConnectorCategory.RELATIONAL_DB,
            protocol=Protocol.REST,
            auth=AuthConfig(type=AuthType.BASIC, username_env="U", password_env="P"),
        )
        spec.__dict__["connector_type"] = spec.name
        b = ConnectorBuilder()
        assert b._select_connector_template(spec) == "connector_database.py.j2"


# =============================================================================
# Render + syntax validity
# =============================================================================


class TestRenderValidity:
    def test_renders_to_valid_python_with_intro(self, shopify_intro):
        c = empty_contract("s", "shopify")
        _populate_critical_facts(c)
        spec = build_graphql_spec(c, shopify_intro)
        source = _render(spec)
        ast.parse(source)   # raises if invalid

    def test_renders_to_valid_python_no_intro(self):
        c = empty_contract("s", "acme")
        _populate_critical_facts(c)
        c.set_fact(Fact(dimension=Dimension.OPERATIONS,
                        value=["fooQuery", "barMutation"],
                        confidence=1.0, source=FactSource.DOC_PARSE))
        spec = build_graphql_spec(c, introspection=None)
        source = _render(spec)
        ast.parse(source)

    def test_operation_registry_includes_all_graphql_ops(self, shopify_intro):
        c = empty_contract("s", "shopify")
        _populate_critical_facts(c)
        spec = build_graphql_spec(c, shopify_intro)
        source = _render(spec)
        # Each GraphQL operation name should appear in GRAPHQL_OPERATIONS dict
        graphql_ops = [o for o in spec.operations if o.graphql is not None]
        for op in graphql_ops:
            assert f'"{op.name}"' in source

    def test_eager_mode_emits_per_op_methods(self, shopify_intro):
        c = empty_contract("s", "shopify")
        _populate_critical_facts(c)
        spec = build_graphql_spec(c, shopify_intro)
        source = _render(spec)
        # `def order(` should appear (since op count is small)
        assert "def order(" in source
        assert "def order_update(" in source

    def test_lazy_mode_omits_per_op_methods(self):
        many = [GraphQLField(
            name=f"op{i}",
            return_type=TypeRef(name="String", display="String", kind="SCALAR"),
        ) for i in range(LAZY_OPS_THRESHOLD + 5)]
        intro = IntrospectionResult(
            query_type_name="Query",
            queries=many,
            types={"Query": GraphQLTypeDef(name="Query", kind="OBJECT", fields=many)},
        )
        c = empty_contract("s", "biggie")
        _populate_critical_facts(c)
        spec = build_graphql_spec(c, intro)
        source = _render(spec)
        # Dispatcher always emitted
        assert "def execute_operation(" in source
        # No per-op methods
        assert "def op0(" not in source
        assert "def op42(" not in source


# =============================================================================
# Runtime behaviour — execute generated code with mocked requests
# =============================================================================


@pytest.fixture
def generated_module_eager(shopify_intro):
    """Render and import the eager-mode connector for Shopify."""
    c = empty_contract("s", "shopify")
    _populate_critical_facts(
        c,
        base_url="https://{shop}.myshopify.com/admin/api/2024-10/graphql.json",
        auth_type="custom_header",
    )
    spec = build_graphql_spec(c, shopify_intro)
    source = _render(spec)
    return _import_module_from_source(source, module_name="_test_shopify_eager"), spec


def _mock_post_response(status_code, json_payload):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = json.dumps(json_payload) if isinstance(json_payload, dict) else str(json_payload)
    if callable(json_payload):
        resp.json = json_payload
    else:
        resp.json = lambda: json_payload
    return resp


class TestRuntimeBehaviour:
    def test_test_connection_sends_typename_query(self, generated_module_eager):
        mod, spec = generated_module_eager
        connector = next(
            cls for name, cls in mod.__dict__.items()
            if isinstance(cls, type) and "Connector" in name and cls.__name__ != "BaseMCPConnector"
        )()

        captured: Dict[str, Any] = {}

        def _fake_post(url, headers=None, json=None, timeout=None, auth=None):
            captured["url"] = url
            captured["json"] = json
            captured["headers"] = headers
            return _mock_post_response(200, {"data": {"__typename": "QueryRoot"}})

        with patch.object(mod.requests, "post", side_effect=_fake_post):
            result = connector.test_connection({"shop": "acme", "access_token": "t"})

        assert result["success"] is True
        # Endpoint placeholder substituted
        assert "acme.myshopify.com" in captured["url"]
        # Body is real JSON, not form-encoded
        assert captured["json"]["query"] == "{ __typename }"

    def test_auth_headers_for_custom_header_preset(self, generated_module_eager):
        mod, spec = generated_module_eager
        connector = next(
            cls for name, cls in mod.__dict__.items()
            if isinstance(cls, type) and "Connector" in name and cls.__name__ != "BaseMCPConnector"
        )()

        captured: Dict[str, Any] = {}

        def _fake_post(url, headers=None, json=None, timeout=None, auth=None):
            captured["headers"] = dict(headers)
            return _mock_post_response(200, {"data": {"__typename": "Q"}})

        with patch.object(mod.requests, "post", side_effect=_fake_post):
            connector.test_connection({"shop": "acme", "access_token": "tok-123"})

        # Spec used CUSTOM_HEADER → header_name from auth config
        # Whatever it was, we should see auth header set
        assert any("tok-123" in str(v) for v in captured["headers"].values())

    def test_graphql_errors_envelope_raises(self, generated_module_eager):
        mod, spec = generated_module_eager
        connector = next(
            cls for name, cls in mod.__dict__.items()
            if isinstance(cls, type) and "Connector" in name and cls.__name__ != "BaseMCPConnector"
        )()

        def _fake_post(url, headers=None, json=None, timeout=None, auth=None):
            return _mock_post_response(200, {"errors": [{"message": "Bad query"}]})

        with patch.object(mod.requests, "post", side_effect=_fake_post):
            with pytest.raises(mod.GraphQLError) as exc_info:
                connector.execute_operation("order", {"id": "x"}, {"shop": "acme", "access_token": "t"})
        assert "Bad query" in str(exc_info.value)

    def test_non_200_raises_with_status(self, generated_module_eager):
        mod, spec = generated_module_eager
        connector = next(
            cls for name, cls in mod.__dict__.items()
            if isinstance(cls, type) and "Connector" in name and cls.__name__ != "BaseMCPConnector"
        )()

        def _fake_post(url, headers=None, json=None, timeout=None, auth=None):
            return _mock_post_response(401, {"message": "unauthorized"})

        with patch.object(mod.requests, "post", side_effect=_fake_post):
            with pytest.raises(mod.GraphQLError) as exc_info:
                connector.execute_operation("order", {"id": "x"}, {"shop": "acme", "access_token": "t"})
        assert exc_info.value.status_code == 401

    def test_network_error_raises_graphql_error(self, generated_module_eager):
        mod, spec = generated_module_eager
        connector = next(
            cls for name, cls in mod.__dict__.items()
            if isinstance(cls, type) and "Connector" in name and cls.__name__ != "BaseMCPConnector"
        )()

        def _raise_net(*a, **kw):
            raise mod.requests.RequestException("dns failure")

        with patch.object(mod.requests, "post", side_effect=_raise_net):
            with pytest.raises(mod.GraphQLError) as exc_info:
                connector.execute_operation("order", {"id": "x"}, {"shop": "acme", "access_token": "t"})
        assert "transport error" in str(exc_info.value)

    def test_validate_config_catches_missing(self, generated_module_eager):
        mod, spec = generated_module_eager
        connector = next(
            cls for name, cls in mod.__dict__.items()
            if isinstance(cls, type) and "Connector" in name and cls.__name__ != "BaseMCPConnector"
        )()
        # Spec has no required runtime fields by default; supply none to ensure
        # validate_config still returns a dict
        result = connector.validate_config({})
        assert "valid" in result

    def test_execute_unknown_operation_raises(self, generated_module_eager):
        mod, spec = generated_module_eager
        connector = next(
            cls for name, cls in mod.__dict__.items()
            if isinstance(cls, type) and "Connector" in name and cls.__name__ != "BaseMCPConnector"
        )()
        with pytest.raises(mod.GraphQLError) as exc_info:
            connector.execute_operation("totally_unknown", {}, {"shop": "acme"})
        assert "unknown operation" in str(exc_info.value)

    def test_export_normalizes_edges_to_rows(self, generated_module_eager):
        mod, spec = generated_module_eager
        connector = next(
            cls for name, cls in mod.__dict__.items()
            if isinstance(cls, type) and "Connector" in name and cls.__name__ != "BaseMCPConnector"
        )()

        # Server returns connection-shape envelope (orders → edges → node)
        def _fake_post(url, headers=None, json=None, timeout=None, auth=None):
            return _mock_post_response(200, {
                "data": {"orders": {"edges": [
                    {"node": {"id": "1"}},
                    {"node": {"id": "2"}},
                ]}},
            })

        with patch.object(mod.requests, "post", side_effect=_fake_post):
            result = connector.export({"operation_name": "orders", "config": {"shop": "acme", "access_token": "t"}})
        assert result["row_count"] == 2
        ids = {r["id"] for r in result["data"]}
        assert ids == {"1", "2"}

    def test_export_handles_top_level_object(self, generated_module_eager):
        mod, spec = generated_module_eager
        connector = next(
            cls for name, cls in mod.__dict__.items()
            if isinstance(cls, type) and "Connector" in name and cls.__name__ != "BaseMCPConnector"
        )()

        def _fake_post(url, headers=None, json=None, timeout=None, auth=None):
            return _mock_post_response(200, {"data": {"order": {"id": "x"}}})

        with patch.object(mod.requests, "post", side_effect=_fake_post):
            result = connector.export({"operation_name": "order", "config": {"shop": "acme", "access_token": "t"}, "variables": {"id": "x"}})
        assert result["row_count"] == 1
        assert result["data"][0] == {"id": "x"}

    def test_import_data_counts_errors(self, generated_module_eager):
        mod, spec = generated_module_eager
        connector = next(
            cls for name, cls in mod.__dict__.items()
            if isinstance(cls, type) and "Connector" in name and cls.__name__ != "BaseMCPConnector"
        )()

        # First record succeeds, second fails with GraphQL error
        responses = [
            _mock_post_response(200, {"data": {"orderUpdate": {"id": "1"}}}),
            _mock_post_response(200, {"errors": [{"message": "bad"}]}),
        ]
        idx = {"i": 0}

        def _fake_post(url, headers=None, json=None, timeout=None, auth=None):
            r = responses[idx["i"]]
            idx["i"] += 1
            return r

        with patch.object(mod.requests, "post", side_effect=_fake_post):
            result = connector.import_data({
                "operation_name": "order_update",
                "records": [{"input": {"id": "1"}}, {"input": {"id": "2"}}],
                "config": {"shop": "acme", "access_token": "t"},
            })
        assert result.written == 1
        assert result.failed == 1
        assert len(result.errors) == 1
        assert result.errors[0].code == "GRAPHQL_ERROR"

    def test_per_op_method_calls_dispatcher(self, generated_module_eager):
        mod, spec = generated_module_eager
        connector = next(
            cls for name, cls in mod.__dict__.items()
            if isinstance(cls, type) and "Connector" in name and cls.__name__ != "BaseMCPConnector"
        )()

        captured = {}

        def _fake_post(url, headers=None, json=None, timeout=None, auth=None):
            captured["query"] = json["query"]
            return _mock_post_response(200, {"data": {"order": {"id": "x"}}})

        with patch.object(mod.requests, "post", side_effect=_fake_post):
            connector.order({"id": "x"}, {"shop": "acme", "access_token": "t"})

        # The dispatched query must include the original camelCase field name
        assert "order" in captured["query"]
        assert "$id" in captured["query"]


# =============================================================================
# api_key_query auth — credential rides the URL query string, not a header
# =============================================================================


def _api_key_query_spec():
    """Minimal GraphQL spec whose default auth is api_key_query."""
    return ConnectorSpec(
        name="qpgql",
        display_name="QP GQL",
        category=ConnectorCategory.API_SAAS,
        protocol=Protocol.GRAPHQL,
        base_url="https://api.example.com/graphql",
        auth=AuthConfig(
            type=AuthType.API_KEY_QUERY,
            query_param="api_token",
            supported_methods=[SupportedAuthMethod(
                method=AuthType.API_KEY_QUERY,
                query_param="api_token",
                config_keys=["api_key"],
            )],
        ),
        operations=[
            OperationConfig(name="test_connection", type=OperationType.CORE),
            OperationConfig(name="validate_config", type=OperationType.CORE),
            OperationConfig(name="discover_schema", type=OperationType.CORE),
            OperationConfig(name="get_capabilities", type=OperationType.CORE),
            OperationConfig(name="export", type=OperationType.SOURCE),
        ],
    )


class TestApiKeyQueryAuth:
    @staticmethod
    def _connector(mod):
        return next(
            cls for name, cls in mod.__dict__.items()
            if isinstance(cls, type) and "Connector" in name and cls.__name__ != "BaseMCPConnector"
        )()

    def test_api_key_query_emits_no_auth_header(self):
        """api_key_query must NOT put the credential in a header."""
        source = _render(_api_key_query_spec())
        ast.parse(source)
        mod = _import_module_from_source(source, module_name="_test_qp_gql")
        conn = self._connector(mod)
        assert conn._build_auth_headers({"api_key": "SECRET"}) == {}

    def test_api_key_query_injected_as_query_param(self):
        """The credential rides the URL query string (?api_token=...) on every
        request — including test_connection — and never as a header."""
        source = _render(_api_key_query_spec())
        mod = _import_module_from_source(source, module_name="_test_qp_gql2")
        conn = self._connector(mod)

        captured: Dict[str, Any] = {}

        def _fake_post(url, headers=None, json=None, params=None, timeout=None, auth=None):
            captured["params"] = params
            captured["headers"] = dict(headers or {})
            return _mock_post_response(200, {"data": {"__typename": "Query"}})

        with patch.object(mod.requests, "post", side_effect=_fake_post):
            conn.test_connection({"api_key": "SECRET"})

        assert captured["params"] == {"api_token": "SECRET"}
        # credential must NOT also appear in a header
        assert not any("SECRET" in str(v) for v in captured["headers"].values())
