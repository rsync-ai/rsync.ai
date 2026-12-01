"""
B2 spec-required gate — refuse to generate a connector from description prose
alone. When there is no machine-readable contract (no OpenAPI/GraphQL spec, none
discoverable), no docs to learn from, and the connector is not a curated/learned
vendor preset, the only remaining path is LLM synthesis from the description,
which ships hallucinated resources (the metabase '/will','/table;' failure). The
generator must fail loud with an actionable 'spec required' error instead.

Group B convention (rootdir=/app/src) because integration.py transitively imports
`from ..schemas`.

VERSION: 1.0.0
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from agents.tool_generator.agents.integration import (
    _requires_spec_gate,
    generate_connector_v1,
    GenerateRequestV1,
)


class TestSpecRequiredGate:
    def test_gate_fires_for_bare_request(self):
        req = GenerateRequestV1(api_name="totallyunknownvendor12345", description="an api")
        assert _requires_spec_gate(req, "totallyunknownvendor12345") is True

    def test_gate_skips_when_docs_url_provided(self):
        req = GenerateRequestV1(api_name="x", docs_url="https://example.com/docs")
        assert _requires_spec_gate(req, "x") is False

    def test_gate_skips_when_docs_text_provided(self):
        req = GenerateRequestV1(api_name="x", docs_text="GET /things returns a list")
        assert _requires_spec_gate(req, "x") is False

    @pytest.mark.asyncio
    async def test_endpoint_refuses_bare_request_with_422(self):
        req = GenerateRequestV1(
            api_name="totallyunknownvendor98765",
            description="some analytics api",
        )
        with pytest.raises(HTTPException) as exc:
            await generate_connector_v1(req)
        assert exc.value.status_code == 422
        assert "spec" in str(exc.value.detail).lower()
