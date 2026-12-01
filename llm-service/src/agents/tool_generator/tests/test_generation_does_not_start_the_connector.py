"""Generation builds a connector and starts nothing.

An AI agent, or Ask rsync.ai, may now generate a connector
(docs/internal/ask-rsync-and-mcp-roadmap.md § 2.2), so code an agent caused to be
written must not run until a pipeline uses it. The orchestrator's infra preflight
starts it then, through the start-only /v1/deploy.

Every way /v1/generate persists a connector is covered: the agentic pipeline
(DeploymentService.deploy), the fast path and spec-first (_schedule_managed_build,
which asks /v1/deploy for a build only), and the background build itself. The
lifecycle image's (Dockerfile.oss) deterministic route is covered in
tests/test_public_generate_route.py. The api-gateway probes /health before it admits
a run, so the two fields it reads are pinned here too.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from agents.tool_generator import service as toolgen_service
from agents.tool_generator.agents.integration import (
    GenerateRequestV1,
    _schedule_managed_build,
    generate_connector_v1,
)
from agents.tool_generator.deployment import routes as deploy_routes
from agents.tool_generator.deployment.routes import (
    DeployRequestV1,
    _build_and_start_in_background,
    deploy_connector_v1,
)

_INTEGRATION = "agents.tool_generator.agents.integration"


def _fake_deploy_service():
    svc = mock.MagicMock()
    svc.docker_network = "rsync-ai_default"
    svc.docker_builder.build = mock.AsyncMock(
        return_value=mock.MagicMock(success=True, full_image_name="mcp-acme:v1.0.0")
    )
    svc.docker_builder.start_container = mock.AsyncMock(return_value=(True, "cid"))
    return svc


def test_a_deploy_request_starts_by_default():
    """The orchestrator's self-heal and first-use calls omit start; they must still start."""
    assert DeployRequestV1(connector_name="x").start is True


def test_a_build_only_build_starts_nothing():
    svc = _fake_deploy_service()
    asyncio.run(
        _build_and_start_in_background(
            deploy_service=svc,
            connector_id="acme",
            concrete_version="v1.0.0",
            version_dir=Path("/tmp/acme/versions/v1.0.0"),
            container_name="rsync-ai-acme-v1-0-0-mcp",
            net_aliases=None,
            recreate=True,
            start=False,
        )
    )
    svc.docker_builder.build.assert_awaited_once()
    svc.docker_builder.start_container.assert_not_awaited()


def test_the_deploy_route_passes_build_only_to_the_background_build(tmp_path, monkeypatch):
    conn = tmp_path / "public" / "acme"
    (conn / "versions" / "v1.0.0").mkdir(parents=True)
    (conn / "latest.json").write_text(json.dumps({"current_version": "v1.0.0"}))
    monkeypatch.setenv("TOOLS_DIR", str(tmp_path))
    monkeypatch.setenv("RSYNC_MANAGED_CONNECTORS", "true")
    monkeypatch.setattr(deploy_routes, "DeploymentService", mock.MagicMock())
    build = mock.AsyncMock()
    monkeypatch.setattr(deploy_routes, "_build_and_start_in_background", build)

    async def run():
        out = await deploy_connector_v1(
            DeployRequestV1(connector_name="acme", build_if_missing=True, force_rebuild=True, start=False)
        )
        for _ in range(5):
            await asyncio.sleep(0)
        return out

    out = asyncio.run(run())
    assert out["started"] is False and out["building"] is True, out
    build.assert_awaited_once()
    assert build.await_args.kwargs["start"] is False


def test_the_fast_path_asks_deploy_for_a_build_only():
    async def run():
        with mock.patch(f"{_INTEGRATION}.deploy_connector_v1", new_callable=mock.AsyncMock) as mdeploy:
            _schedule_managed_build("acme")
            for _ in range(10):
                await asyncio.sleep(0)
            return mdeploy

    mdeploy = asyncio.run(run())
    assert mdeploy.await_count == 1, "the fast path did not ask for a build"
    req = mdeploy.await_args.args[0]
    assert req.start is False, "the fast path asked /v1/deploy to start the generated connector"


def _agentic_result():
    pr = mock.MagicMock()
    pr.success = True
    pr.status.value = "success"
    pr.iterations = 1
    pr.total_time_ms = 1.0
    pr.stages = []
    pr.error_message = ""
    pr.error_stage = ""
    pr.draft = None
    art = pr.artifacts
    art.spec.connector_type = "acme"
    art.spec.class_name = "AcmeConnector"
    art.code = "class AcmeConnector:\n    pass\n"
    art.metadata_json = "{}"
    art.requirements_txt = ""
    art.dockerfile = "FROM python:3.11-slim\n"
    art.spec.to_metadata_dict.return_value = {}
    art.spec.model_dump.return_value = {}
    art.mock_profile.model_dump.return_value = {}
    wrapper = mock.MagicMock()
    wrapper.output = pr
    return wrapper


@pytest.mark.asyncio
async def test_the_agentic_path_builds_without_starting(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("RSYNC_MANAGED_CONNECTORS", "true")
    req = GenerateRequestV1(api_name="acme", docs_text="GET /widgets returns widgets", save_artifacts=True)
    deployed = SimpleNamespace(success=True, error_message=None, output_path="/tmp/acme", version="v1.0.0")

    with mock.patch(f"{_INTEGRATION}._try_spec_first", new=mock.AsyncMock(return_value=None)), \
         mock.patch(f"{_INTEGRATION}._requires_spec_gate", return_value=False), \
         mock.patch(f"{_INTEGRATION}.AgentOrchestrator") as orch, \
         mock.patch(f"{_INTEGRATION}.DeploymentService") as ds:
        orch.return_value.execute = mock.AsyncMock(return_value=_agentic_result())
        ds.return_value.deploy = mock.AsyncMock(return_value=deployed)
        resp = await generate_connector_v1(req)

    assert resp["success"] is True, resp
    kwargs = ds.return_value.deploy.await_args.kwargs
    assert kwargs["build_docker"] is True, "managed mode should still build the image"
    assert kwargs["start_container"] is False, "the agentic path started the generated connector"


def test_health_reports_what_the_gateway_probes(monkeypatch):
    monkeypatch.delenv("RSYNC_CONNECTOR_CATALOG_SHARED", raising=False)
    body = asyncio.run(toolgen_service.health_check())
    assert body["generate_from_url"] is True
    assert body["catalog_shared"] is True

    monkeypatch.setenv("RSYNC_CONNECTOR_CATALOG_SHARED", "false")
    assert asyncio.run(toolgen_service.health_check())["catalog_shared"] is False
