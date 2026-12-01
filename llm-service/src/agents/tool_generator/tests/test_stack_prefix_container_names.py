"""tool-generator names, finds and tears down MCP containers with STACK_PREFIX.

KI-MCP-REDEPLOY-IGNORES-STACK-PREFIX-AND-FAILED-DEPLOY-READS-AS-SUCCESS: the orchestrator
looks for ``<STACK_PREFIX>-<id>-vX-Y-Z-mcp`` but tool-generator hard-coded ``rsync-ai-``.
On the isolated CI stack (STACK_PREFIX=rsync-ci), which shares the Docker host with the
default stack, a stopped connector could never be redeployed, and undeploy/delete aimed
at the DEFAULT stack's containers. The unversioned ``rsync-ai-<id>-mcp`` network alias
stays literal on purpose: kafka-mcp-sink resolves it without reading STACK_PREFIX.
"""

import asyncio
import json
import re
import sys
import types
from pathlib import Path
from unittest import mock

import pytest

from agents.tool_generator.deployment import routes as deploy_routes
from agents.tool_generator.deployment.docker_builder import DockerBuilder
from agents.tool_generator.deployment.routes import DeployRequestV1, deploy_connector_v1
from agents.tool_generator.deployment.service import DeploymentService

CI = "rsync-ci"
_TG_DIR = Path(__file__).resolve().parents[1]


def _write_versioned_connector(tools: Path, connector_id: str, version: str = "v1.0.0") -> None:
    root = tools / "public" / "database" / connector_id
    (root / "versions" / version).mkdir(parents=True)
    (root / "latest.json").write_text(json.dumps({"current_version": version}))


def _make_builder() -> DockerBuilder:
    with mock.patch.object(DockerBuilder, "_init_docker_client", return_value=None):
        return DockerBuilder()


# ── parsing ──────────────────────────────────────────────────────────────────────


def test_parse_container_name_follows_stack_prefix(monkeypatch):
    monkeypatch.setenv("STACK_PREFIX", CI)
    assert DockerBuilder._parse_container_name("rsync-ci-postgresql-v1-0-0-mcp") == ("postgresql", "1-0-0")
    # The default stack's container on the same Docker host is not this stack's.
    assert DockerBuilder._parse_container_name("rsync-ai-postgresql-v1-0-0-mcp") is None


