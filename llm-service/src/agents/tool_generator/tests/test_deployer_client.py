"""Unit tests for the connector-deployer RPC client (SEC-H-02).

Exercises request shaping, the X-Internal-Secret header, context_subdir
relative-path derivation, and error mapping — all against a mocked httpx
transport (no live server, no Docker socket).
"""

import json

import httpx
import pytest

# The tool_generator suite is imported under two conventions in the same run
# (`agents.tool_generator.*` with rootdir=src, and `deployment.*` when a sibling
# test inserts the tool_generator dir on sys.path). Support both so this module
# collects in isolation AND in a full-suite run. See tests/conftest.py.
try:
    from agents.tool_generator.deployment.deployer_client import (
        DeployerClient,
        DeployerError,
    )
except ModuleNotFoundError:  # pragma: no cover - path-convention fallback
    from deployment.deployer_client import DeployerClient, DeployerError


def _capturing_transport(captured, *, status=200, body=None):
    """A MockTransport that records the outgoing request and returns a canned body."""
    body = {"ok": True, "container_id": "abc123", "status": "running",
            "image": "mcp-postgresql:v1.0.0", "built": True} if body is None else body

    def handler(request: httpx.Request) -> httpx.Response:
        captured["request"] = request
        captured["json"] = json.loads(request.content.decode()) if request.content else None
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handler)


def _client(transport, *, secret="s3cr3t", tools_dir="/app/shared/mcp-connectors"):
    return DeployerClient(
        base_url="http://connector-deployer:5011",
        secret=secret,
        tools_dir=tools_dir,
        transport=transport,
    )


# --------------------------------------------------------------------------- #
# request shaping + header
# --------------------------------------------------------------------------- #
def test_deploy_posts_data_only_body_with_derived_fields():
    captured = {}
    client = _client(_capturing_transport(captured))

    resp = client.deploy(
        connector_id="postgresql",
        version="v1.0.0",
        container_name="rsync-ai-postgresql-v1-0-0-mcp",
        aliases=["rsync-ai-postgresql-mcp"],
        env={"MCP_CONNECTOR_NAME": "postgresql", "PORT": "8000"},
        port=0,
        recreate=False,
        build_args={},
        context_subdir="public/database/postgresql/versions/v1.0.0",
    )

    req = captured["request"]
    assert req.method == "POST"
    assert str(req.url) == "http://connector-deployer:5011/v1/deploy"

    body = captured["json"]
    # Exactly the DATA-only contract fields — nothing HostConfig-adjacent, no image.
    assert set(body.keys()) == {
        "connector_id", "version", "context_subdir", "container_name",
        "aliases", "env", "port", "recreate", "build_args",
    }
    assert "image" not in body  # image ref is DERIVED server-side, never sent
    assert body["connector_id"] == "postgresql"
    assert body["version"] == "v1.0.0"
    assert body["context_subdir"] == "public/database/postgresql/versions/v1.0.0"
    assert body["container_name"] == "rsync-ai-postgresql-v1-0-0-mcp"
    assert body["aliases"] == ["rsync-ai-postgresql-mcp"]
    assert body["env"] == {"MCP_CONNECTOR_NAME": "postgresql", "PORT": "8000"}
    assert body["port"] == 0
    assert body["recreate"] is False
    assert body["build_args"] == {}

    assert resp["ok"] is True
    assert resp["container_id"] == "abc123"


def test_every_call_sends_internal_secret_header():
    captured = {}
    client = _client(_capturing_transport(captured), secret="my-shared-secret")

    client.deploy(
        connector_id="stripe", version="v1.0.0",
        container_name="rsync-ai-stripe-v1-0-0-mcp",
        context_subdir="public/saas/stripe/versions/v1.0.0",
    )
    assert captured["request"].headers["X-Internal-Secret"] == "my-shared-secret"

    client.undeploy("rsync-ai-stripe-v1-0-0-mcp")
    assert captured["request"].headers["X-Internal-Secret"] == "my-shared-secret"

    client.status("rsync-ai-stripe-v1-0-0-mcp")
    assert captured["request"].headers["X-Internal-Secret"] == "my-shared-secret"


def test_no_secret_header_when_unset():
    captured = {}
    client = _client(_capturing_transport(captured), secret="")
    client.deploy(
        connector_id="stripe", version="v1.0.0",
        container_name="rsync-ai-stripe-v1-0-0-mcp",
        context_subdir="public/saas/stripe/versions/v1.0.0",
    )
    assert "X-Internal-Secret" not in captured["request"].headers


def test_recreate_and_port_are_coerced():
    captured = {}
    client = _client(_capturing_transport(captured))
    client.deploy(
        connector_id="mysql", version="v2.1.0",
        container_name="rsync-ai-mysql-v2-1-0-mcp",
        port=None, recreate=1, build_args=None, aliases=None, env=None,
        context_subdir="public/database/mysql/versions/v2.1.0",
    )
    body = captured["json"]
    assert body["port"] == 0
    assert body["recreate"] is True
    assert body["build_args"] == {}
    assert body["aliases"] == []
    assert body["env"] == {}


