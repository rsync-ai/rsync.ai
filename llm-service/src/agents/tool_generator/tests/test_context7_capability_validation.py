import os
import pytest

from agents.tool_generator.schemas.spec import (
    ConnectorSpec,
    ConnectorCategory,
    AuthConfig,
    AuthType,
    ConfigField,
    ResourceConfig,
    create_api_operations,
)

from agents.tool_generator.validation.context7_capabilities import validate_connector_spec_against_context7


@pytest.fixture
def simple_api_spec():
    return ConnectorSpec(
        name="cap_test",
        display_name="Cap Test",
        version="1.0.0",
        description="cap test",
        category=ConnectorCategory.API_SAAS,
        supports_source=True,
        supports_destination=False,
        supports_cdc=False,
        base_url="https://api.example.com",
        auth=AuthConfig(type=AuthType.BEARER, env_var="MCP_API_KEY"),
        config_fields=[ConfigField(name="api_key", required=True, secret=True, env_var="MCP_API_KEY")],
        operations=create_api_operations(),
        resources=[
            ResourceConfig(
                name="items",
                endpoint="/v1/items",
                supports_list=True,
                supports_get=True,
                supports_create=False,
            )
        ],
    )


def test_capability_validation_skips_when_no_ground_truth(simple_api_spec):
    res = validate_connector_spec_against_context7(
        connector_spec=simple_api_spec,
        doc_api_endpoints=[],
        doc_auth_info=None,
        doc_rate_limits={},
    )
    assert res.passed is True
    assert res.error_details.get("skipped") is True


def test_capability_validation_fails_on_endpoint_mismatch(simple_api_spec):
    res = validate_connector_spec_against_context7(
        connector_spec=simple_api_spec,
        # Strict validation only applies when docs are authoritative AND we have enough endpoints.
        # Provide >=10 endpoints (default threshold) so endpoint contradictions fail-closed.
        doc_api_endpoints=[
            {"path": f"/v1/other{i}", "method": "GET", "description": "List other"}
            for i in range(10)
        ],
        doc_auth_info={"type": "bearer", "details": {}},
        doc_rate_limits={},
        authoritativeness_score=0.9,
        authoritativeness_tier="authoritative",
    )
    assert res.passed is False
    assert any("ENDPOINT CONTRADICTION" in e for e in res.errors)
    assert res.error_details["endpoint_mismatches"]


def test_capability_validation_fails_on_method_mismatch(simple_api_spec):
    # Spec claims GET via supports_list, docs only show POST.
    res = validate_connector_spec_against_context7(
        connector_spec=simple_api_spec,
        # Provide >=5 endpoints (default threshold) so method contradictions fail-closed in strict mode.
        doc_api_endpoints=[
            {"path": "/v1/items", "method": "POST", "description": "Create items"},
            {"path": "/v1/other1", "method": "GET", "description": "List other"},
            {"path": "/v1/other2", "method": "GET", "description": "List other"},
            {"path": "/v1/other3", "method": "GET", "description": "List other"},
            {"path": "/v1/other4", "method": "GET", "description": "List other"},
        ],
        doc_auth_info={"type": "bearer", "details": {}},
        doc_rate_limits={},
        authoritativeness_score=0.9,
        authoritativeness_tier="authoritative",
    )
    assert res.passed is False
    assert any("METHOD CONTRADICTION" in e for e in res.errors)


