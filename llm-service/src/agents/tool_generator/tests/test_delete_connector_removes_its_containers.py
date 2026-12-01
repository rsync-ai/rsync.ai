"""Deleting a connector removes its containers first, or deletes nothing.

The delete route used to call ``docker.from_env()`` whatever the mode. With
connector-deployer (DEPLOYER_URL set, prod) tool-generator has no Docker socket, so
that call failed, the failure was logged as a warning, and the files were deleted
anyway: the delete read as done while every container of the connector kept running
the deleted code. The Docker-SDK path had the same hole for a refused removal.

Now:

* deployer mode undeploys, through the deployer, the container name of every
  version on disk (kebab and underscore id variants) plus the legacy stable names;
* any container that cannot be removed fails the delete with a 500 that names it,
  and the files are kept so a retry can finish;
* a Docker daemon that cannot be reached fails the delete the same way.

The deployer is reached for real here, over an ``httpx.MockTransport``.
"""

import asyncio
import json
import sys
import types
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException

from agents.tool_generator.deployment import deployer_client as deployer_client_mod
from agents.tool_generator.deployment.container_names import teardown_names_for_versions

CI = "rsync-ci"


def _import_toolgen_service():
    # service.py wires OpenTelemetry at import time; same fallback as
    # test_stack_prefix_container_names.py for local envs without the OTel stack.
    try:  # pragma: no cover - env-dependent
        import src.utils.telemetry  # noqa: F401
    except Exception:  # pragma: no cover
        def _noop(*args, **kwargs):
            return None

        stub = types.ModuleType("src.utils.telemetry")
        for name in (
            "init_tracer", "instrument_fastapi", "instrument_requests", "setup_logging",
            "bind_log_context", "reset_log_context", "ids_from_carrier",
        ):
            setattr(stub, name, _noop)
        sys.modules["src.utils.telemetry"] = stub
    from agents.tool_generator import service as toolgen_service

    return toolgen_service


@pytest.fixture
def connector(monkeypatch, tmp_path):
    """A generated connector ``my-conn`` with two versions and a stray non-version dir."""
    svc = _import_toolgen_service()
    monkeypatch.setenv("STACK_PREFIX", CI)
    conn_dir = tmp_path / "my-conn"
    for v in ("v1.0.0", "v1.0.1"):
        (conn_dir / "versions" / v).mkdir(parents=True)
    (conn_dir / "versions" / "notes").mkdir()
    (conn_dir / "latest.json").write_text(json.dumps({"current_version": "v1.0.1"}))
    monkeypatch.setattr(
        svc, "_resolve_connector_dir",
        lambda name, include_internal=True: (conn_dir, "my-conn", {"metadata": {}}),
    )
    return svc, conn_dir


def _deployer(monkeypatch, refuse=()):
    """Deployer mode with a recording deployer; names in ``refuse`` get a 409."""
    monkeypatch.setenv("DEPLOYER_URL", "http://connector-deployer:8080")
    monkeypatch.setenv("INTERNAL_SERVICE_SECRET", "unit-test-secret")
    undeployed = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/undeploy", request.url.path
        name = json.loads(request.content)["container_name"]
        undeployed.append(name)
        if name in refuse:
            return httpx.Response(409, json={"error": "protected compose container"})
        return httpx.Response(200, json={"removed": True})

    real = deployer_client_mod.DeployerClient
    monkeypatch.setattr(
        deployer_client_mod, "DeployerClient",
        lambda: real(transport=httpx.MockTransport(handler)),
    )
    return undeployed


def _no_docker_sdk(*_a, **_k):
    raise AssertionError("deployer mode touched the Docker SDK")


EXPECTED = [
    "rsync-ci-my-conn-v1-0-0-mcp", "rsync-ci-my-conn-v1-0-1-mcp",
    "rsync-ci-my_conn-v1-0-0-mcp", "rsync-ci-my_conn-v1-0-1-mcp",
    "rsync-ci-my-conn-mcp", "rsync-ci-my_conn-mcp",
]


