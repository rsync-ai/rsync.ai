"""
Tests for the Connector Builder

Validates:
1. Template rendering produces valid Python
2. Generated code has required methods
3. Metadata JSON is valid
"""

import json
import ast
import pytest
from datetime import datetime

from agents.tool_generator.schemas.spec import (
    ConnectorSpec,
    AuthConfig,
    AuthType,
    ConnectorCategory,
    OperationConfig,
    OperationType,
    ConfigField,
    ResourceConfig,
    ParameterDefinition,
    ParameterType,
    create_core_operations,
    create_api_operations,
    create_database_operations,
)
from agents.tool_generator.generator.builder import (
    ConnectorBuilder,
    GeneratedConnector,
    generate_connector_code,
    validate_generated_code,
    validate_metadata,
)
from agents.tool_generator.contracts.python_literal_sanitizer import sanitize_python_json_literals


# =============================================================================
# FIXTURES
# =============================================================================

@pytest.fixture
def api_spec():
    """Sample API connector spec"""
    return ConnectorSpec(
        name="test_api",
        display_name="Test API",
        version="1.0.0",
        description="Test API connector for unit tests",
        category=ConnectorCategory.API_SAAS,
        supports_source=True,
        supports_destination=False,
        base_url="https://api.test.com/v1",
        auth=AuthConfig(
            type=AuthType.BEARER,
            header_name="Authorization",
            header_prefix="Bearer",
            env_var="MCP_API_KEY",
        ),
        config_fields=[
            ConfigField(name="api_key", required=True, secret=True, env_var="MCP_API_KEY"),
        ],
        operations=create_api_operations(),
        resources=[
            ResourceConfig(
                name="contacts",
                endpoint="/contacts",
                supports_list=True,
                supports_get=True,
                supports_create=True,
            ),
        ],
    )


@pytest.fixture
def database_spec():
    """Sample database connector spec"""
    return ConnectorSpec(
        name="test_db",
        display_name="Test Database",
        version="1.0.0",
        description="Test database connector for unit tests",
        category=ConnectorCategory.RELATIONAL_DB,
        supports_source=True,
        supports_destination=True,
        auth=AuthConfig(
            type=AuthType.BASIC,
            username_env="MCP_DB_USER",
            password_env="MCP_DB_PASSWORD",
        ),
        config_fields=[
            ConfigField(name="host", required=True, env_var="MCP_HOST"),
            ConfigField(name="port", required=False, default=5432),
            ConfigField(name="database", required=True, env_var="MCP_DATABASE"),
            ConfigField(name="user", required=True, env_var="MCP_DB_USER"),
            ConfigField(name="password", required=True, secret=True, env_var="MCP_DB_PASSWORD"),
        ],
        operations=create_database_operations(),
    )


@pytest.fixture
def builder():
    """ConnectorBuilder instance"""
    return ConnectorBuilder()


# =============================================================================
# SCHEMA TESTS
# =============================================================================

class TestConnectorSpec:
    """Test ConnectorSpec validation"""
    
    def test_valid_api_spec(self, api_spec):
        """Test valid API spec passes validation"""
        assert api_spec.name == "test_api"
        assert api_spec.class_name == "TestApiMCPServer"
        assert api_spec.connector_type == "test-api"
    
    def test_valid_database_spec(self, database_spec):
        """Test valid database spec passes validation"""
        assert database_spec.name == "test_db"
        assert database_spec.class_name == "TestDbMCPServer"
    
    def test_invalid_name_rejected(self):
        """Test invalid connector names are rejected"""
        with pytest.raises(ValueError, match="lowercase"):
            ConnectorSpec(
                name="InvalidName",  # PascalCase not allowed
                display_name="Test",
                category=ConnectorCategory.API_SAAS,
                auth=AuthConfig(type=AuthType.BEARER),
                operations=create_core_operations(),
            )
    
    def test_missing_required_operations_warning(self):
        """Test missing required operations are rejected at the schema level"""
        # ConnectorSpec validates required operations at construction time (Pydantic model validator)
        with pytest.raises(ValueError, match="Missing required operations"):
            ConnectorSpec(
                name="partial_spec",
                display_name="Partial",
                category=ConnectorCategory.API_SAAS,
                auth=AuthConfig(type=AuthType.BEARER),
                operations=[
                    OperationConfig(name="test_connection", type=OperationType.CORE),
                ],
            )


# =============================================================================
# BUILDER TESTS
# =============================================================================

