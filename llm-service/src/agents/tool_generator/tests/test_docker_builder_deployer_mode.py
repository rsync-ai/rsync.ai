"""DockerBuilder deployer-mode selection tests (SEC-H-02).

Verifies the DEPLOYER_URL feature flag:
- set   ⇒ DockerBuilder delegates to the deployer RPC and NEVER creates the
          docker.from_env() client (the Docker socket is dropped);
- unset ⇒ the legacy in-process Docker-SDK path is selected unchanged.

Everything is mocked; no live server, no Docker daemon.
"""

import asyncio
from pathlib import Path
from unittest import mock

# The tool_generator suite is imported under two conventions in the same run
# (`agents.tool_generator.*` with rootdir=src, and `deployment.*` when a sibling
# test inserts the tool_generator dir on sys.path). Support both so this module
# collects in isolation AND in a full-suite run. See tests/conftest.py.
try:
    from agents.tool_generator.deployment.docker_builder import DockerBuilder
except ModuleNotFoundError:  # pragma: no cover - path-convention fallback
    from deployment.docker_builder import DockerBuilder


class _FakeDeployer:
    def __init__(self, deploy_return=None):
        self.deploy = mock.MagicMock(
            return_value=deploy_return
            or {"ok": True, "container_id": "cid-1234", "status": "running", "built": True}
        )
        self.undeploy = mock.MagicMock(return_value={"ok": True})


def _make_deployer_builder(monkeypatch, deployer=None):
    """Construct a DockerBuilder in deployer mode, spying on _init_docker_client
    so we can assert the Docker socket path is never taken."""
    monkeypatch.setenv("DEPLOYER_URL", "http://connector-deployer:5011")
    with mock.patch.object(DockerBuilder, "_init_docker_client") as init_spy:
        b = DockerBuilder()
    # never touched the socket during construction
    init_spy.assert_not_called()
    b._deployer = deployer or _FakeDeployer()
    return b, init_spy


# --------------------------------------------------------------------------- #
# mode selection
# --------------------------------------------------------------------------- #
def test_deployer_url_set_selects_deployer_mode_and_no_docker_client(monkeypatch):
    b, init_spy = _make_deployer_builder(monkeypatch)
    assert b.use_deployer is True
    assert b.client is None
    init_spy.assert_not_called()  # docker.from_env() was never reached


def test_deployer_url_unset_selects_legacy_docker_sdk_path(monkeypatch):
    monkeypatch.delenv("DEPLOYER_URL", raising=False)
    with mock.patch.object(DockerBuilder, "_init_docker_client") as init_spy:
        b = DockerBuilder()
    assert b.use_deployer is False
    init_spy.assert_called_once()  # legacy path initializes the Docker client


def test_empty_deployer_url_is_legacy(monkeypatch):
    monkeypatch.setenv("DEPLOYER_URL", "   ")
    with mock.patch.object(DockerBuilder, "_init_docker_client") as init_spy:
        b = DockerBuilder()
    assert b.use_deployer is False
    init_spy.assert_called_once()


# --------------------------------------------------------------------------- #
# start_container delegates to the deployer
# --------------------------------------------------------------------------- #
def test_start_container_calls_deployer_and_translates_response(monkeypatch):
    b, init_spy = _make_deployer_builder(monkeypatch)

    ok, info = asyncio.run(
        b.start_container(
            image_name="mcp-postgresql:v1.0.0",
            container_name="rsync-ai-postgresql-v1-0-0-mcp",
            port=None,
            network="rsync-ai-mcp",
            env_vars={
                "MCP_CONNECTOR_NAME": "postgresql",
                "MCP_CONNECTOR_VERSION": "v1.0.0",
                "PORT": "8000",
            },
            aliases=["rsync-ai-postgresql-mcp"],
            recreate=True,
        )
    )

    assert ok is True
    assert info == "cid-1234"  # translated from the deployer JSON response

    b._deployer.deploy.assert_called_once()
    kwargs = b._deployer.deploy.call_args.kwargs
    assert kwargs["connector_id"] == "postgresql"
    assert kwargs["version"] == "v1.0.0"
    assert kwargs["container_name"] == "rsync-ai-postgresql-v1-0-0-mcp"
    assert kwargs["aliases"] == ["rsync-ai-postgresql-mcp"]
    assert kwargs["recreate"] is True
    assert kwargs["port"] == 0
    assert kwargs["build_args"] == {}
    assert kwargs["env"]["MCP_CONNECTOR_NAME"] == "postgresql"

    # The Docker socket was never touched on the start path either.
    init_spy.assert_not_called()
    assert b.client is None


