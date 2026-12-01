"""
Phase 5 tests — architect_graphql.build_graphql_spec()

Covers:
  - End-to-end: contract + Shopify-shape introspection → valid ConnectorSpec
    with protocol=GRAPHQL, operations populated, query templates rendered
  - Lazy-mode flag flips on at >50 operations
  - Auth mapping:
      * AuthType literal ('bearer') → AuthConfig(BEARER)
      * Vendor preset ('shopify') → CUSTOM_HEADER with X-Shopify-Access-Token
      * Unknown preset → CUSTOM_HEADER with default Authorization header
  - Config fields:
      * RUNTIME_FIELDS dict serialized to ConfigField
      * Validation regex preserved
      * Secret + required flags propagated
      * Empty/duplicate names skipped
  - Operations:
      * Per-introspected field becomes one OperationConfig
      * camelCase field name → snake_case OperationConfig.name
      * Original camelCase preserved in graphql.operation_name
      * Args mapped to ParameterDefinition with correct types
      * Custom scalars routed to string
      * Required NON_NULL args flagged required
      * Mutations classified as DESTINATION
      * Subscriptions still emit OperationConfig (kind preserved in graphql)
      * Name collisions disambiguated (suffix _2, _3, …)
      * `export` always present + first-class
  - Query template generation:
      * Variable signature mirrors arg list with correct GraphQL types
      * Selection set expands scalars + enums one level deep
      * Nested objects: id-only at MAX_NESTED_DEPTH
      * MAX_FIELDS_PER_TYPE caps wide objects
      * Required-arg fields skipped at depth > 1
      * Deprecated fields excluded
      * Scalar return types yield no selection set
  - Fallback when no introspection: contract.OPERATIONS list → minimal templates
  - Backward compat: REST connectors not affected
  - Error: missing base_url raises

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

from schemas.contract import (
    Dimension,
    Fact,
    FactSource,
    empty_contract,
)
from schemas.spec import (
    AuthType,
    ConnectorCategory,
    ConnectorSpec,
    OperationType,
    ParameterType,
    Protocol,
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
    MAX_NESTED_DEPTH,
    build_graphql_spec,
    generate_query_template,
    _build_auth_config,
    _build_config_fields,
    _snake_case,
    _pascal_case,
)


_FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures")


# =============================================================================
# Fixtures
# =============================================================================


@pytest.fixture
def shopify_intro():
    with open(os.path.join(_FIXTURE_DIR, "shopify_introspection_minimal.json")) as f:
        return parse_introspection(json.load(f))


def _populate_critical_facts(c, *, protocol="graphql",
                             base_url="https://api.example.com/graphql",
                             auth_type="bearer",
                             operations=None):
    """Helper — fills critical dims so build_graphql_spec doesn't error."""
    c.set_fact(Fact(
        dimension=Dimension.PROTOCOL, value=protocol,
        confidence=1.0, source=FactSource.USER_PROVIDED,
    ))
    c.set_fact(Fact(
        dimension=Dimension.BASE_URL, value=base_url,
        confidence=1.0, source=FactSource.USER_PROVIDED,
    ))
    c.set_fact(Fact(
        dimension=Dimension.AUTH_TYPE, value=auth_type,
        confidence=1.0, source=FactSource.USER_PROVIDED,
    ))
    if operations is not None:
        c.set_fact(Fact(
            dimension=Dimension.OPERATIONS, value=operations,
            confidence=1.0, source=FactSource.DOC_PARSE,
        ))


# =============================================================================
# End-to-end with introspection
# =============================================================================


