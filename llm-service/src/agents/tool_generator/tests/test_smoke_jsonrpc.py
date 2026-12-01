"""
JSON-RPC client helpers for the Tier-2 smoke driver — pure-logic unit tests.

A deployed connector speaks JSON-RPC 2.0 on :8000/mcp. Tool names are prefixed
with the connector_type *verbatim* (e.g. ``petstore_test_connection``,
``countries-gql_export`` — note the literal hyphen), so the driver must DISCOVER
exact names via ``tools/list`` rather than assume an underscore-normalised
prefix. These tests pin the envelope construction + discovery + record
extraction so the network layer can't drift.

    docker exec -w /app/src/agents/tool_generator rsync-ai-tool-generator \
        python -m pytest tests/test_smoke_jsonrpc.py -q

VERSION: 1.0.0
"""

from __future__ import annotations

import os
import sys

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from harness.jsonrpc import (  # noqa: E402
    JsonRpcError,
    build_call_envelope,
    build_list_envelope,
    extract_records,
    find_tool,
    parse_result,
    tool_names,
)


class TestEnvelopes:
    def test_call_envelope_shape(self):
        env = build_call_envelope("petstore_test_connection", config={"k": "v"},
                                  params={"limit": 2}, request_id=7)
        assert env == {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "petstore_test_connection",
                "arguments": {"config": {"k": "v"}, "params": {"limit": 2}},
            },
        }

    def test_call_envelope_defaults_empty_dicts(self):
        env = build_call_envelope("x_export")
        assert env["params"]["arguments"] == {"config": {}, "params": {}}
        assert env["method"] == "tools/call"

    def test_list_envelope_shape(self):
        env = build_list_envelope(request_id=3)
        assert env == {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}}


class TestDiscovery:
    _TOOLS = {"result": {"tools": [
        {"name": "countries-gql_test_connection", "operation_type": "core"},
        {"name": "countries-gql_export", "operation_type": "core"},
        {"name": "countries-gql_continents", "operation_type": "source"},
        {"name": "countries-gql_countries", "operation_type": "source"},
    ]}}

    def test_tool_names_lists_all(self):
        names = tool_names(self._TOOLS)
        assert "countries-gql_export" in names
        assert len(names) == 4

    def test_find_tool_by_suffix_handles_hyphen_prefix(self):
        # The literal-hyphen prefix is exactly why we discover instead of build.
        assert find_tool(self._TOOLS, "test_connection") == "countries-gql_test_connection"
        assert find_tool(self._TOOLS, "export") == "countries-gql_export"

    def test_find_tool_missing_returns_none(self):
        assert find_tool(self._TOOLS, "delete_data") is None

    def test_find_tool_does_not_partial_match_wrong_suffix(self):
        # "connection" must not match "..._test_connection" loosely; suffix is
        # the full trailing tool name after the connector prefix.
        assert find_tool(self._TOOLS, "connection") is None


class TestResultParsing:
    def test_parse_result_returns_result_block(self):
        resp = {"jsonrpc": "2.0", "id": 1, "result": {"success": True}}
        assert parse_result(resp) == {"success": True}

    def test_parse_result_raises_on_jsonrpc_error(self):
        resp = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "no"}}
        with pytest.raises(JsonRpcError):
            parse_result(resp)

    def test_extract_records_prefers_records_key(self):
        # Deployed REST/GraphQL connectors return ExportResult -> "records".
        assert extract_records({"success": True, "records": [{"a": 1}, {"a": 2}]}) == [
            {"a": 1}, {"a": 2},
        ]

    def test_extract_records_falls_back_to_data_then_rows(self):
        assert extract_records({"data": [{"x": 1}]}) == [{"x": 1}]
        assert extract_records({"rows": [{"y": 1}]}) == [{"y": 1}]

    def test_extract_records_empty_when_absent(self):
        assert extract_records({"success": True}) == []
