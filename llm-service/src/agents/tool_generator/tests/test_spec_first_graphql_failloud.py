"""
Spec-first GraphQL fail-loud tests — `_try_spec_first` must never silently
degrade a declared GraphQL endpoint into a REST-shaped stub.

D6 (already fixed) covered inline `graphql_schema` without an endpoint. This
covers the complementary gap: a `graphql_endpoint` is supplied but live
introspection yields no usable contract (auth-gated / rate-limited / unreachable
endpoint). Previously the spec-first path returned None there → the caller fell
through to the agentic REST pipeline → a broken REST/bronze connector for a
GraphQL API. It must FAIL LOUD with an actionable 400 instead.

These tests use the `agents.tool_generator.*` import convention (rootdir=/app/src)
because integration.py transitively imports `from ..schemas`, which is only valid
when `tool_generator` is the package root.

VERSION: 1.0.0
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from agents.tool_generator.agents.integration import (
    _try_spec_first,
    GenerateRequestV1,
)

_BCFS = "agents.tool_generator.agents.discoverer.build_contract_from_spec"


class TestSpecFirstGraphQLFailLoud:
    @pytest.mark.asyncio
    async def test_graphql_endpoint_introspection_failure_fails_loud(self):
        """A declared graphql_endpoint whose introspection yields no contract
        must raise HTTPException(400), NOT return None (→ REST fallthrough)."""
        req = GenerateRequestV1(
            api_name="ghgql",
            graphql_endpoint="https://api.github.com/graphql",
        )
        with patch(_BCFS, new=AsyncMock(return_value=None)):
            with pytest.raises(HTTPException) as exc:
                await _try_spec_first(request=req, canonical_id="ghgql")
        assert exc.value.status_code == 400
        # message must be actionable (mentions a token / introspection JSON)
        assert "token" in str(exc.value.detail).lower()

    @pytest.mark.asyncio
    async def test_non_graphql_request_still_falls_through(self):
        """Guard: a non-GraphQL request with no usable spec must still return
        None (fall through to agentic), NOT fail loud."""
        req = GenerateRequestV1(
            api_name="rest",
            docs_url="https://example.com/docs",
        )
        with patch(_BCFS, new=AsyncMock(return_value=None)):
            result = await _try_spec_first(request=req, canonical_id="rest")
        assert result is None
