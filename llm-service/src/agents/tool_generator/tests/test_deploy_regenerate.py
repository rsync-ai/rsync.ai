"""Regression tests for the regenerate → redeploy path.

Bug: regenerating an existing connector wrote fresh code to disk but the deployed
container kept running a stale image, because the fast-path deploy is "start-only"
(`start_container` reuses an already-running container and only builds a *missing*
image). Fix: the regenerate path forces a rebuild + container recreate via the new
`recreate` flag on `start_container`, while the orchestrator's self-heal `/deploy`
path (force_rebuild=False) keeps the safe start-only behavior.

These tests lock in the `recreate` semantics that make the fix work — and the
guarantee that it never tears down compose-managed infrastructure.
"""

import asyncio
from unittest import mock

from docker.errors import NotFound

# src-rooted import convention (conftest puts llm-service/src on the path). We avoid the
# sys.path.insert(tool_generator) used by some sibling tests: it shadows the top-level
# `agents` package that test_deploy_regenerate_integration.py imports from.
from agents.tool_generator.deployment.docker_builder import DockerBuilder


def _make_builder():
    """Construct a DockerBuilder without touching a real Docker daemon."""
    with mock.patch.object(DockerBuilder, "_init_docker_client", return_value=None):
        b = DockerBuilder()
    b.client = mock.MagicMock()
    b._check_docker_available = lambda: True
    # Not compose-managed infra by default — exercise the JIT reuse/recreate branch.
    b._is_protected_compose_container = lambda name: False
    return b


def _running_container(cid="oldcid"):
    c = mock.MagicMock()
    c.status = "running"
    c.id = cid
    return c


def test_start_container_recreate_false_reuses_running_container():
    """Self-heal / default path: a RUNNING container is reused, never torn down."""
    b = _make_builder()
    existing = _running_container()
    b.client.containers.get.return_value = existing

    ok, info = asyncio.run(
        b.start_container(image_name="mcp-x:v1.0.0", container_name="rsync-ai-x-v1-0-0-mcp")
    )

    assert ok is True
    assert info == "oldcid"                       # returned the existing container id
    existing.remove.assert_not_called()           # did NOT tear it down
    b.client.containers.run.assert_not_called()   # did NOT create a new one


def test_start_container_recreate_true_recreates_running_container():
    """Regenerate path: recreate=True tears down the running container and creates a fresh one."""
    b = _make_builder()
    existing = _running_container()
    b.client.containers.get.return_value = existing
    new = mock.MagicMock()
    new.short_id = "newcid"
    b.client.containers.run.return_value = new

    ok, info = asyncio.run(
        b.start_container(
            image_name="mcp-x:v1.0.0",
            container_name="rsync-ai-x-v1-0-0-mcp",
            recreate=True,
        )
    )

    assert ok is True
    assert info == "newcid"                              # ran a fresh container
    existing.remove.assert_called_once_with(force=True)  # tore down the stale one
    # created the new container under the same name (from the freshly built image)
    _, kwargs = b.client.containers.run.call_args
    assert kwargs["name"] == "rsync-ai-x-v1-0-0-mcp"
    assert b.client.containers.run.call_args[0][0] == "mcp-x:v1.0.0"


def test_start_container_recreate_true_never_touches_protected_compose_container():
    """recreate must NEVER tear down compose-managed infra — the early return guards it."""
    b = _make_builder()
    b._is_protected_compose_container = lambda name: True
    existing = _running_container("composecid")
    b.client.containers.get.return_value = existing

    ok, info = asyncio.run(
        b.start_container(
            image_name="mcp-postgresql:v1.0.0",
            container_name="rsync-ai-postgresql-v1-0-0-mcp",
            recreate=True,
        )
    )

    assert ok is True
    assert info == "composecid"                   # reused, not recreated
    existing.remove.assert_not_called()
    b.client.containers.run.assert_not_called()


def test_start_container_missing_protected_compose_container_is_built_on_demand():
    """An ABSENT compose-managed container is deployed, not refused.

    This used to return (False, "... run: docker compose up -d <svc>"). That
    instruction is only executable on a stack that HAS such a service.
    _COMPOSE_MANAGED_CONNECTORS names six connectors, but only
    docker-compose.mcp.yml (dev/cloud) pre-starts all six —
    docker-compose.quickstart.yml, the entire self-host install, pre-starts just
    minio, debezium and kafka-mcp-sink. So postgresql, mysql and aws-s3 were
    refused here and started by nobody on a self-host box: undeployable by
    construction. The bundled demo pins postgresql as its destination, so
    POST /demo/seed 502'd on a stack whose own onboarding advertises the demo.

    The protection's subject is an EXISTING container compose owns and that may
    be serving live CDC; the test above still holds that line. Kept in lockstep
    with connector-deployer/internal/dockerx/dockerx.go Deploy() step (1).
    """
    b = _make_builder()
    b._is_protected_compose_container = lambda name: True
    b.client.containers.get.side_effect = NotFound("no such container")
    new = mock.MagicMock()
    new.short_id = "jitcid"
    b.client.containers.run.return_value = new

    ok, info = asyncio.run(
        b.start_container(
            image_name="mcp-postgresql:v1.0.0",
            container_name="rsync-ai-postgresql-v1-0-0-mcp",
        )
    )

    assert ok is True, f"absent compose-managed container must be built, got: {info}"
    assert info == "jitcid"
    b.client.containers.run.assert_called_once()
    _, kwargs = b.client.containers.run.call_args
    assert kwargs["name"] == "rsync-ai-postgresql-v1-0-0-mcp"
    assert b.client.containers.run.call_args[0][0] == "mcp-postgresql:v1.0.0"
