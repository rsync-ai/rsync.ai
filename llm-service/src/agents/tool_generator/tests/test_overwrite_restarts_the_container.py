"""An overwrite reaches the pipelines pinned to the version (generator-trust P4a).

The orchestrator reuses a running connector container as it is, so rewriting
versions/<v>/ on disk changes nothing a pipeline runs until that container is
gone. After a successful overwrite in managed mode, /v1/generate removes the
version's container, then schedules the build; the next run's preflight starts
the new code (the deployer rebuilds because the files changed). A container that
cannot be removed is reported to the user by name, never silently ignored.

Only the deterministic paths (spec-first, discovery session) can overwrite; the
AI pipeline always writes a new version, so an overwrite that reaches it is
refused instead of being saved as something else.

The removal primitive treats "not there" as success and anything else as a
failure, in both the deployer and the Docker-SDK mode.
"""

from __future__ import annotations

import asyncio
from unittest import mock

import pytest

from agents.tool_generator.agents.integration import (
    GenerateRequestV1,
    generate_connector_v1,
)
from agents.tool_generator.deployment import docker_builder as db_mod
from agents.tool_generator.deployment.container_names import versioned_container_name
from agents.tool_generator.deployment.deployer_client import DeployerError
from agents.tool_generator.deployment.docker_builder import ContainerRemovalError, DockerBuilder

_INTEGRATION = "agents.tool_generator.agents.integration"
_FAST_PATH = "agents.tool_generator.agents.session_fast_path.try_session_fast_path"


def _saved(*, overwritten: bool) -> dict:
    return {
        "success": True,
        "status": "completed",
        "connector_name": "acme",
        "version": "v1.0.0",
        "overwritten": overwritten,
    }


def _run(request, *, overwritten=True, remove=None):
    """generate_connector_v1 through the session fast path, recording the order of
    container removal and build scheduling."""
    calls: list = []

    class _Builder:
        async def remove_container_if_present(self, name):
            calls.append(("remove", name))
            if remove is not None:
                remove(name)

    fast_path = mock.AsyncMock(return_value=_saved(overwritten=overwritten))

    async def go():
        with mock.patch(_FAST_PATH, new=fast_path), \
             mock.patch.object(db_mod, "DockerBuilder", _Builder), \
             mock.patch(f"{_INTEGRATION}._schedule_managed_build",
                        side_effect=lambda cid: calls.append(("build", cid))):
            return await generate_connector_v1(request)

    resp = asyncio.run(go())
    assert fast_path.await_args.kwargs["overwrite"] is request.overwrite, "the flag did not reach the writer"
    return resp, calls


@pytest.fixture
def managed(monkeypatch):
    monkeypatch.setenv("RSYNC_MANAGED_CONNECTORS", "true")


def _overwrite_request(**kw) -> GenerateRequestV1:
    return GenerateRequestV1(api_name="acme", session_id="sess-1", save_artifacts=True, overwrite=True, **kw)


def test_an_overwrite_removes_the_versions_container_before_the_build(managed):
    resp, calls = _run(_overwrite_request())

    assert resp["success"] is True, resp
    assert resp["overwritten"] is True
    assert resp["restart_error"] is None
    assert calls == [("remove", versioned_container_name("acme", "v1.0.0")), ("build", "acme")]


def test_a_new_version_leaves_the_running_containers_alone(managed):
    resp, calls = _run(_overwrite_request(), overwritten=False)

    assert resp["success"] is True, resp
    assert calls == [("build", "acme")], "a write that overwrote nothing removed a container"


def test_a_container_that_cannot_be_removed_is_reported_by_name(managed):
    name = versioned_container_name("acme", "v1.0.0")

    def _refuse(n):
        raise ContainerRemovalError(n, RuntimeError("/var/run/docker.sock: permission denied"))

    resp, calls = _run(_overwrite_request(), remove=_refuse)

    assert resp["success"] is True, "the overwrite was saved; only the restart failed"
    assert name in resp["restart_error"], resp["restart_error"]
    assert "old code" in resp["restart_error"]
    assert "docker.sock" not in resp["restart_error"], "a host path reached the browser"
    assert calls[-1] == ("build", "acme"), "the build was not scheduled after a failed removal"


def test_an_overwrite_on_the_ai_path_is_refused(managed, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    req = GenerateRequestV1(api_name="acme", docs_text="GET /widgets", save_artifacts=True, overwrite=True)

    with mock.patch(f"{_INTEGRATION}._try_spec_first", new=mock.AsyncMock(return_value=None)), \
         mock.patch(f"{_INTEGRATION}.AgentOrchestrator") as orch, \
         mock.patch(f"{_INTEGRATION}.DeploymentService") as ds:
        resp = asyncio.run(generate_connector_v1(req))

    assert resp["success"] is False, resp
    assert resp["error_stage"] == "overwrite", resp
    assert "new version" in resp["error_message"]
    orch.assert_not_called()
    ds.assert_not_called()


# ── DockerBuilder.remove_container_if_present ────────────────────────────────


def _deployer_builder(monkeypatch, undeploy):
    monkeypatch.setenv("DEPLOYER_URL", "http://connector-deployer:8085")
    b = DockerBuilder()
    b._deployer = mock.MagicMock()
    b._deployer.undeploy.side_effect = undeploy
    return b


def test_deployer_mode_undeploys_the_container(monkeypatch):
    b = _deployer_builder(monkeypatch, lambda name: {"ok": True})
    asyncio.run(b.remove_container_if_present("rsync-ai-acme-v1-0-0-mcp"))
    b._deployer.undeploy.assert_called_once_with("rsync-ai-acme-v1-0-0-mcp")


def test_deployer_mode_raises_when_the_deployer_refuses(monkeypatch):
    def _refuse(name):
        raise DeployerError("deployer POST /v1/undeploy returned 409: protected", status_code=409)

    b = _deployer_builder(monkeypatch, _refuse)
    with pytest.raises(ContainerRemovalError) as err:
        asyncio.run(b.remove_container_if_present("rsync-ai-acme-v1-0-0-mcp"))
    assert "rsync-ai-acme-v1-0-0-mcp" in str(err.value)


def _sdk_builder(monkeypatch, client):
    monkeypatch.delenv("DEPLOYER_URL", raising=False)
    monkeypatch.setattr(DockerBuilder, "_init_docker_client", lambda self: False)
    b = DockerBuilder()
    b.client = client
    return b


def test_sdk_mode_a_missing_container_is_success(monkeypatch):
    docker = pytest.importorskip("docker")
    client = mock.MagicMock()
    client.containers.get.side_effect = docker.errors.NotFound("no such container")
    asyncio.run(_sdk_builder(monkeypatch, client).remove_container_if_present("c"))


def test_sdk_mode_stops_and_removes_a_running_container(monkeypatch):
    client = mock.MagicMock()
    container = client.containers.get.return_value
    asyncio.run(_sdk_builder(monkeypatch, client).remove_container_if_present("c"))
    container.remove.assert_called_once_with(force=True)


def test_sdk_mode_raises_when_the_daemon_will_not_remove_it(monkeypatch):
    docker = pytest.importorskip("docker")
    client = mock.MagicMock()
    client.containers.get.return_value.remove.side_effect = docker.errors.APIError("conflict")
    with pytest.raises(ContainerRemovalError):
        asyncio.run(_sdk_builder(monkeypatch, client).remove_container_if_present("c"))


def test_sdk_mode_without_a_docker_client_raises(monkeypatch):
    with pytest.raises(ContainerRemovalError):
        asyncio.run(_sdk_builder(monkeypatch, None).remove_container_if_present("c"))
