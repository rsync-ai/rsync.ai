"""Wiring tests for the regenerate → force-rebuild path.

These import the FastAPI-backed integration router module (`agents.tool_generator.
agents.integration`), so they run in CI / inside the tool-generator image where
fastapi is present. The dependency-free `recreate` unit tests that cover the core
behavior live in test_deploy_regenerate.py.

They lock in that:
  * `force_rebuild` defaults False (self-heal /deploy keeps its start-only path), and
  * the regenerate path (`_schedule_managed_build`) always asks for a force rebuild, and
  * a force rebuild that starts the container recreates it (recreate threads through
    to `start_container`).

Generation's rebuild is build only (start=False): test_generation_does_not_start_the_connector.py.
"""

import asyncio
from pathlib import Path
from unittest import mock

# Canonical import layout for tool_generator tests; conftest puts llm-service/src on the path.
# DeployRequestV1 + _build_and_start_in_background live in the LLM-free deployment.routes
# module (relocated from integration.py); _schedule_managed_build stays in integration.py.
from agents.tool_generator.deployment.routes import (
    DeployRequestV1,
    _build_and_start_in_background,
)
from agents.tool_generator.agents.integration import _schedule_managed_build

# _schedule_managed_build calls deploy_connector_v1, which is imported INTO the integration
# module's namespace from deployment.routes — so we patch it on the integration module.
_MOD = "agents.tool_generator.agents.integration"


def test_deploy_request_force_rebuild_defaults_false():
    # Orchestrator self-heal /deploy callers omit force_rebuild → keep start-only behavior.
    assert DeployRequestV1(connector_name="x").force_rebuild is False
    assert DeployRequestV1(connector_name="x", force_rebuild=True).force_rebuild is True


def test_build_and_start_forwards_recreate_to_start_container():
    """The background build helper must pass `recreate` through to start_container so a
    freshly built image replaces the running (stale) container."""
    deploy_service = mock.MagicMock()
    deploy_service.docker_network = "rsync-ai_default"
    deploy_service.docker_builder.build = mock.AsyncMock(
        return_value=mock.MagicMock(success=True, full_image_name="mcp-x:v1.0.0")
    )
    deploy_service.docker_builder.start_container = mock.AsyncMock(return_value=(True, "cid"))

    asyncio.run(
        _build_and_start_in_background(
            deploy_service=deploy_service,
            connector_id="x",
            concrete_version="v1.0.0",
            version_dir=Path("/tmp/x/versions/v1.0.0"),
            container_name="rsync-ai-x-v1-0-0-mcp",
            net_aliases=None,
            recreate=True,
        )
    )

    deploy_service.docker_builder.build.assert_awaited_once()  # always rebuilds the image
    _, kwargs = deploy_service.docker_builder.start_container.call_args
    assert kwargs.get("recreate") is True


def test_schedule_managed_build_forces_rebuild():
    """A (re)generation must request force_rebuild so an existing (stale) image is rebuilt
    rather than reused by the start-only fast path."""

    async def run():
        with mock.patch(f"{_MOD}.deploy_connector_v1", new_callable=mock.AsyncMock) as mdeploy:
            _schedule_managed_build("x")
            # _schedule_managed_build fires a detached task — let it run.
            for _ in range(10):
                await asyncio.sleep(0)
            return mdeploy

    mdeploy = asyncio.run(run())
    assert mdeploy.await_count == 1, "regenerate did not call deploy_connector_v1"
    req = mdeploy.await_args.args[0]
    assert req.force_rebuild is True
    assert req.build_if_missing is True
