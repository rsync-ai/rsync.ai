"""A spec operation with no summary or description doesn't fail generation.

The researcher's spec summary took each operation's first description line
with ``.splitlines()[0]``; ``"".splitlines()`` is ``[]``, so one operation
with neither field failed the whole agentic run "list index out of range"
(``KI-GENERATOR-SPEC-SUMMARY-EMPTY-DESCRIPTION``). Bug class: the first line
of text that can be empty. Covers no text, whitespace only, and several lines.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agents.tool_generator.agents import discoverer as disc
from agents.tool_generator.agents.orchestrator import AgentOrchestrator

_SPEC_URL = "https://api.example.com/openapi.json"


def _spec() -> dict:
    ok = {"200": {"description": "ok"}}
    return {
        "openapi": "3.0.0",
        "info": {"title": "Widgets", "version": "1"},
        "servers": [{"url": "https://api.widgets.example.com"}],
        "paths": {
            "/widgets": {"get": {"operationId": "listWidgets", "responses": ok}},
            "/gadgets": {"get": {"operationId": "listGadgets", "description": " \n\t\n ", "responses": ok}},
            "/gizmos": {"get": {"operationId": "listGizmos", "summary": "List gizmos\nSecond line", "responses": ok}},
        },
    }


@pytest.mark.asyncio
async def test_operations_without_a_description_are_summarised(monkeypatch):
    monkeypatch.setattr(disc, "_fetch_spec_body", AsyncMock(return_value=json.dumps(_spec())))
    ctx = SimpleNamespace(docs_url=_SPEC_URL, api_name="widgets", documentation_result=None)
    fake_self = SimpleNamespace(log=lambda msg, level="info", **_: None)
    await AgentOrchestrator._augment_endpoints_from_openapi_url(fake_self, ctx)
    lines = ctx.documentation_result.documentation.splitlines()
    assert "- GET /widgets" in lines
    assert "- GET /gadgets" in lines
    assert "- GET /gizmos — List gizmos" in lines
    assert "Second line" not in ctx.documentation_result.documentation
    assert len(ctx.documentation_result.api_endpoints) == 3