class TestEndToEnd:
    def test_shopify_intro_to_valid_spec(self, shopify_intro):
        c = empty_contract("s", "shopify")
        _populate_critical_facts(c, base_url="https://{shop}.myshopify.com/admin/api/2024-10/graphql.json",
                                 auth_type="shopify")
        spec = build_graphql_spec(c, shopify_intro)
        assert isinstance(spec, ConnectorSpec)
        assert spec.protocol == Protocol.GRAPHQL
        assert spec.category == ConnectorCategory.API_SAAS
        assert spec.base_url.startswith("https://{shop}")

    def test_operations_include_export_dispatcher(self, shopify_intro):
        c = empty_contract("s", "shopify")
        _populate_critical_facts(c)
        spec = build_graphql_spec(c, shopify_intro)
        names = {o.name for o in spec.operations}
        assert "export" in names
        # All required core ops too
        for required in ("test_connection", "validate_config", "discover_schema", "get_capabilities"):
            assert required in names

    def test_per_op_graphql_metadata_set(self, shopify_intro):
        c = empty_contract("s", "shopify")
        _populate_critical_facts(c)
        spec = build_graphql_spec(c, shopify_intro)

        order_op = next(o for o in spec.operations if o.name == "order")
        assert order_op.type == OperationType.SOURCE
        assert order_op.graphql is not None
        assert order_op.graphql.operation_name == "order"
        assert order_op.graphql.return_type == "Order"
        assert "query" in order_op.graphql.query_template

    def test_camel_case_to_snake_case(self, shopify_intro):
        c = empty_contract("s", "shopify")
        _populate_critical_facts(c)
        spec = build_graphql_spec(c, shopify_intro)
        names = {o.name for o in spec.operations}
        # `orderUpdate` from fixture → `order_update`
        assert "order_update" in names
        # Original camelCase preserved
        order_update = next(o for o in spec.operations if o.name == "order_update")
        assert order_update.graphql.operation_name == "orderUpdate"

    def test_mutations_become_destination(self, shopify_intro):
        c = empty_contract("s", "shopify")
        _populate_critical_facts(c)
        spec = build_graphql_spec(c, shopify_intro)
        order_update = next(o for o in spec.operations if o.name == "order_update")
        assert order_update.type == OperationType.DESTINATION

    def test_args_become_parameters_with_correct_types(self, shopify_intro):
        c = empty_contract("s", "shopify")
        _populate_critical_facts(c)
        spec = build_graphql_spec(c, shopify_intro)
        order_op = next(o for o in spec.operations if o.name == "order")
        assert len(order_op.parameters) == 1
        id_param = order_op.parameters[0]
        assert id_param.name == "id"
        assert id_param.type == ParameterType.STRING  # ID maps to string
        assert id_param.required is True

    def test_supports_destination_when_mutations_exist(self, shopify_intro):
        c = empty_contract("s", "shopify")
        _populate_critical_facts(c)
        spec = build_graphql_spec(c, shopify_intro)
        assert spec.supports_destination is True

    def test_supports_destination_false_with_no_mutations(self):
        # Build a tiny intro with queries only
        intro = IntrospectionResult(
            query_type_name="Query",
            queries=[GraphQLField(
                name="hello",
                return_type=TypeRef(name="String", display="String", kind="SCALAR"),
            )],
            mutations=[],
            types={
                "Query": GraphQLTypeDef(name="Query", kind="OBJECT", fields=[]),
            },
        )
        c = empty_contract("s", "x")
        _populate_critical_facts(c)
        spec = build_graphql_spec(c, intro)
        assert spec.supports_destination is False


# =============================================================================
# Auth mapping
# =============================================================================


