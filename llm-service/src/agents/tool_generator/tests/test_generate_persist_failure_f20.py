"""F-20-followup — an artifact-persistence failure in /v1/generate must surface
through the GenerateResponseV1 body (success:false + populated error_message),
NOT as a bare HTTPException(500).

Before the fix, the save/deploy step in ``generate_connector_v1`` raised
``HTTPException(500, ...)`` on any persistence error. FastAPI renders that as
``{"detail": "..."}`` — a shape the wizard does not read — so the connector
wizard saw ``success:false, error:null`` and the user could not tell what broke.
The fix mirrors the generation-failure contract already used a few lines above:
flag the response failed, thread ``str(e)`` into ``error_message``, and return
the model.

Group B convention (rootdir=/app/src) — same as test_spec_required_gate.py —
because integration.py transitively imports ``from ..schemas``.

VERSION: 1.0.0
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agents.tool_generator.agents.integration import (
    generate_connector_v1,
    GenerateRequestV1,
)

_MOD = "agents.tool_generator.agents.integration"


@pytest.fixture(autouse=True)
def _llm_set_up(monkeypatch):
    # The agentic path refuses to start without an LLM; these tests mock the
    # orchestrator, so declare a local one to reach the persist step.
    monkeypatch.setenv("LLM_PROVIDER", "ollama")


def _fake_pipeline_result() -> MagicMock:
    """A successful agentic pipeline that produced real artifacts — so control
    reaches the save/deploy block (integration.py:679) where persistence fails.

    Only the attributes the endpoint actually reads before that block are given
    concrete (Pydantic-valid) values; the rest stay MagicMock."""
    pr = MagicMock()
    pr.success = True                    # generation itself succeeded
    pr.status.value = "success"          # response.status is typed `str`
    pr.iterations = 1
    pr.total_time_ms = 1.0
    pr.stages = []
    pr.error_message = ""                # `... or None` -> None (Optional[str])
    pr.error_stage = ""
    pr.draft = None

    art = pr.artifacts
    art.spec.connector_type = "mockwidgetsgql"
    art.spec.class_name = "MockWidgetsGqlConnector"
    art.code = "class MockWidgetsGqlConnector:\n    pass\n"
    art.metadata_json = "{}"
    art.requirements_txt = ""
    art.dockerfile = "FROM python:3.11-slim\n"
    art.spec.to_metadata_dict.return_value = {}
    art.spec.model_dump.return_value = {}          # -> spec_json via json.dumps
    art.mock_profile.model_dump.return_value = {}  # -> mock_profile_json
    return pr


@pytest.mark.asyncio
async def test_persist_failure_returns_body_not_500():
    """DeploymentService reports a save failure -> the endpoint returns a
    GenerateResponseV1 dict carrying the reason, and does NOT raise."""
    req = GenerateRequestV1(
        api_name="mockwidgetsgql",
        docs_text="GET /widgets returns a list of widgets",  # satisfies spec gate
        save_artifacts=True,
    )

    result_wrapper = MagicMock()
    result_wrapper.output = _fake_pipeline_result()

    deploy_result = SimpleNamespace(
        success=False,
        error_message="simulated persistence failure: disk full",
        output_path=None,
        version=None,
    )

    with patch(f"{_MOD}._try_spec_first", new=AsyncMock(return_value=None)), \
         patch(f"{_MOD}._requires_spec_gate", return_value=False), \
         patch(f"{_MOD}.AgentOrchestrator") as MockOrch, \
         patch(f"{_MOD}.DeploymentService") as MockDS:
        MockOrch.return_value.execute = AsyncMock(return_value=result_wrapper)
        MockDS.return_value.deploy = AsyncMock(return_value=deploy_result)

        resp = await generate_connector_v1(req)

    # It must be the response BODY (a dict), not an exception.
    assert isinstance(resp, dict)
    assert resp["success"] is False
    assert resp["status"] == "failed"
    assert resp["error_stage"] == "artifact_persistence"
    # The concrete reason is threaded through — this is the whole point of F-20:
    # the wizard reads error_message off the model and must see WHY it failed.
    assert resp["error_message"] and "disk full" in resp["error_message"]


@pytest.mark.asyncio
async def test_persist_exception_message_is_threaded():
    """Any exception raised inside the save block (not just a failed
    deploy_result) is threaded into error_message rather than swallowed."""
    req = GenerateRequestV1(
        api_name="mockwidgetsgql2",
        docs_text="GET /widgets returns a list",
        save_artifacts=True,
    )

    result_wrapper = MagicMock()
    result_wrapper.output = _fake_pipeline_result()

    with patch(f"{_MOD}._try_spec_first", new=AsyncMock(return_value=None)), \
         patch(f"{_MOD}._requires_spec_gate", return_value=False), \
         patch(f"{_MOD}.AgentOrchestrator") as MockOrch, \
         patch(f"{_MOD}.DeploymentService") as MockDS:
        MockOrch.return_value.execute = AsyncMock(return_value=result_wrapper)
        MockDS.return_value.deploy = AsyncMock(
            side_effect=RuntimeError("boom: versioned write blew up")
        )

        resp = await generate_connector_v1(req)

    assert isinstance(resp, dict)
    assert resp["success"] is False
    assert resp["error_stage"] == "artifact_persistence"
    assert "boom" in (resp["error_message"] or "")


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
