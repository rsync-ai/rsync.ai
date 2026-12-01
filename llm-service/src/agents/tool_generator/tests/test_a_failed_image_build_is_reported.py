"""A connector image that fails to build is reported, not retried forever.

Under the connector-deployer (DEPLOYER_URL set, as the prod compose sets it) one
deployer /v1/deploy call builds a missing image and starts the container, blocking
for as long as the build takes (up to the deployer's 900s). The orchestrator gives
this route 15s (server_manager.go deployCallTimeout), so it gave up mid-build and
read the timeout as "still deploying": the user was told the connector "is still
being set up", every retry started the same build again, and a build that failed
was only logged. The connector could never be used and nobody was told why.

The class is "a failure the caller is never told about, so it is retried as if it
were progress". Here: one deployer call per connector version, a request answers
``building`` instead of outliving the caller, a build failure is answered with the
end of the build log until the connector's files change, and the deployer's error
keeps its end (the build output) rather than its first 300 characters.
"""

from __future__ import annotations

import asyncio
import json
from unittest import mock

import httpx
import pytest

from agents.tool_generator.deployment import routes as deploy_routes
from agents.tool_generator.deployment.deployer_client import DeployerClient
from agents.tool_generator.deployment.routes import DeployRequestV1, deploy_connector_v1

BUILD_LOG = "\n".join(
    [f"#{i} [stage] step {i} ok" for i in range(1, 60)]
    + ["#61 ERROR: process \"/bin/sh -c pip install -r requirements.txt\" did not complete successfully: exit code: 1",
       "ERROR: Could not find a version that satisfies the requirement acme-sdk==9.9.9"]
)
DEPLOYER_BUILD_FAILURE = (
    "deployer deploy failed for rsync-ai-acme-v1-0-0-mcp: deployer POST /v1/deploy returned 500: "
    "docker build (shared context) failed: " + BUILD_LOG[-1500:]
)


@pytest.fixture
def connector(tmp_path, monkeypatch):
    conn = tmp_path / "public" / "acme"
    vdir = conn / "versions" / "v1.0.0"
    vdir.mkdir(parents=True)
    (vdir / "connector.py").write_text("print('acme')\n")
    (conn / "latest.json").write_text(json.dumps({"current_version": "v1.0.0"}))
    monkeypatch.setenv("TOOLS_DIR", str(tmp_path))
    monkeypatch.setenv("RSYNC_MANAGED_CONNECTORS", "true")
    # raising=False: the red run on the base, which has none of these, fails on
    # behaviour rather than on a missing name.
    monkeypatch.setattr(deploy_routes, "_DEPLOY_ANSWER_WITHIN_S", 0.05, raising=False)
    monkeypatch.setattr(deploy_routes, "_DEPLOYER_TASKS", {}, raising=False)
    monkeypatch.setattr(deploy_routes, "_BUILD_FAILURES", {}, raising=False)
    return vdir


def _deployer_mode(monkeypatch, start_container):
    svc = mock.MagicMock()
    svc.docker_network = "rsync-ai-mcp"
    svc.docker_builder.use_deployer = True
    svc.docker_builder.start_container = start_container
    monkeypatch.setattr(deploy_routes, "DeploymentService", mock.MagicMock(return_value=svc))
    return svc


def _deploy():
    return deploy_connector_v1(DeployRequestV1(connector_name="acme", build_if_missing=True))


def test_a_slow_build_answers_building_and_the_retry_joins_it(connector, monkeypatch):
    release = asyncio.Event()

    async def slow_build(**_):
        await release.wait()
        return True, "cid"

    start = mock.AsyncMock(side_effect=slow_build)
    _deployer_mode(monkeypatch, start)

    async def run():
        # wait_for: a route that blocks on the build never answers at all.
        first = await asyncio.wait_for(_deploy(), 2)
        second = await asyncio.wait_for(_deploy(), 2)
        release.set()
        await asyncio.sleep(0)
        return first, second

    first, second = asyncio.run(run())
    assert first["success"] is True and first["building"] is True, first
    assert second["building"] is True, second
    assert start.await_count == 1, "a retry started a second build of the same connector version"


def test_a_failed_build_is_answered_with_the_end_of_the_build_log(connector, monkeypatch):
    start = mock.AsyncMock(return_value=(False, DEPLOYER_BUILD_FAILURE))
    _deployer_mode(monkeypatch, start)

    async def run():
        return await _deploy(), await _deploy()

    first, again = asyncio.run(run())
    for out in (first, again):
        assert out["success"] is False, out
        assert out["error_stage"] == "build", out
        assert out["building"] is False, out
        assert out["error_message"].startswith("connector image failed to build"), out["error_message"]
        assert "acme-sdk==9.9.9" in out["error_message"], "the end of the build log was lost"
    assert start.await_count == 1, "a build known to fail was started again for unchanged files"


def test_a_failed_build_is_retried_once_the_connector_files_change(connector, monkeypatch):
    start = mock.AsyncMock(return_value=(False, DEPLOYER_BUILD_FAILURE))
    _deployer_mode(monkeypatch, start)

    async def run():
        await _deploy()
        (connector / "requirements.txt").write_text("acme-sdk==1.0.0\n")
        return await _deploy()

    out = asyncio.run(run())
    assert start.await_count == 2, "a changed connector was refused on an old build failure"
    assert out["error_stage"] == "build", out


def test_a_failure_that_is_not_the_build_is_not_remembered(connector, monkeypatch):
    # Control: only the build's own failure is deterministic for unchanged files.
    start = mock.AsyncMock(return_value=(False, "deployer deploy failed for x: deployer POST /v1/deploy returned 503: daemon down"))
    _deployer_mode(monkeypatch, start)

    async def run():
        return await _deploy(), await _deploy()

    first, again = asyncio.run(run())
    assert first["success"] is False and first.get("error_stage") is None, first
    assert start.await_count == 2


def test_the_deployer_error_keeps_the_end_of_a_long_build_log():
    body = {"ok": False, "error": "docker build (shared context) failed: " + BUILD_LOG[-1500:]}
    resp = httpx.Response(500, json=body)
    detail = DeployerClient._error_detail(resp)
    assert detail.startswith("docker build (shared context) failed:"), detail
    assert detail.endswith("acme-sdk==9.9.9"), "the deployer error lost the end of the build log"