def test_deployer_mode_undeploys_every_versions_container_then_deletes(monkeypatch, connector):
    svc, conn_dir = connector
    undeployed = _deployer(monkeypatch)
    monkeypatch.setattr(svc, "_remove_with_the_docker_sdk", _no_docker_sdk)

    out = asyncio.run(svc.delete_connector("my-conn"))

    assert out["success"] is True
    assert undeployed == EXPECTED
    assert not conn_dir.exists()


def test_a_container_the_deployer_cannot_remove_keeps_the_files(monkeypatch, connector):
    svc, conn_dir = connector
    stuck = "rsync-ci-my-conn-v1-0-1-mcp"
    undeployed = _deployer(monkeypatch, refuse={stuck})
    monkeypatch.setattr(svc, "_remove_with_the_docker_sdk", _no_docker_sdk)

    with pytest.raises(HTTPException) as err:
        asyncio.run(svc.delete_connector("my-conn"))

    assert err.value.status_code == 500
    assert stuck in err.value.detail and "kept" in err.value.detail
    assert "protected compose" not in err.value.detail, "the deployer's text reached the caller"
    assert undeployed == EXPECTED, "a refusal stopped the other removals"
    assert (conn_dir / "versions" / "v1.0.1").is_dir(), "the files were deleted under a running container"


def _fake_docker(monkeypatch, containers, *, from_env_error=None):
    class NotFound(Exception):
        pass

    class APIError(Exception):
        pass

    def _get(name):
        raise NotFound(name)

    def _from_env():
        if from_env_error:
            raise from_env_error
        return types.SimpleNamespace(containers=types.SimpleNamespace(
            list=lambda all=True: containers, get=_get))

    fake = types.ModuleType("docker")
    fake.errors = types.SimpleNamespace(NotFound=NotFound, APIError=APIError)
    fake.from_env = _from_env
    monkeypatch.setitem(sys.modules, "docker", fake)
    return fake


def test_a_container_docker_refuses_to_remove_keeps_the_files(monkeypatch, connector):
    svc, conn_dir = connector
    monkeypatch.delenv("DEPLOYER_URL", raising=False)
    fake = None

    class _Stuck:
        name = "rsync-ci-my-conn-v1-0-0-mcp"

        def stop(self, timeout=None):
            pass

        def remove(self, force=False):
            raise fake.errors.APIError("removal of container is already in progress")

    fake = _fake_docker(monkeypatch, [_Stuck()])

    with pytest.raises(HTTPException) as err:
        asyncio.run(svc.delete_connector("my-conn"))

    assert err.value.status_code == 500
    assert "rsync-ci-my-conn-v1-0-0-mcp" in err.value.detail
    assert "in progress" not in err.value.detail
    assert conn_dir.is_dir()


def test_an_unreachable_docker_daemon_keeps_the_files(monkeypatch, connector):
    svc, conn_dir = connector
    monkeypatch.delenv("DEPLOYER_URL", raising=False)
    _fake_docker(monkeypatch, [], from_env_error=RuntimeError("unix:///var/run/docker.sock missing"))

    with pytest.raises(HTTPException) as err:
        asyncio.run(svc.delete_connector("my-conn"))

    assert err.value.status_code == 500
    assert err.value.detail == "Failed to delete connector. See the tool-generator log."
    assert conn_dir.is_dir(), "the files were deleted with no word on the containers"


def test_teardown_names_cover_the_patterns_and_drop_duplicates(monkeypatch):
    monkeypatch.setenv("STACK_PREFIX", CI)

    names = teardown_names_for_versions(["v1.0.0"], "my-conn", "my-conn")

    assert names == [
        "rsync-ci-my-conn-v1-0-0-mcp", "rsync-ci-my_conn-v1-0-0-mcp",
        "rsync-ci-my-conn-mcp", "rsync-ci-my_conn-mcp",
    ]
