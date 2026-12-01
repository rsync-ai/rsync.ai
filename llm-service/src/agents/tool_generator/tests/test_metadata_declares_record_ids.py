"""
A generated connector's metadata.json says ``record_ids`` exactly when its
``get_capabilities`` does (KI-API-DEST-CDC-WRITES-BY-SOURCE-ID).

A REST API destination addresses each record by the id the API gave it, which
only the batch lane's key map knows (kafka-mcp-sink api_dest_rows.go). A CDC
pipeline into one would write each change by the source row's own ``id``, so
the gateway refuses to create it (preflight_pipeline.go). The gateway cannot
call the connector, so it reads this flag from metadata.json; the orchestrator
asks ``get_capabilities`` at run start. The two must agree, for every template.

    cd llm-service/src/agents/tool_generator && python -m pytest tests/test_metadata_declares_record_ids.py -q
"""

from __future__ import annotations

import json
import re

import pytest

from agents.tool_generator.generator.builder import ConnectorBuilder, generate_metadata
from agents.tool_generator.schemas.spec import (
    AuthConfig,
    AuthType,
    ConfigField,
    ConnectorCategory,
    ConnectorSpec,
    OperationConfig,
    OperationType,
    ParameterDefinition,
    ParameterType,
    Protocol,
    ResourceConfig,
    create_api_operations,
    create_database_operations,
)

# The get_capabilities entry connector.py.j2 emits; the template mentions
# record_ids elsewhere only as params.get('record_ids').
_CAPS_RECORD_IDS = re.compile(r'^\s*"record_ids": True,\s*$', re.M)


def _api(name: str, destination: bool, protocol: Protocol = Protocol.REST) -> ConnectorSpec:
    operations = create_api_operations()
    if destination:
        operations.append(OperationConfig(
            name="import_data",
            type=OperationType.DESTINATION,
            description="Write records to an API resource",
            parameters=[
                ParameterDefinition(name="table", type=ParameterType.STRING, required=True),
                ParameterDefinition(name="data", type=ParameterType.ARRAY, required=True),
            ],
        ))
    return ConnectorSpec(
        name=name,
        display_name=name.replace("_", " ").title(),
        version="1.0.0",
        category=ConnectorCategory.API_SAAS,
        protocol=protocol,
        supports_source=True,
        supports_destination=destination,
        base_url="https://api.example.com/v1",
        auth=AuthConfig(type=AuthType.BEARER, header_name="Authorization", header_prefix="Bearer",
                        env_var="MCP_API_KEY"),
        config_fields=[ConfigField(name="api_key", required=True, secret=True, env_var="MCP_API_KEY")],
        operations=operations,
        resources=[ResourceConfig(name="tasks", endpoint="/tasks", supports_list=True,
                                  supports_get=True, supports_create=True, supports_update=True)],
    )


def _database() -> ConnectorSpec:
    return ConnectorSpec(
        name="test_db",
        display_name="Test Database",
        version="1.0.0",
        category=ConnectorCategory.RELATIONAL_DB,
        supports_source=True,
        supports_destination=True,
        auth=AuthConfig(type=AuthType.BASIC, username_env="MCP_DB_USER", password_env="MCP_DB_PASSWORD"),
        config_fields=[ConfigField(name="host", required=True, env_var="MCP_HOST")],
        operations=create_database_operations(),
    )


SPECS = {
    "REST API destination": (_api("rest_dest", True), True),
    "REST API source only": (_api("rest_source", False), False),
    "GraphQL API destination": (_api("gql_dest", True, Protocol.GRAPHQL), False),
    "database destination": (_database(), False),
}


@pytest.mark.parametrize("label", list(SPECS))
def test_metadata_says_record_ids_exactly_when_get_capabilities_does(label):
    spec, want = SPECS[label]
    built = ConnectorBuilder().build(spec, include_dockerfile=False)
    meta = json.loads(built.metadata)
    in_caps = bool(_CAPS_RECORD_IDS.search(built.code))
    assert in_caps == want, f"{label}: get_capabilities record_ids = {in_caps}, want {want}"
    assert meta.get("record_ids", False) is want, f"{label}: metadata record_ids = {meta.get('record_ids')}, want {want}"


def test_the_standalone_metadata_render_agrees():
    """generate_metadata renders metadata.json without the builder's run."""
    assert json.loads(generate_metadata(_api("rest_dest", True))).get("record_ids") is True
    assert "record_ids" not in json.loads(generate_metadata(_api("gql_dest", True, Protocol.GRAPHQL)))