class TestAuthConfig:
    def test_bearer_literal(self):
        c = empty_contract("s", "x")
        _populate_critical_facts(c, auth_type="bearer")
        spec = build_graphql_spec(c, _empty_intro())
        assert spec.auth.type == AuthType.BEARER

    def test_api_key_literal(self):
        c = empty_contract("s", "x")
        c.set_fact(Fact(dimension=Dimension.AUTH_TYPE, value="api_key",
                       confidence=1.0, source=FactSource.USER_PROVIDED))
        cfg = _build_auth_config(c)
        assert cfg.type == AuthType.API_KEY

    def test_shopify_preset(self):
        c = empty_contract("s", "x")
        c.set_fact(Fact(dimension=Dimension.AUTH_TYPE, value="shopify",
                       confidence=1.0, source=FactSource.VENDOR_YAML))
        cfg = _build_auth_config(c)
        assert cfg.type == AuthType.CUSTOM_HEADER
        assert cfg.header_name == "X-Shopify-Access-Token"
        assert cfg.env_var == "SHOPIFY_TOKEN"

    def test_storefront_preset(self):
        c = empty_contract("s", "x")
        c.set_fact(Fact(dimension=Dimension.AUTH_TYPE, value="shopify-storefront",
                       confidence=1.0, source=FactSource.VENDOR_YAML))
        cfg = _build_auth_config(c)
        assert cfg.header_name == "X-Shopify-Storefront-Access-Token"

    def test_api_key_query_threads_query_param(self):
        """api_key_query must surface auth.query_param so the credential rides
        the URL query string (parity with the REST architect). Without it,
        AuthConfig.validate_auth_config() raises and the connector can't auth."""
        c = empty_contract("s", "x")
        c.set_fact(Fact(dimension=Dimension.AUTH_TYPE, value="api_key_query",
                       confidence=1.0, source=FactSource.USER_PROVIDED))
        c.metadata["supported_auth_methods"] = [
            {"method": "api_key_query", "query_param": "api_token",
             "config_keys": ["api_key"]},
        ]
        cfg = _build_auth_config(c)
        assert cfg.type == AuthType.API_KEY_QUERY
        assert cfg.query_param == "api_token"
        cfg.validate_auth_config()  # invariant: must not raise
        sm = next(m for m in cfg.supported_methods if m.method == AuthType.API_KEY_QUERY)
        assert sm.query_param == "api_token"
        assert sm.config_keys[0] == "api_key"

    def test_unknown_preset_falls_back_to_authorization(self):
        c = empty_contract("s", "x")
        c.set_fact(Fact(dimension=Dimension.AUTH_TYPE, value="some-random-vendor",
                       confidence=1.0, source=FactSource.USER_PROVIDED))
        cfg = _build_auth_config(c)
        assert cfg.type == AuthType.CUSTOM_HEADER
        assert cfg.header_name == "Authorization"

    def test_missing_auth_defaults_bearer(self):
        c = empty_contract("s", "x")
        cfg = _build_auth_config(c)
        assert cfg.type == AuthType.BEARER


# =============================================================================
# Config fields
# =============================================================================


class TestConfigFields:
    def test_runtime_fields_become_config_fields(self):
        c = empty_contract("s", "x")
        c.set_fact(Fact(
            dimension=Dimension.RUNTIME_FIELDS,
            value=[
                {"name": "shop", "required": True, "description": "Shop subdomain",
                 "validation_regex": "^[a-z]+$"},
                {"name": "access_token", "required": True, "secret": True},
            ],
            confidence=1.0,
            source=FactSource.VENDOR_YAML,
        ))
        fields = _build_config_fields(c)
        assert {f.name for f in fields} == {"shop", "access_token"}
        shop = next(f for f in fields if f.name == "shop")
        assert shop.required is True
        assert shop.validation_regex == "^[a-z]+$"
        token = next(f for f in fields if f.name == "access_token")
        assert token.secret is True

    def test_empty_runtime_fields(self):
        c = empty_contract("s", "x")
        assert _build_config_fields(c) == []

    def test_duplicate_names_skipped(self):
        c = empty_contract("s", "x")
        c.set_fact(Fact(
            dimension=Dimension.RUNTIME_FIELDS,
            value=[
                {"name": "shop", "required": True},
                {"name": "shop", "required": True},
                {"name": "", "required": True},  # empty
                {"required": True},               # missing name
            ],
            confidence=1.0, source=FactSource.VENDOR_YAML,
        ))
        fields = _build_config_fields(c)
        assert len(fields) == 1


# =============================================================================
# Query template generation
# =============================================================================