class TestConnectorBuilder:
    """Test ConnectorBuilder functionality"""
    
    def test_build_api_connector(self, builder, api_spec):
        """Test building an API connector"""
        result = builder.build(api_spec)
        
        assert isinstance(result, GeneratedConnector)
        assert result.name == "test_api"
        assert len(result.code) > 0
        assert len(result.metadata) > 0
        assert len(result.requirements) > 0
    
    def test_build_database_connector(self, builder, database_spec):
        """Test building a database connector"""
        result = builder.build(database_spec)
        
        assert isinstance(result, GeneratedConnector)
        assert result.name == "test_db"
        assert "BaseMCPConnector" in result.code
    
    def test_generated_code_is_valid_python(self, builder, api_spec):
        """Test generated code parses as valid Python"""
        result = builder.build(api_spec)
        
        # Should not raise SyntaxError
        tree = ast.parse(result.code)
        assert tree is not None
    
    def test_generated_code_has_required_methods(self, builder, api_spec):
        """Test generated code contains required methods"""
        result = builder.build(api_spec)
        
        required_methods = [
            "def __init__",
            "def get_capabilities",
            "def validate_config",
            "def test_connection",
            "def discover_schema",
        ]
        
        for method in required_methods:
            assert method in result.code, f"Missing method: {method}"
    
    def test_generated_code_inherits_base(self, builder, api_spec):
        """Test generated code inherits from BaseMCPConnector"""
        result = builder.build(api_spec)

        assert "class TestApiMCPServer(BaseMCPConnector)" in result.code

    def test_generated_api_connector_follows_generic_discovery_contract(self, builder, api_spec):
        """Every newly generated REST/api_saas connector must implement the
        generic discovery contract introduced in PR #46:

          1. ``discover_schema`` calls ``test_connection`` before doing any
             other work, so a bad credential fails closed at table-
             selection time instead of returning a hardcoded resource list.
          2. The helpers ``_extract_first_row`` and ``_infer_columns_from_row``
             are present so the limit=1 probe can populate ``columns`` from
             the first record.
          3. Resource entries reserve ``columns`` and ``row_count`` slots
             with the canonical -1 sentinel for "unknown".

        This is a regression guard. If anyone removes any of these from
        ``connector.py.j2`` the test fires immediately rather than the
        bug surfacing weeks later when a user notices the HITL table
        list is empty for a freshly generated connector.
        """
        result = builder.build(api_spec)
        code = result.code

        # 1. discover_schema must call test_connection BEFORE returning
        # the resource list. We assert the literal pattern emitted by
        # the template — the only place the phrase "auth check failed"
        # appears.
        assert "auth check failed" in code, (
            "Generated discover_schema does not auth-check before returning the "
            "resource list. Bad credentials would leak a fake catalog."
        )
        assert "self.test_connection(config)" in code, (
            "Generated discover_schema does not call test_connection at the top."
        )

        # 2. Both helpers must be present so column inference works.
        assert "def _extract_first_row(" in code, "Generated connector missing _extract_first_row helper"
        assert "def _infer_columns_from_row(" in code, "Generated connector missing _infer_columns_from_row helper"

        # 3. The resource template must reserve columns + row_count slots
        # so even an API that doesn't expose totals shows the canonical
        # "-1" sentinel rather than omitting the field.
        assert '"columns": []' in code, "Generated resource entries missing columns slot"
        assert '"row_count": -1' in code, "Generated resource entries missing -1 row_count sentinel"

        # 4. The response_data_key field must be threaded through so the
        # first-row extractor knows where to look (e.g. Stripe's "data",
        # HubSpot's "results"). Empty default is fine; the field
        # itself must be present in the rendered code.
        assert '"response_data_key":' in code, (
            "Generated resource entries missing response_data_key plumbing"
        )

    def test_generated_api_connector_imports_real_columns(self, builder, api_spec):
        """The column-inference helper must do its work — verify it's
        actually invoked in discover_schema, not just defined on the
        class.
        """
        result = builder.build(api_spec)
        assert "self._infer_columns_from_row(" in result.code, (
            "_infer_columns_from_row is defined but not called from discover_schema"
        )
        assert "self._extract_first_row(" in result.code, (
            "_extract_first_row is defined but not called from discover_schema"
        )

    def test_generated_api_connector_emits_canonical_types(self, builder, api_spec):
        """``_infer_columns_from_row`` must map probed values to the
        canonical type vocabulary (string, integer, number, boolean,
        json, ...) so sinks can translate to their dialect without per-
        source code. Regression guard for PR-B's source-side canonical
        emission — if anyone reverts the helper to emit "object" /
        "array" / "unknown" the sink falls back to TEXT for every
        nested column.
        """
        result = builder.build(api_spec)
        code = result.code

        # dict / list values must collapse to canonical "json".
        assert 'return "json"' in code, (
            "_infer_columns_from_row no longer maps dict/list -> canonical 'json'. "
            "Nested values would land as TEXT in the sink."
        )
        # None must fall back to canonical "string", not the legacy
        # "unknown" placeholder which sinks don't recognize.
        assert '"unknown"' not in code or 'canonical' in code.split('"unknown"', 1)[0][-200:], (
            "_infer_columns_from_row still uses 'unknown' as a column type. "
            "Sinks treat unrecognized types as TEXT — should be 'string' explicitly."
        )

    def test_generated_api_connector_declares_primary_keys(self, builder, api_spec):
        """REST resources must reserve a ``primary_keys`` slot and the
        ``id_field`` plumbing so the orchestrator can route through
        upsert_data when the probe confirms an ID column. Sources
        without ID fields still work — they fall through to the sink's
        synthetic-hash PK.
        """
        result = builder.build(api_spec)
        code = result.code

        assert '"primary_keys":' in code, (
            "Generated resource entries missing primary_keys slot — "
            "synthetic hash PK fallback won't be triggered by the orchestrator."
        )
        assert '"id_field":' in code, (
            "Generated resource entries missing id_field plumbing — "
            "REST template can't auto-detect PKs from the probe response."
        )
        # The probe loop must actually USE id_field to populate primary_keys.
        assert 'r["primary_keys"]' in code, (
            "id_field is declared but discover_schema's probe doesn't set "
            "primary_keys from the inferred column list."
        )

    def test_generated_metadata_is_valid_json(self, builder, api_spec):
        """Test generated metadata is valid JSON"""
        result = builder.build(api_spec)
        
        metadata = json.loads(result.metadata)
        assert metadata["name"] == "Test API"
        assert metadata["connector_type"] == "test-api"
        assert metadata["category"] == "api_saas"
    
    def test_generated_metadata_has_operations(self, builder, api_spec):
        """Test metadata includes operations"""
        result = builder.build(api_spec)
        
        metadata = json.loads(result.metadata)
        assert "operations" in metadata
        assert len(metadata["operations"]) > 0
        
        op_names = [op["name"] for op in metadata["operations"]]
        assert "test_connection" in op_names
        assert "discover_schema" in op_names
    
    def test_build_with_dockerfile(self, builder, api_spec):
        """Test building with Dockerfile generation"""
        result = builder.build(api_spec, include_dockerfile=True)
        
        assert result.dockerfile is not None
        # Base image is intentionally a standard python image for portability
        assert "FROM python:" in result.dockerfile
        # MCP HTTP mode uses port 8000 (health endpoint is /health on 8000)
        assert "EXPOSE 8000" in result.dockerfile
        assert "connector.py" in result.dockerfile

    def test_sanitizes_json_literals_in_python_code(self):
        """
        JSON literals (true/false/null) are valid *identifiers* in Python and pass ast.parse,
        but crash at runtime. Ensure we sanitize them without touching strings/comments.
        """
        code = """
def f():
    # comment with false should remain unchanged
    s = "json false true null"
    return {"ok": true, "bad": false, "none": null}
"""
        out = sanitize_python_json_literals(code)
        assert '"json false true null"' in out  # strings are preserved
        assert "return {\"ok\": True, \"bad\": False, \"none\": None}" in out