@pytest.mark.parametrize("value", [None, "", "   "])
def test_parse_container_name_defaults_to_rsync_ai(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("STACK_PREFIX", raising=False)
    else:
        monkeypatch.setenv("STACK_PREFIX", value)
    assert DockerBuilder._parse_container_name("rsync-ai-postgresql-v1-0-0-mcp") == ("postgresql", "1-0-0")


def test_infer_connector_id_follows_stack_prefix(monkeypatch):
    monkeypatch.setenv("STACK_PREFIX", CI)
    assert DockerBuilder._infer_connector_id_from_container_name("rsync-ci-aws-s3-v1-0-2-mcp") == "aws-s3"
    assert DockerBuilder._infer_connector_id_from_container_name("rsync-ci-aws-s3-mcp") == "aws-s3"


def test_stopped_compose_managed_connector_is_protected_on_ci_stack(monkeypatch, tmp_path):
    """The protected (restart, never remove/rebuild) path must recognise this stack's
    compose-managed container — and only this stack's."""
    monkeypatch.setenv("STACK_PREFIX", CI)
    _write_versioned_connector(tmp_path, "postgresql")
    monkeypatch.setenv("TOOLS_DIR", str(tmp_path))
    b = _make_builder()
    assert b._is_protected_compose_container("rsync-ci-postgresql-v1-0-0-mcp") is True
    assert b._is_protected_compose_container("rsync-ai-postgresql-v1-0-0-mcp") is False


# ── deploy route ─────────────────────────────────────────────────────────────────


def test_deploy_route_names_the_container_for_this_stack_and_keeps_the_literal_alias(monkeypatch, tmp_path):
    monkeypatch.setenv("STACK_PREFIX", CI)
    monkeypatch.setenv("RSYNC_MANAGED_CONNECTORS", "true")
    _write_versioned_connector(tmp_path, "postgresql")
    monkeypatch.setenv("TOOLS_DIR", str(tmp_path))

    svc = mock.MagicMock()
    svc.docker_network = "rsync-ci-mcp"
    # A failed start with build_if_missing=False returns at once (no health-check loop).
    svc.docker_builder.start_container = mock.AsyncMock(return_value=(False, "boom"))
    monkeypatch.setattr(deploy_routes, "DeploymentService", lambda: svc)

    out = asyncio.run(deploy_connector_v1(DeployRequestV1(connector_name="postgresql", build_if_missing=False)))

    _, kwargs = svc.docker_builder.start_container.call_args
    assert kwargs["container_name"] == "rsync-ci-postgresql-v1-0-0-mcp"
    assert out["container_name"] == "rsync-ci-postgresql-v1-0-0-mcp"
    # kafka-mcp-sink resolves the literal alias on every stack.
    assert kwargs["aliases"][0] == "rsync-ai-postgresql-mcp"
    assert out["success"] is False and out["error_message"] == "boom"


# ── teardown ─────────────────────────────────────────────────────────────────────


def test_undeploy_tears_down_only_this_stacks_containers(monkeypatch, tmp_path):
    monkeypatch.setenv("STACK_PREFIX", CI)
    svc = DeploymentService(connectors_path=str(tmp_path))
    b = mock.MagicMock()
    b.list_managed_container_names.return_value = [
        "rsync-ai-myconn-v1-0-0-mcp",  # the default stack's — must survive
        "rsync-ci-myconn-v1-0-0-mcp",
        "rsync-ci-other-v1-0-0-mcp",
    ]
    b.stop_container = mock.AsyncMock(return_value=True)
    b.remove_container = mock.AsyncMock(return_value=True)
    svc._docker_builder = b

    asyncio.run(svc.undeploy("myconn"))

    removed = [c.args[0] for c in b.remove_container.await_args_list]
    assert "rsync-ci-myconn-v1-0-0-mcp" in removed
    offstack = [n for n in removed if not n.startswith("rsync-ci-")]
    assert not offstack, f"undeploy on the rsync-ci stack removed other stacks' containers: {offstack}"
    assert "rsync-ci-other-v1-0-0-mcp" not in removed


def _import_toolgen_service():
    # service.py wires OpenTelemetry at import time; same fallback as
    # test_near_duplicate_connectors.py for local envs without the OTel stack.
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


def test_delete_connector_removes_only_this_stacks_containers(monkeypatch, tmp_path):
    toolgen_service = _import_toolgen_service()
    monkeypatch.setenv("STACK_PREFIX", CI)
    conn_dir = tmp_path / "myconn"
    conn_dir.mkdir()
    monkeypatch.setattr(
        toolgen_service, "_resolve_connector_dir",
        lambda name, include_internal=True: (conn_dir, "myconn", {"metadata": {}}),
    )

    removed, looked_up = [], []

    class NotFound(Exception):
        pass

    class APIError(Exception):
        pass

    class _Container:
        def __init__(self, name):
            self.name = name

        def stop(self, timeout=None):
            pass

        def remove(self, force=False):
            removed.append(self.name)

    def _get(name):
        looked_up.append(name)
        raise NotFound(name)

    client = types.SimpleNamespace(containers=types.SimpleNamespace(
        list=lambda all=True: [_Container("rsync-ai-myconn-v1-0-0-mcp"), _Container("rsync-ci-myconn-v1-0-0-mcp")],
        get=_get,
    ))
    fake_docker = types.ModuleType("docker")
    fake_docker.errors = types.SimpleNamespace(NotFound=NotFound, APIError=APIError)
    fake_docker.from_env = lambda: client
    monkeypatch.setitem(sys.modules, "docker", fake_docker)

    out = asyncio.run(toolgen_service.delete_connector("myconn"))

    assert out["success"] is True
    assert removed == ["rsync-ci-myconn-v1-0-0-mcp"]
    assert looked_up and all(n.startswith("rsync-ci-") for n in looked_up), looked_up


# ── guards ───────────────────────────────────────────────────────────────────────


def test_no_hard_coded_rsync_ai_container_names_remain():
    """Container names go through deployment/container_names.py. The only literal
    ``rsync-ai-<id>`` f-strings allowed are network ALIASES (prefix-independent)."""
    offenders = []
    for path in [_TG_DIR / "service.py", *sorted((_TG_DIR / "deployment").glob("*.py"))]:
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if re.search(r"""f["']rsync-ai-\{""", line) and "alias" not in line.lower():
                offenders.append(f"{path.relative_to(_TG_DIR)}:{n}: {line.strip()}")
    assert not offenders, "hard-coded rsync-ai- container names:\n" + "\n".join(offenders)


def _repo_root():
    for p in Path(__file__).resolve().parents:
        if (p / "docker-compose.yml").is_file() and (p / "connector-deployer").is_dir():
            return p
    return None


@pytest.mark.parametrize("service", ["tool-generator", "connector-deployer"])
def test_compose_passes_stack_prefix(service):
    yaml = pytest.importorskip("yaml")
    root = _repo_root()
    if root is None:
        pytest.skip("docker-compose.yml is not reachable from this checkout (image build)")
    svc = yaml.safe_load((root / "docker-compose.yml").read_text())["services"][service]
    env = svc.get("environment") or {}
    if isinstance(env, list):
        env = dict(e.split("=", 1) for e in env if "=" in e)
    assert env.get("STACK_PREFIX") == "${STACK_PREFIX:-rsync-ai}", (
        f"{service} must receive STACK_PREFIX to name the connector containers the orchestrator looks for"
    )