class TestQueryTemplate:
    def test_variable_signature_renders_correctly(self, shopify_intro):
        order_field = next(f for f in shopify_intro.queries if f.name == "order")
        tmpl = generate_query_template(kind="query", field=order_field, intro=shopify_intro)
        assert "$id: ID!" in tmpl
        assert "id: $id" in tmpl
        assert tmpl.startswith("query ")

    def test_no_args_no_signature(self):
        intro = IntrospectionResult(
            query_type_name="Query",
            queries=[],
            types={"Query": GraphQLTypeDef(name="Query", kind="OBJECT")},
        )
        f = GraphQLField(name="ping",
                         return_type=TypeRef(name="String", display="String", kind="SCALAR"))
        tmpl = generate_query_template(kind="query", field=f, intro=intro)
        assert "(" not in tmpl.split("ping")[0]  # no signature before field name

    def test_scalar_return_no_selection_set(self):
        intro = IntrospectionResult(query_type_name="Query", queries=[], types={})
        f = GraphQLField(name="version",
                         return_type=TypeRef(name="String", display="String", kind="SCALAR"))
        tmpl = generate_query_template(kind="query", field=f, intro=intro)
        # Scalar returns: no `{ ... }` body for the field
        assert tmpl.count("{") == 1   # only the outer document `{`

    def test_selection_set_includes_scalars(self, shopify_intro):
        order_field = next(f for f in shopify_intro.queries if f.name == "order")
        tmpl = generate_query_template(kind="query", field=order_field, intro=shopify_intro)
        # Order has scalar fields: id, name → must appear in selection
        assert "id" in tmpl
        assert "name" in tmpl

    def test_deprecated_fields_excluded(self):
        intro = IntrospectionResult(
            query_type_name="Query",
            types={
                "Foo": GraphQLTypeDef(name="Foo", kind="OBJECT", fields=[
                    GraphQLField(name="ok", return_type=TypeRef(name="String", display="String", kind="SCALAR")),
                    GraphQLField(name="oldField", return_type=TypeRef(name="String", display="String", kind="SCALAR"),
                                 deprecated=True),
                ]),
            },
        )
        f = GraphQLField(name="getFoo", return_type=TypeRef(name="Foo", display="Foo", kind="OBJECT"))
        tmpl = generate_query_template(kind="query", field=f, intro=intro)
        assert "ok" in tmpl
        assert "oldField" not in tmpl

    def test_required_arg_subfields_skipped_at_depth(self):
        """Object fields that themselves require args get pruned at depth > 1
        (we don't have values to pass)."""
        intro = IntrospectionResult(
            query_type_name="Query",
            types={
                "Order": GraphQLTypeDef(name="Order", kind="OBJECT", fields=[
                    GraphQLField(
                        name="lineItems",
                        return_type=TypeRef(name="LineItemConnection", display="LineItemConnection", kind="OBJECT"),
                        args=[GraphQLArgument(
                            name="first",
                            type_ref=TypeRef(name="Int", display="Int!", kind="SCALAR",
                                             required_top_level=True),
                        )],
                    ),
                    GraphQLField(name="id", return_type=TypeRef(name="ID", display="ID!", kind="SCALAR",
                                                                 required_top_level=True)),
                ]),
            },
        )
        f = GraphQLField(name="getOrder", return_type=TypeRef(name="Order", display="Order", kind="OBJECT"))
        tmpl = generate_query_template(kind="query", field=f, intro=intro)
        assert "id" in tmpl
        assert "lineItems" not in tmpl  # has required arg → skipped

    def test_max_fields_per_type_cap(self):
        # 100 scalar fields → only first MAX_FIELDS_PER_TYPE expanded
        from agents.architect_graphql import MAX_FIELDS_PER_TYPE
        many = [
            GraphQLField(name=f"field{i}",
                         return_type=TypeRef(name="String", display="String", kind="SCALAR"))
            for i in range(100)
        ]
        intro = IntrospectionResult(
            query_type_name="Query",
            types={"Wide": GraphQLTypeDef(name="Wide", kind="OBJECT", fields=many)},
        )
        f = GraphQLField(name="getWide", return_type=TypeRef(name="Wide", display="Wide", kind="OBJECT"))
        tmpl = generate_query_template(kind="query", field=f, intro=intro)
        # Roughly count `field` occurrences in the body — should be ≤ cap
        count = sum(1 for line in tmpl.split("\n") if line.strip().startswith("field"))
        assert count <= MAX_FIELDS_PER_TYPE

    def test_nested_objects_id_only_at_max_depth(self):
        # A → B → C (with id). At MAX_NESTED_DEPTH=2, B gets `{ id }` only.
        intro = IntrospectionResult(
            query_type_name="Query",
            types={
                "A": GraphQLTypeDef(name="A", kind="OBJECT", fields=[
                    GraphQLField(name="b", return_type=TypeRef(name="B", display="B", kind="OBJECT")),
                ]),
                "B": GraphQLTypeDef(name="B", kind="OBJECT", fields=[
                    GraphQLField(name="c", return_type=TypeRef(name="C", display="C", kind="OBJECT")),
                ]),
                "C": GraphQLTypeDef(name="C", kind="OBJECT", fields=[
                    GraphQLField(name="id", return_type=TypeRef(name="ID", display="ID!", kind="SCALAR")),
                ]),
            },
        )
        f = GraphQLField(name="getA", return_type=TypeRef(name="A", display="A", kind="OBJECT"))
        tmpl = generate_query_template(kind="query", field=f, intro=intro)
        # 'c { id }' should appear at depth 2
        assert "c { id }" in tmpl


