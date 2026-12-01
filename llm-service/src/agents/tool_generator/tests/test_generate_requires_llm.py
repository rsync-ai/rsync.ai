"""
Connector generation without an LLM set up.

The spec-first path and the spec-required gate are deterministic and still run.
Only the agentic pipeline reads docs with a model, so it answers
503 llm_not_configured before the orchestrator is built instead of sending the
docs to an Ollama nobody started.

Group B convention (rootdir=/app/src) because integration.py transitively imports
`from ..schemas`.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from agents.tool_generator.agents.integration import (
    generate_connector_v1,
    GenerateRequestV1,
)
from src.utils.llm_gate import LLMNotConfigured

_MOD = "agents.tool_generator.agents.integration"

_LLM_ENV = (
    "LLM_PROVIDER",
    "OPENAI_API_KEY",
    "AZURE_OPENAI_API_KEY",
    "AZURE_OPENAI_ENDPOINT",
    "GROQ_API_KEY",
    "USE_MOCK_LLM",
)


@pytest.fixture(autouse=True)
def no_llm(monkeypatch):
    for var in _LLM_ENV:
        monkeypatch.delenv(var, raising=False)


def _request() -> GenerateRequestV1:
    return GenerateRequestV1(api_name="mockwidgets", docs_text="GET /widgets returns a list")


@pytest.mark.asyncio
async def test_agentic_generation_says_set_up_an_llm_first():
    with patch(f"{_MOD}._try_spec_first", new=AsyncMock(return_value=None)), \
         patch(f"{_MOD}._requires_spec_gate", return_value=False), \
         patch(f"{_MOD}.AgentOrchestrator") as MockOrch:
        with pytest.raises(LLMNotConfigured) as exc:
            await generate_connector_v1(_request())

    assert exc.value.status_code == 503
    assert exc.value.detail["error"] == "llm_not_configured"
    MockOrch.assert_not_called()


@pytest.mark.asyncio
async def test_spec_first_still_runs_without_an_llm():
    """The deterministic path answers before the gate is reached."""
    spec_first = {"success": True, "connector_type": "mockwidgets"}
    with patch(f"{_MOD}._try_spec_first", new=AsyncMock(return_value=spec_first)), \
         patch(f"{_MOD}.AgentOrchestrator") as MockOrch:
        resp = await generate_connector_v1(_request())

    assert resp == spec_first
    MockOrch.assert_not_called()


@pytest.mark.asyncio
async def test_orchestrator_runs_once_an_llm_is_set_up(monkeypatch):
    """Control: with an LLM chosen, the same request reaches the orchestrator."""
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    with patch(f"{_MOD}._try_spec_first", new=AsyncMock(return_value=None)), \
         patch(f"{_MOD}._requires_spec_gate", return_value=False), \
         patch(f"{_MOD}.AgentOrchestrator") as MockOrch:
        MockOrch.return_value.execute = AsyncMock(side_effect=RuntimeError("stop here"))
        with pytest.raises(RuntimeError, match="stop here"):
            await generate_connector_v1(_request())

    MockOrch.assert_called_once()