# =============================================================================
# VALIDATION TESTS
# =============================================================================

class TestCodeValidation:
    """Test code validation functions"""
    
    def test_validate_valid_code(self, builder, api_spec):
        """Test validation passes for valid code"""
        result = builder.build(api_spec)
        errors, warnings = validate_generated_code(result.code)
        
        assert len(errors) == 0, f"Unexpected errors: {errors}"
    
    def test_validate_invalid_syntax(self):
        """Test validation catches syntax errors"""
        invalid_code = """
class BadCode(BaseMCPConnector):
    def __init__(self:  # Missing closing paren
        pass
"""
        errors, warnings = validate_generated_code(invalid_code)
        assert len(errors) > 0
        assert any("Syntax error" in e for e in errors)

    def test_validate_cloud_storage_stub_import_rejected(self):
        """Cloud storage connectors must not have import_data stubs (AWS S3 bug class)."""
        # Build a minimal CLOUD_STORAGE spec that passes schema validation
        spec = ConnectorSpec(
            name="stub_s3",
            display_name="Stub S3",
            version="1.0.0",
            description="stub",
            category=ConnectorCategory.CLOUD_STORAGE,
            supports_source=False,
            supports_destination=True,
            auth=AuthConfig(type=AuthType.NONE),
            operations=create_core_operations() + [
                OperationConfig(name="read", type=OperationType.SOURCE),
            ],
        )

        # Code returns success but performs no upload/write operations in import_data
        stub_code = """
from base_connector import BaseMCPConnector
class StubS3MCPServer(BaseMCPConnector):
    def __init__(self):
        super().__init__()
    def get_capabilities(self):
        return {}
    def validate_config(self, params):
        return {'success': True}
    def test_connection(self, params):
        return {'success': True}
    def discover_schema(self, params):
        return {'success': True}
    def export(self, params):
        return {'success': True, 'data': []}
    def import_data(self, params):
        return {'success': True}
"""

        errors, warnings = validate_generated_code(stub_code, spec)
        assert len(errors) > 0
        assert any(
            ("Cloud storage connector import_data must include actual upload operations" in e)
            or ("CRITICAL STUB" in e)
            for e in errors
        ), f"Expected stub to be rejected, got errors: {errors}"

    def test_validate_api_saas_destination_import_allowed_when_http_writes_present(self, builder):
        """API/SaaS connectors that support destination must not be rejected as 'no I/O' if they perform HTTP writes."""
        spec = ConnectorSpec(
            name="test_api_dest",
            display_name="Test API Dest",
            version="1.0.0",
            description="API connector that supports destination",
            category=ConnectorCategory.API_SAAS,
            supports_source=True,
            supports_destination=True,
            base_url="https://api.test.com/v1",
            auth=AuthConfig(
                type=AuthType.BEARER,
                header_name="Authorization",
                header_prefix="Bearer",
                env_var="MCP_API_KEY",
            ),
            config_fields=[
                ConfigField(name="api_key", required=True, secret=True, env_var="MCP_API_KEY"),
            ],
            operations=create_api_operations()
            + [
                OperationConfig(
                    name="import_data",
                    type=OperationType.DESTINATION,
                    description="Import data to API resource",
                    parameters=[
                        ParameterDefinition(name="object", type=ParameterType.STRING, required=True),
                        ParameterDefinition(name="data", type=ParameterType.ANY, required=True),
                    ],
                ),
            ],
            resources=[
                ResourceConfig(
                    name="tickets",
                    endpoint="/tickets",
                    supports_list=True,
                    supports_get=True,
                    supports_create=True,
                ),
            ],
        )

        result = builder.build(spec)
        errors, warnings = validate_generated_code(result.code, spec)
        assert len(errors) == 0, f"Unexpected errors: {errors}"
    
    def test_validate_missing_class(self):
        """Test validation catches missing MCPServer class"""
        code = """
def some_function():
    pass
"""
        errors, warnings = validate_generated_code(code)
        assert any("MCPServer class" in e for e in errors)
    
    def test_validate_metadata_valid(self, builder, api_spec):
        """Test metadata validation passes for valid metadata"""
        result = builder.build(api_spec)
        errors, warnings = validate_metadata(result.metadata)
        
        assert len(errors) == 0, f"Unexpected errors: {errors}"
    
    def test_validate_metadata_invalid_json(self):
        """Test metadata validation catches invalid JSON"""
        errors, warnings = validate_metadata("{ invalid json")
        assert len(errors) > 0
        assert any("Invalid JSON" in e for e in errors)


# =============================================================================
# INTEGRATION TESTS
# =============================================================================

class TestFullGeneration:
    """Full generation integration tests"""

    def test_resource_methods_generated(self, builder, api_spec):
        """Test API resource methods are generated"""
        result = builder.build(api_spec)
        
        # Check for resource-specific methods
        assert "def list_contacts" in result.code
        assert "def get_contact" in result.code
        assert "def create_contact" in result.code
    
    def test_auth_configuration(self, builder, api_spec):
        """Test auth configuration is included"""
        result = builder.build(api_spec)
        
        # Check for auth header setup
        assert "Authorization" in result.code
        assert "Bearer" in result.code
        assert "MCP_API_KEY" in result.code


# =============================================================================
# RUN TESTS
# =============================================================================

if __name__ == "__main__":
    pytest.main([__file__, "-v"])