def test_start_container_derives_id_and_version_when_env_absent(monkeypatch):
    """No MCP_CONNECTOR_* env → fall back to container-name inference + image tag."""
    b, _ = _make_deployer_builder(monkeypatch)

    ok, _info = asyncio.run(
        b.start_container(
            image_name="mcp-aws-s3:v1.0.2",
            container_name="rsync-ai-aws-s3-v1-0-2-mcp",
            env_vars={},
        )
    )
    assert ok is True
    kwargs = b._deployer.deploy.call_args.kwargs
    assert kwargs["connector_id"] == "aws-s3"     # inferred from container name
    assert kwargs["version"] == "v1.0.2"          # parsed from image tag


def test_start_container_maps_deployer_failure_to_false(monkeypatch):
    b, _ = _make_deployer_builder(
        monkeypatch, deployer=_FakeDeployer(deploy_return={"ok": False, "error": "boom"})
    )
    ok, info = asyncio.run(
        b.start_container(
            image_name="mcp-x:v1.0.0",
            container_name="rsync-ai-x-v1-0-0-mcp",
            env_vars={"MCP_CONNECTOR_NAME": "x", "MCP_CONNECTOR_VERSION": "v1.0.0"},
        )
    )
    assert ok is False
    assert "boom" in info


def test_start_container_deployer_exception_returns_false(monkeypatch):
    dep = _FakeDeployer()
    dep.deploy.side_effect = RuntimeError("deployer 500")
    b, _ = _make_deployer_builder(monkeypatch, deployer=dep)
    ok, info = asyncio.run(
        b.start_container(
            image_name="mcp-x:v1.0.0",
            container_name="rsync-ai-x-v1-0-0-mcp",
            env_vars={"MCP_CONNECTOR_NAME": "x", "MCP_CONNECTOR_VERSION": "v1.0.0"},
        )
    )
    assert ok is False
    assert "deployer deploy failed" in info


# --------------------------------------------------------------------------- #
# build() in deployer mode does not build locally
# --------------------------------------------------------------------------- #
def test_build_in_deployer_mode_returns_derived_image_without_socket(monkeypatch, tmp_path):
    b, init_spy = _make_deployer_builder(monkeypatch)

    # A version dir with a Dockerfile (routes.py passes exactly this shape).
    vdir = tmp_path / "public" / "database" / "postgresql" / "versions" / "v1.0.0"
    vdir.mkdir(parents=True)
    (vdir / "Dockerfile").write_text("FROM scratch\n")

    result = asyncio.run(b.build(connector_dir=vdir, name="postgresql", version="v1.0.0"))

    assert result.success is True
    assert result.image_name == "mcp-postgresql"
    assert result.image_tag == "v1.0.0"
    assert result.full_image_name == "mcp-postgresql:v1.0.0"
    init_spy.assert_not_called()  # no local build, no socket
    assert b.client is None


def test_build_missing_dir_still_errors_in_deployer_mode(monkeypatch, tmp_path):
    b, _ = _make_deployer_builder(monkeypatch)
    result = asyncio.run(
        b.build(connector_dir=tmp_path / "nope", name="x", version="v1.0.0")
    )
    assert result.success is False
    assert "not found" in result.error_message


# --------------------------------------------------------------------------- #
# undeploy helpers route through the deployer
# --------------------------------------------------------------------------- #
def test_remove_container_calls_deployer_undeploy(monkeypatch):
    b, _ = _make_deployer_builder(monkeypatch)
    ok = asyncio.run(b.remove_container("rsync-ai-x-v1-0-0-mcp"))
    assert ok is True
    b._deployer.undeploy.assert_called_once_with("rsync-ai-x-v1-0-0-mcp")


def test_stop_container_is_noop_true_in_deployer_mode(monkeypatch):
    b, _ = _make_deployer_builder(monkeypatch)
    ok = asyncio.run(b.stop_container("rsync-ai-x-v1-0-0-mcp"))
    assert ok is True
    b._deployer.undeploy.assert_not_called()  # teardown deferred to remove_container


def test_list_managed_container_names_empty_in_deployer_mode(monkeypatch):
    b, _ = _make_deployer_builder(monkeypatch)
    assert b.list_managed_container_names() == []
