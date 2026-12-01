"""
Phase 1 tests — Protocol enum, GraphQLOperation, ConnectorSpec.protocol field,
spec_version 1.0 → 1.1 migration.

Covers:
  - Protocol enum values
  - GraphQLOperation pydantic validation
  - ConnectorSpec.protocol defaults to REST (backward compat)
  - OperationConfig.graphql is optional and properly typed
  - Spec serialisation roundtrip preserves protocol
  - migrate_spec(v1.0) yields v1.1 with protocol='rest'
  - migrate_spec(v0.9) chains through to v1.1
  - Already-v1.1 specs are not re-migrated
  - Legacy specs without version end up at v1.1 with protocol='rest'

VERSION: 1.0.0
"""

from __future__ import annotations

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
    GraphQLOperation,
    GraphQLOperationType,
    OperationConfig,
    OperationType,
    Protocol,
)
from schemas.versioning import (
    SPEC_VERSION,
    is_compatible_version,
    migrate_spec,
    requires_migration,
)


# =============================================================================
# Protocol enum
# =============================================================================


class TestProtocolEnum:
    def test_values(self):
        assert Protocol.REST.value == "rest"
        assert Protocol.GRAPHQL.value == "graphql"
        assert Protocol.OPENAPI.value == "openapi"
        assert Protocol.AUTO.value == "auto"

    def test_string_coercion(self):
        # str enum subclasses compare equal to their string value
        assert Protocol.REST == "rest"
        assert Protocol("graphql") is Protocol.GRAPHQL


# =============================================================================
# GraphQLOperation
# =============================================================================


class TestGraphQLOperation:
    def test_minimal_construction(self):
        op = GraphQLOperation(
            operation_name="order",
            query_template="query order($id: ID!) { order(id: $id) { id } }",
        )
        assert op.operation_type == GraphQLOperationType.QUERY
        assert op.return_type is None

    def test_mutation(self):
        op = GraphQLOperation(
            operation_type=GraphQLOperationType.MUTATION,
            operation_name="orderUpdate",
            query_template="mutation { orderUpdate { id } }",
            return_type="OrderUpdatePayload",
        )
        assert op.operation_type == GraphQLOperationType.MUTATION
        assert op.return_type == "OrderUpdatePayload"

    def test_required_fields(self):
        from pydantic import ValidationError
        with pytest.raises(ValidationError):
            GraphQLOperation(operation_name="x")  # missing query_template
        with pytest.raises(ValidationError):
            GraphQLOperation(query_template="query { x }")  # missing operation_name


# =============================================================================
# ConnectorSpec — backward compat (protocol defaults to REST)
# =============================================================================


_REQUIRED_API_SAAS_OPS = [
    OperationConfig(name="test_connection", type=OperationType.CORE),
    OperationConfig(name="validate_config", type=OperationType.CORE),
    OperationConfig(name="discover_schema", type=OperationType.CORE),
    OperationConfig(name="get_capabilities", type=OperationType.CORE),
    OperationConfig(name="export", type=OperationType.SOURCE),
]


def _minimal_spec(**overrides) -> ConnectorSpec:
    base = dict(
        name="testconn",
        display_name="Test",
        category=ConnectorCategory.API_SAAS,
        auth=AuthConfig(type=AuthType.BEARER),
        operations=list(_REQUIRED_API_SAAS_OPS),
    )
    base.update(overrides)
    return ConnectorSpec(**base)


class TestConnectorSpecProtocol:
    def test_default_protocol_is_rest(self):
        spec = _minimal_spec()
        assert spec.protocol == Protocol.REST

    def test_explicit_graphql(self):
        spec = _minimal_spec(protocol=Protocol.GRAPHQL)
        assert spec.protocol == Protocol.GRAPHQL

    def test_string_value_accepted(self):
        # Pydantic auto-coerces string → enum
        spec = _minimal_spec(protocol="graphql")
        assert spec.protocol == Protocol.GRAPHQL

    def test_invalid_protocol_rejected(self):
        from pydantic import ValidationError
        with pytest.raises(ValidationError):
            _minimal_spec(protocol="rpc")

    def test_serialise_roundtrip_preserves_protocol(self):
        spec = _minimal_spec(protocol=Protocol.GRAPHQL)
        data = spec.model_dump(mode="json")
        assert data["protocol"] == "graphql"
        restored = ConnectorSpec.model_validate(data)
        assert restored.protocol == Protocol.GRAPHQL


class TestOperationConfigGraphQL:
    def test_graphql_field_optional(self):
        op = OperationConfig(name="list_orders", type=OperationType.SOURCE)
        assert op.graphql is None

    def test_graphql_field_populated(self):
        op = OperationConfig(
            name="get_order",
            type=OperationType.SOURCE,
            graphql=GraphQLOperation(
                operation_name="order",
                query_template="query order($id: ID!) { order(id: $id) { id } }",
                return_type="Order",
            ),
        )
        assert op.graphql is not None
        assert op.graphql.operation_name == "order"
        assert op.graphql.return_type == "Order"

    def test_graphql_dict_coercion(self):
        # Common pattern when loading from JSON
        op = OperationConfig.model_validate({
            "name": "get_order",
            "type": "source",
            "graphql": {
                "operation_name": "order",
                "query_template": "query order { id }",
            },
        })
        assert isinstance(op.graphql, GraphQLOperation)