def test_undeploy_and_status_shape():
    captured = {}
    client = _client(_capturing_transport(captured, body={"ok": True}))
    client.undeploy("rsync-ai-x-v1-0-0-mcp")
    assert captured["request"].method == "POST"
    assert str(captured["request"].url) == "http://connector-deployer:5011/v1/undeploy"
    assert captured["json"] == {"container_name": "rsync-ai-x-v1-0-0-mcp"}

    captured2 = {}
    client2 = _client(_capturing_transport(captured2, body={"exists": True, "status": "running"}))
    out = client2.status("rsync-ai-x-v1-0-0-mcp")
    assert captured2["request"].method == "GET"
    assert captured2["request"].url.params["name"] == "rsync-ai-x-v1-0-0-mcp"
    assert out == {"exists": True, "status": "running"}


# --------------------------------------------------------------------------- #
# context_subdir relative-path derivation
# --------------------------------------------------------------------------- #
def _make_connector_tree(tools_dir, rel_root, version="v1.0.0"):
    """Create <tools_dir>/<rel_root>/versions/<version>/Dockerfile + latest.json."""
    root = tools_dir / rel_root
    vdir = root / "versions" / version
    vdir.mkdir(parents=True)
    (vdir / "Dockerfile").write_text("FROM scratch\n")
    (root / "latest.json").write_text(json.dumps({"current_version": version}))
    return vdir


def test_resolve_context_subdir_nested_public_category(tmp_path):
    tools = tmp_path / "mcp-connectors"
    _make_connector_tree(tools, "public/database/postgresql", "v1.0.0")
    client = DeployerClient(base_url="http://d", tools_dir=str(tools))
    assert (
        client.resolve_context_subdir("postgresql", "v1.0.0")
        == "public/database/postgresql/versions/v1.0.0"
    )


def test_resolve_context_subdir_underscore_alias(tmp_path):
    tools = tmp_path / "mcp-connectors"
    # On-disk dir uses an underscore; caller passes the kebab id.
    _make_connector_tree(tools, "public/storage/aws_s3", "v1.0.2")
    client = DeployerClient(base_url="http://d", tools_dir=str(tools))
    assert (
        client.resolve_context_subdir("aws-s3", "v1.0.2")
        == "public/storage/aws_s3/versions/v1.0.2"
    )


def test_resolve_context_subdir_adds_v_prefix(tmp_path):
    tools = tmp_path / "mcp-connectors"
    _make_connector_tree(tools, "public/database/mysql", "v3.0.0")
    client = DeployerClient(base_url="http://d", tools_dir=str(tools))
    # Caller passes an un-prefixed version; resolver tries "v<version>" too.
    assert (
        client.resolve_context_subdir("mysql", "3.0.0")
        == "public/database/mysql/versions/v3.0.0"
    )


def test_deploy_auto_resolves_context_subdir(tmp_path):
    tools = tmp_path / "mcp-connectors"
    _make_connector_tree(tools, "internal/context7", "v1.0.0")
    captured = {}
    client = DeployerClient(
        base_url="http://d", secret="x", tools_dir=str(tools),
        transport=_capturing_transport(captured),
    )
    client.deploy(
        connector_id="context7", version="v1.0.0",
        container_name="rsync-ai-context7-v1-0-0-mcp",
    )
    assert captured["json"]["context_subdir"] == "internal/context7/versions/v1.0.0"


def test_resolve_context_subdir_unknown_raises(tmp_path):
    tools = tmp_path / "mcp-connectors"
    tools.mkdir()
    client = DeployerClient(base_url="http://d", tools_dir=str(tools))
    with pytest.raises(DeployerError):
        client.resolve_context_subdir("does-not-exist", "v1.0.0")


# --------------------------------------------------------------------------- #
# error mapping
# --------------------------------------------------------------------------- #
def test_http_400_maps_to_deployer_error_with_status_and_detail():
    def handler(request):
        return httpx.Response(400, json={"detail": "context_subdir escapes TOOLS_DIR"})

    client = _client(httpx.MockTransport(handler))
    with pytest.raises(DeployerError) as ei:
        client.deploy(
            connector_id="x", version="v1.0.0", container_name="rsync-ai-x-v1-0-0-mcp",
            context_subdir="../etc",
        )
    assert ei.value.status_code == 400
    assert "context_subdir escapes TOOLS_DIR" in str(ei.value)


def test_http_401_maps_to_deployer_error():
    def handler(request):
        return httpx.Response(401, json={"detail": "invalid_internal_secret"})

    client = _client(httpx.MockTransport(handler), secret="wrong")
    with pytest.raises(DeployerError) as ei:
        client.status("rsync-ai-x-v1-0-0-mcp")
    assert ei.value.status_code == 401
    assert "invalid_internal_secret" in str(ei.value)


def test_transport_error_maps_to_deployer_error_without_status():
    def handler(request):
        raise httpx.ConnectError("connection refused")

    client = _client(httpx.MockTransport(handler))
    with pytest.raises(DeployerError) as ei:
        client.undeploy("rsync-ai-x-v1-0-0-mcp")
    assert ei.value.status_code is None
    assert "request failed" in str(ei.value)


def test_non_json_success_body_raises():
    def handler(request):
        return httpx.Response(200, text="not json")

    client = _client(httpx.MockTransport(handler))
    with pytest.raises(DeployerError):
        client.status("rsync-ai-x-v1-0-0-mcp")


def test_missing_base_url_raises():
    client = DeployerClient(base_url="", secret="x", tools_dir="/tmp")
    with pytest.raises(DeployerError):
        client.status("rsync-ai-x-v1-0-0-mcp")