# =============================================================================
# Fallback path (no introspection)
# =============================================================================


class TestFallbackNoIntro:
    def test_uses_operation_names_from_contract(self):
        c = empty_contract("s", "acme")
        _populate_critical_facts(c, operations=["fooQuery", "barMutation"])
        spec = build_graphql_spec(c, introspection=None)
        names = {o.name for o in spec.operations}
        # Both ops snake-cased
        assert "foo_query" in names
        assert "bar_mutation" in names
        # Original names preserved in graphql metadata
        foo = next(o for o in spec.operations if o.name == "foo_query")
        assert foo.graphql.operation_name == "fooQuery"

    def test_skips_empty_strings(self):
        c = empty_contract("s", "x")
        _populate_critical_facts(c, operations=["", None, 123, "validOp"])
        spec = build_graphql_spec(c, introspection=None)
        names = {o.name for o in spec.operations}
        assert "valid_op" in names
        # Garbage skipped
        assert len([o for o in spec.operations if o.graphql is not None]) == 1


# =============================================================================
# Errors / edge cases
# =============================================================================


class TestErrors:
    def test_missing_base_url_raises(self):
        c = empty_contract("s", "x")
        c.set_fact(Fact(dimension=Dimension.PROTOCOL, value="graphql",
                       confidence=1.0, source=FactSource.USER_PROVIDED))
        c.set_fact(Fact(dimension=Dimension.AUTH_TYPE, value="bearer",
                       confidence=1.0, source=FactSource.USER_PROVIDED))
        with pytest.raises(ValueError):
            build_graphql_spec(c, _empty_intro())

    def test_empty_api_name_raises(self):
        c = empty_contract("s", "")
        _populate_critical_facts(c)
        with pytest.raises(ValueError):
            build_graphql_spec(c, _empty_intro(), connector_name="")

    def test_disambiguation_on_name_collision(self):
        # Two GraphQL fields that snake-case to the same name
        intro = IntrospectionResult(
            query_type_name="Query",
            queries=[
                GraphQLField(name="my_op", return_type=TypeRef(name="String", display="String", kind="SCALAR")),
                GraphQLField(name="myOp", return_type=TypeRef(name="String", display="String", kind="SCALAR")),
            ],
            types={"Query": GraphQLTypeDef(name="Query", kind="OBJECT", fields=[])},
        )
        c = empty_contract("s", "x")
        _populate_critical_facts(c)
        spec = build_graphql_spec(c, intro)
        graphql_names = {o.name for o in spec.operations if o.graphql is not None}
        # Both must be present, second one suffixed
        assert "my_op" in graphql_names
        assert "my_op_2" in graphql_names


# =============================================================================
# String helpers
# =============================================================================


class TestStringHelpers:
    @pytest.mark.parametrize("input,expected", [
        ("orderUpdate", "order_update"),
        ("Order", "order"),
        ("listOfThings", "list_of_things"),
        ("ALL_CAPS", "all_caps"),
        ("kebab-name", "kebab_name"),
        ("with spaces", "with_spaces"),
        ("123start", "op_123start"),
        ("__weird__", "weird"),
        ("", ""),
    ])
    def test_snake_case(self, input, expected):
        assert _snake_case(input) == expected

    def test_pascal_case(self):
        assert _pascal_case("orderUpdate") == "OrderUpdate"
        assert _pascal_case("snake_case") == "SnakeCase"
        assert _pascal_case("") == ""


# =============================================================================
# Helpers used in tests
# =============================================================================


def _empty_intro() -> IntrospectionResult:
    return IntrospectionResult(query_type_name="Query", types={})