# =============================================================================
# Versioning + migration
# =============================================================================


class TestSpecVersion:
    def test_current_version_is_1_1(self):
        assert SPEC_VERSION == "1.1"

    def test_v10_requires_migration(self):
        assert requires_migration("1.0") is True

    def test_v11_does_not_require_migration(self):
        assert requires_migration("1.1") is False

    def test_v10_is_compatible(self):
        assert is_compatible_version("1.0") is True

    def test_v11_is_compatible(self):
        assert is_compatible_version("1.1") is True

    def test_too_old_rejected(self):
        assert is_compatible_version("0.5") is False


class TestMigration:
    def test_v10_to_v11_adds_protocol_rest(self):
        spec_v10 = {
            "name": "shopify",
            "display_name": "Shopify",
            "category": "api_saas",
            "spec_version": "1.0",
            "auth": {"type": "bearer"},
            "operations": [],
        }
        out = migrate_spec(spec_v10)
        assert out["spec_version"] == "1.1"
        assert out["protocol"] == "rest"

    def test_v10_with_protocol_already_set_preserved(self):
        spec = {
            "name": "x",
            "display_name": "X",
            "category": "api_saas",
            "spec_version": "1.0",
            "auth": {"type": "bearer"},
            "protocol": "graphql",   # someone hand-edited
        }
        out = migrate_spec(spec)
        assert out["protocol"] == "graphql"
        assert out["spec_version"] == "1.1"

    def test_v11_unchanged(self):
        spec = {
            "name": "x",
            "display_name": "X",
            "category": "api_saas",
            "spec_version": "1.1",
            "protocol": "graphql",
            "auth": {"type": "bearer"},
        }
        out = migrate_spec(spec)
        assert out == spec

    def test_v09_chains_through_to_v11(self):
        spec_v09 = {
            "name": "old",
            "type": "api_saas",                 # old field name
            "spec_version": "0.9",
            "required_config": ["api_key"],
            "auth_type": "bearer",
        }
        out = migrate_spec(spec_v09)
        assert out["spec_version"] == "1.1"
        assert out["protocol"] == "rest"
        assert "category" in out          # 0.9→1.0 renamed type→category
        assert out["category"] == "api_saas"

    def test_legacy_spec_without_version_lands_at_v11(self):
        spec = {
            "name": "ancient",
            "type": "api_saas",
            "auth_type": "bearer",
            "required_config": ["token"],
        }
        out = migrate_spec(spec)
        assert out["spec_version"] == "1.1"
        assert out["protocol"] == "rest"

    def test_migrated_spec_loads_into_pydantic_model(self):
        """Round-trip: dict → migrate → ConnectorSpec model.

        This is the strict regression check — if migration produces a dict
        that the v1.1 model can't load, REST connectors break in prod.
        """
        spec_v10 = {
            "name": "stripe",
            "display_name": "Stripe",
            "category": "api_saas",
            "spec_version": "1.0",
            "auth": {"type": "bearer"},
            "config_fields": [
                {"name": "api_key", "secret": True, "required": True},
            ],
            "operations": [
                {"name": "test_connection", "type": "core"},
                {"name": "validate_config", "type": "core"},
                {"name": "discover_schema", "type": "core"},
                {"name": "get_capabilities", "type": "core"},
                {"name": "export", "type": "source"},
                {"name": "list_customers", "type": "source"},
            ],
        }
        migrated = migrate_spec(spec_v10)
        restored = ConnectorSpec.model_validate(migrated)
        assert restored.protocol == Protocol.REST
        assert restored.name == "stripe"
        assert any(o.name == "list_customers" for o in restored.operations)


# =============================================================================
# Backward-compat regression — existing REST connectors round-trip identically
# =============================================================================


class TestBackwardCompat:
    def test_v11_rest_serialises_without_extra_fields(self):
        """A v1.1 REST spec dumped + reloaded should be identical (no
        accidental field additions that would break existing connectors)."""
        spec = _minimal_spec()
        out = spec.model_dump(mode="json", exclude_unset=False)
        # Critical: protocol present and = "rest"
        assert out["protocol"] == "rest"
        # Operations don't carry graphql metadata for REST
        assert all(o.get("graphql") is None for o in out.get("operations", []))

    def test_loading_v11_spec_with_only_rest_protocol_works(self):
        spec = _minimal_spec(protocol=Protocol.REST)
        data = spec.model_dump(mode="json")
        assert ConnectorSpec.model_validate(data).protocol == Protocol.REST

    def test_loading_v11_spec_with_graphql_operations(self):
        ops = list(_REQUIRED_API_SAAS_OPS) + [
            OperationConfig(
                name="list_orders",
                type=OperationType.SOURCE,
                graphql=GraphQLOperation(
                    operation_name="orders",
                    query_template="query { orders { id } }",
                ),
            ),
        ]
        spec = _minimal_spec(protocol=Protocol.GRAPHQL, operations=ops)
        data = spec.model_dump(mode="json")
        restored = ConnectorSpec.model_validate(data)
        assert restored.protocol == Protocol.GRAPHQL
        graphql_op = next(o for o in restored.operations if o.name == "list_orders")
        assert graphql_op.graphql.operation_name == "orders"
