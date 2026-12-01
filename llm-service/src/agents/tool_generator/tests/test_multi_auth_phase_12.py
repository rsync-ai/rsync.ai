"""
Phase 12 — multi-auth + smarter operation discovery.

Three concerns covered:

  1. SupportedAuthMethod schema + AuthConfig.supported_methods
     - Defaults to empty list (legacy single-auth)
     - Pydantic validates method enum + config_keys lowercased
     - Round-trips through model_dump

  2. Vendor registry parses supported_auth_methods from YAML
     - Threads through to discoverer → contract.metadata
     - Architect builds AuthConfig.supported_methods
     - Skips invalid method names

  3. Discoverer behaviour
     - AUTH_TYPE removed from CRITICAL when supported_methods declared
     - OPERATIONS auto-populated from docs even when vendor pre-fills others
     - Operations question becomes multi_choice with auto-suggested choices

  4. Generated connector runtime auth dispatcher
     - Selects method from config["auth_method"]
     - Falls back to DEFAULT_AUTH_METHOD when no choice
     - Bearer / api_key / custom_header all format correctly
     - Basic uses requests.auth=(user, pass), not headers
     - Same connector works for User A (Bearer) and User B (OAuth) — no regen

VERSION: 1.0.0
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import sys
from typing import Any, Dict
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from schemas.contract import (
    Dimension,
    Fact,
    FactSource,
    empty_contract,
)
from schemas.spec import (
    AuthConfig,
    AuthType,
    ConnectorCategory,
    ConnectorSpec,
    GraphQLOperation,
    OperationConfig,
    OperationType,
    Protocol,
    SupportedAuthMethod,
)
from utils import vendor_registry
from utils.session_store import _reset_store_for_tests, InMemorySessionStore
from agents.architect_graphql import build_graphql_spec, _build_auth_config


# =============================================================================
# 1. Schema
# =============================================================================


class TestSupportedAuthMethodSchema:
    def test_default_empty_for_authconfig(self):
        cfg = AuthConfig(type=AuthType.BEARER)
        assert cfg.supported_methods == []

    def test_round_trip_preserves_methods(self):
        cfg = AuthConfig(
            type=AuthType.BEARER,
            supported_methods=[
                SupportedAuthMethod(
                    method=AuthType.BEARER,
                    header_name="Authorization",
                    header_prefix="Bearer ",
                    config_keys=["access_token"],
                    description="PAT",
                ),
                SupportedAuthMethod(
                    method=AuthType.OAUTH2,
                    header_name="Authorization",
                    header_prefix="Bearer ",
                    config_keys=["oauth_token"],
                ),
            ],
        )
        data = cfg.model_dump(mode="json")
        restored = AuthConfig.model_validate(data)
        assert len(restored.supported_methods) == 2
        assert restored.supported_methods[0].method == AuthType.BEARER
        assert restored.supported_methods[1].method == AuthType.OAUTH2

    def test_config_keys_lowercased(self):
        m = SupportedAuthMethod(
            method=AuthType.API_KEY,
            config_keys=["API_KEY", "Token", "  oauth_token  "],
        )
        assert m.config_keys == ["api_key", "token", "oauth_token"]

    def test_invalid_method_rejected(self):
        from pydantic import ValidationError
        with pytest.raises(ValidationError):
            SupportedAuthMethod(method="rpc")  # not a real AuthType


# =============================================================================
# 2. Vendor registry parses supported_auth_methods
# =============================================================================


@pytest.fixture
def shopify_yaml(tmp_path, monkeypatch):
    yaml_path = tmp_path / "vendors.yaml"
    yaml_path.write_text("""\
shopify:
  display_name: Shopify
  category: ecommerce
  apis:
    - id: admin-graphql
      protocol: graphql
      endpoint_template: "https://{shop}.myshopify.com/admin/api/2024-10/graphql.json"
      docs_url: "https://shopify.dev/docs/api/admin-graphql"
      auth_preset: shopify
      supported_auth_methods:
        - method: custom_header
          header_name: X-Shopify-Access-Token
          header_prefix: ""
          config_keys: [access_token, token]
          description: "Shopify Admin API token"
      runtime_config_fields:
        - name: shop
          required: true
github:
  display_name: GitHub
  apis:
    - id: graphql-v4
      protocol: graphql
      endpoint_template: "https://api.github.com/graphql"
      auth_preset: github
      supported_auth_methods:
        - method: bearer
          header_name: Authorization
          header_prefix: "Bearer "
          config_keys: [access_token, pat]
        - method: oauth2
          header_name: Authorization
          header_prefix: "Bearer "
          config_keys: [oauth_token]
        - method: rpc                       # invalid → skipped
          header_name: X
""")
    monkeypatch.setenv("VENDOR_APIS_YAML", str(yaml_path))
    monkeypatch.setenv("LEARNED_APIS_JSONL", str(tmp_path / "data" / "x.jsonl"))
    vendor_registry._reset_cache_for_tests()
    yield
    vendor_registry._reset_cache_for_tests()


class TestVendorRegistryParsing:
    def test_shopify_methods_loaded(self, shopify_yaml):
        v = vendor_registry.get_vendor("shopify")
        api = v.get_api("admin-graphql")
        assert len(api.supported_auth_methods) == 1
        sa = api.supported_auth_methods[0]
        assert sa.method == "custom_header"
        assert sa.header_name == "X-Shopify-Access-Token"
        assert "access_token" in sa.config_keys

    def test_github_multiple_methods_with_invalid_skipped(self, shopify_yaml):
        v = vendor_registry.get_vendor("github")
        api = v.get_api("graphql-v4")
        # 3 declared but 1 invalid → 2 retained
        assert len(api.supported_auth_methods) == 2
        methods = {sa.method for sa in api.supported_auth_methods}
        assert methods == {"bearer", "oauth2"}

    def test_endpoint_includes_supported_auth_methods(self, shopify_yaml):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from discovery_routes import router

        _reset_store_for_tests(InMemorySessionStore())
        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)

        r = client.get("/v1/vendors/shopify")
        assert r.status_code == 200
        api = r.json()["vendor"]["apis"][0]
        assert len(api["supported_auth_methods"]) == 1
        assert api["supported_auth_methods"][0]["header_name"] == "X-Shopify-Access-Token"
        _reset_store_for_tests(None)


# =============================================================================
# 3. Discoverer behaviour
# =============================================================================


@pytest.fixture
def empty_yaml_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("VENDOR_APIS_YAML", str(tmp_path / "empty.yaml"))
    monkeypatch.setenv("LEARNED_APIS_JSONL", str(tmp_path / "data" / "x.jsonl"))
    vendor_registry._reset_cache_for_tests()
    yield
    vendor_registry._reset_cache_for_tests()


class TestDiscovererBehaviour:
    @pytest.mark.asyncio
    async def test_auth_question_skipped_when_supported_methods_declared(self, shopify_yaml):
        from agents.discoverer import start_discovery
        c = await start_discovery(api_name="shopify", api_variant_id="admin-graphql")
        # supported_auth_methods is in metadata; auth_type fact may also be set
        # but the AUTH_TYPE question should NOT be in questions[]
        assert any(c.metadata.get("supported_auth_methods"))
        question_dims = {q.dimension for q in c.questions}
        assert Dimension.AUTH_TYPE not in question_dims

    @pytest.mark.asyncio
    async def test_evaluate_satisfies_auth_via_metadata(self):
        """A contract with supported_auth_methods in metadata + protocol/url/ops
        should be can_generate=True even if AUTH_TYPE fact is missing."""
        c = empty_contract("s", "x")
        for dim, val in (
            (Dimension.PROTOCOL, "graphql"),
            (Dimension.BASE_URL, "https://api.x.com/graphql"),
            (Dimension.OPERATIONS, ["foo"]),
        ):
            c.set_fact(Fact(
                dimension=dim, value=val, confidence=1.0,
                source=FactSource.USER_PROVIDED,
            ))
        # No AUTH_TYPE fact set
        c.metadata["supported_auth_methods"] = [
            {"method": "bearer", "header_name": "Authorization", "header_prefix": "Bearer "},
        ]
        c.evaluate()
        assert c.can_generate is True
        assert c.refusal_reason is None

    @pytest.mark.asyncio
    async def test_operations_auto_populated_via_doc_parser(
        self, empty_yaml_registry, monkeypatch,
    ):
        """When the user provides a docs URL, the probe pipeline parses ops
        from HTML — even when vendor lookup didn't fire."""
        from agents.discoverer import start_discovery

        async def fake_fetch(url, timeout=10.0):
            return """
<pre><code class="language-graphql">type Query {
  order(id: ID!): Order
  orders(first: Int): [Order!]!
}
type Order { id: ID! }
</code></pre>
"""

        monkeypatch.setattr("agents.discoverer._fetch_html", fake_fetch)

        c = await start_discovery(
            api_name="acme",
            docs_url="https://acme.example.com/docs/graphql",
        )
        ops = c.get(Dimension.OPERATIONS)
        assert ops.is_present
        assert "order" in ops.value
        assert "orders" in ops.value

    @pytest.mark.asyncio
    async def test_operations_question_becomes_multi_choice_when_suggestions_exist(
        self, empty_yaml_registry, monkeypatch,
    ):
        """If we couldn't auto-confirm operations but DID detect some, the
        question should render as multi_choice with auto-populated choices."""
        from agents.discoverer import compute_questions

        c = empty_contract("s", "acme")
        c.set_fact(Fact(
            dimension=Dimension.PROTOCOL, value="graphql",
            confidence=1.0, source=FactSource.USER_PROVIDED,
        ))
        c.set_fact(Fact(
            dimension=Dimension.BASE_URL, value="https://api.x.com/graphql",
            confidence=1.0, source=FactSource.USER_PROVIDED,
        ))
        c.metadata["operations_summary"] = {
            "names": ["order", "orders", "orderUpdate"],
        }
        questions = compute_questions(c)
        op_q = next((q for q in questions if q.dimension == Dimension.OPERATIONS), None)
        assert op_q is not None
        assert op_q.kind == "multi_choice"
        assert op_q.choices is not None
        assert {c["value"] for c in op_q.choices} >= {"order", "orders", "orderUpdate"}
        assert op_q.default == ["order", "orders", "orderUpdate"]


# =============================================================================
# 4. Architect builds AuthConfig.supported_methods
# =============================================================================


class TestArchitectMultiAuth:
    def _populate(self, c, *, supported_methods=None):
        c.set_fact(Fact(
            dimension=Dimension.PROTOCOL, value="graphql",
            confidence=1.0, source=FactSource.VENDOR_YAML,
        ))
        c.set_fact(Fact(
            dimension=Dimension.BASE_URL, value="https://api.example.com/graphql",
            confidence=1.0, source=FactSource.VENDOR_YAML,
        ))
        c.set_fact(Fact(
            dimension=Dimension.OPERATIONS, value=["ping"],
            confidence=1.0, source=FactSource.DOC_PARSE,
        ))
        if supported_methods:
            c.metadata["supported_auth_methods"] = supported_methods

    def test_build_auth_with_multiple_methods(self):
        c = empty_contract("s", "github")
        self._populate(c, supported_methods=[
            {"method": "bearer", "header_name": "Authorization",
             "header_prefix": "Bearer ", "config_keys": ["access_token"]},
            {"method": "oauth2", "header_name": "Authorization",
             "header_prefix": "Bearer ", "config_keys": ["oauth_token"]},
        ])
        cfg = _build_auth_config(c)
        assert len(cfg.supported_methods) == 2
        assert {m.method for m in cfg.supported_methods} == {AuthType.BEARER, AuthType.OAUTH2}

    def test_default_type_matches_first_supported_when_no_fact(self):
        c = empty_contract("s", "shopify")
        self._populate(c, supported_methods=[
            {"method": "custom_header", "header_name": "X-Shopify-Access-Token",
             "header_prefix": "", "config_keys": ["access_token"]},
        ])
        cfg = _build_auth_config(c)
        assert cfg.type == AuthType.CUSTOM_HEADER
        assert cfg.header_name == "X-Shopify-Access-Token"

    def test_invalid_method_filtered(self):
        c = empty_contract("s", "x")
        self._populate(c, supported_methods=[
            {"method": "bearer", "header_name": "Authorization",
             "header_prefix": "Bearer ", "config_keys": ["access_token"]},
            {"method": "rpc"},                          # invalid
        ])
        cfg = _build_auth_config(c)
        assert len(cfg.supported_methods) == 1
        assert cfg.supported_methods[0].method == AuthType.BEARER

    def test_legacy_single_auth_still_works(self):
        c = empty_contract("s", "x")
        self._populate(c)  # no supported_methods
        c.set_fact(Fact(
            dimension=Dimension.AUTH_TYPE, value="bearer",
            confidence=1.0, source=FactSource.USER_PROVIDED,
        ))
        cfg = _build_auth_config(c)
        assert cfg.type == AuthType.BEARER
        # Always-emit (P1 G2, CAPABILITIES.md):
        # a credentialed connector that declares no methods now synthesizes a single
        # method from the default auth, so the modal renders from the contract
        # instead of falling back to brittle per-connector inference. (Previously
        # this asserted supported_methods == [], which shipped null metadata.)
        assert len(cfg.supported_methods) == 1
        assert cfg.supported_methods[0].method == AuthType.BEARER

    def test_full_spec_carries_supported_methods(self):
        c = empty_contract("s", "github")
        self._populate(c, supported_methods=[
            {"method": "bearer", "header_name": "Authorization",
             "header_prefix": "Bearer ", "config_keys": ["access_token"]},
            {"method": "oauth2", "header_name": "Authorization",
             "header_prefix": "Bearer ", "config_keys": ["oauth_token"]},
        ])
        spec = build_graphql_spec(c, introspection=None)
        assert len(spec.auth.supported_methods) == 2


# =============================================================================
# 5. Generated connector runtime dispatcher
# =============================================================================


def _render(spec):
    from generator.builder import ConnectorBuilder
    builder = ConnectorBuilder()
    template = builder.env.get_template("connector_graphql.py.j2")
    return template.render(spec=spec, generation_timestamp="2024-01-01T00:00:00Z")


def _import_module(source: str, name: str):
    stub = """
class BaseMCPConnector:
    def __init__(self, **kw): pass
class ExportResult:
    def __init__(self, rows=None, total=0, errors=None): self.rows=rows or []; self.total=total; self.errors=errors or []
class ImportResult:
    def __init__(self, success=True, written=0, failed=0, errors=None): self.success=success; self.written=written; self.failed=failed; self.errors=errors or []
class ErrorItem:
    def __init__(self, code="", message=""): self.code=code; self.message=message
"""
    needle = "sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))"
    body_idx = source.find(needle)
    if body_idx > 0:
        end_block = source.find(")\n", source.find("from base_connector"))
        if end_block > 0:
            source = source[:body_idx] + stub + source[end_block + 2:]
    spec_obj = importlib.util.spec_from_loader(name, loader=None)
    mod = importlib.util.module_from_spec(spec_obj)
    exec(source, mod.__dict__)
    return mod


def _connector_class(mod):
    return next(
        cls for n, cls in mod.__dict__.items()
        if isinstance(cls, type)
        and "Connector" in n
        and cls.__name__ != "BaseMCPConnector"
    )


def _multi_auth_spec():
    """GitHub-shaped spec: supports both bearer and oauth2 wire methods."""
    return ConnectorSpec(
        name="github_gql",
        display_name="GitHub",
        category=ConnectorCategory.API_SAAS,
        protocol=Protocol.GRAPHQL,
        base_url="https://api.github.com/graphql",
        auth=AuthConfig(
            type=AuthType.BEARER,
            header_name="Authorization",
            header_prefix="Bearer",
            supported_methods=[
                SupportedAuthMethod(
                    method=AuthType.BEARER,
                    header_name="Authorization",
                    header_prefix="Bearer ",
                    config_keys=["access_token", "pat"],
                ),
                SupportedAuthMethod(
                    method=AuthType.OAUTH2,
                    header_name="Authorization",
                    header_prefix="Bearer ",
                    config_keys=["oauth_token"],
                ),
                SupportedAuthMethod(
                    method=AuthType.API_KEY,
                    header_name="X-Custom-Key",
                    header_prefix="",
                    config_keys=["api_key"],
                ),
                SupportedAuthMethod(
                    method=AuthType.BASIC,
                    config_keys=["username", "password"],
                ),
            ],
        ),
        operations=[
            OperationConfig(name="test_connection", type=OperationType.CORE),
            OperationConfig(name="validate_config", type=OperationType.CORE),
            OperationConfig(name="discover_schema", type=OperationType.CORE),
            OperationConfig(name="get_capabilities", type=OperationType.CORE),
            OperationConfig(name="export", type=OperationType.SOURCE),
            OperationConfig(
                name="viewer",
                type=OperationType.SOURCE,
                graphql=GraphQLOperation(
                    operation_name="viewer",
                    query_template="query { viewer { login } }",
                    return_type="User",
                ),
            ),
        ],
    )


@pytest.fixture
def multi_auth_module():
    spec = _multi_auth_spec()
    spec.__dict__["connector_type"] = spec.name
    source = _render(spec)
    ast.parse(source)
    return _import_module(source, "_multi_auth_test")


def _mock_post(json_payload, status_code=200, capture: dict | None = None):
    def _fake(url, headers=None, json=None, timeout=None, auth=None):
        if capture is not None:
            capture.update({"url": url, "headers": dict(headers or {}),
                           "json": json, "auth": auth})
        resp = MagicMock()
        resp.status_code = status_code
        resp.text = "{}"
        resp.json = lambda: json_payload
        return resp
    return _fake


class TestRuntimeAuthDispatcher:
    def test_bearer_method_uses_authorization_header(self, multi_auth_module):
        mod = multi_auth_module
        connector = _connector_class(mod)()
        captured: Dict[str, Any] = {}
        with patch.object(mod.requests, "post", side_effect=_mock_post(
            {"data": {"viewer": {"login": "alice"}}}, capture=captured,
        )):
            connector.execute_operation("viewer", {}, {
                "auth_method": "bearer",
                "access_token": "ghp_xyz",
            })
        assert captured["headers"]["Authorization"].endswith("ghp_xyz")
        assert "Bearer" in captured["headers"]["Authorization"]

    def test_oauth2_uses_oauth_token_field(self, multi_auth_module):
        mod = multi_auth_module
        connector = _connector_class(mod)()
        captured: Dict[str, Any] = {}
        with patch.object(mod.requests, "post", side_effect=_mock_post(
            {"data": {"viewer": {"login": "alice"}}}, capture=captured,
        )):
            connector.execute_operation("viewer", {}, {
                "auth_method": "oauth2",
                "oauth_token": "oauth-tok-456",
            })
        assert "oauth-tok-456" in captured["headers"]["Authorization"]

    def test_api_key_method_uses_custom_header(self, multi_auth_module):
        mod = multi_auth_module
        connector = _connector_class(mod)()
        captured: Dict[str, Any] = {}
        with patch.object(mod.requests, "post", side_effect=_mock_post(
            {"data": {"viewer": {"login": "alice"}}}, capture=captured,
        )):
            connector.execute_operation("viewer", {}, {
                "auth_method": "api_key",
                "api_key": "key-789",
            })
        # Custom header chosen, no Bearer prefix
        assert captured["headers"].get("X-Custom-Key") == "key-789"
        assert "Authorization" not in captured["headers"]

    def test_basic_uses_requests_auth_param_not_header(self, multi_auth_module):
        mod = multi_auth_module
        connector = _connector_class(mod)()
        captured: Dict[str, Any] = {}
        with patch.object(mod.requests, "post", side_effect=_mock_post(
            {"data": {"viewer": {"login": "alice"}}}, capture=captured,
        )):
            connector.execute_operation("viewer", {}, {
                "auth_method": "basic",
                "username": "alice",
                "password": "s3cret",
            })
        assert captured["auth"] == ("alice", "s3cret")
        # No Authorization / X-Custom-Key headers
        assert "Authorization" not in captured["headers"]
        assert "X-Custom-Key" not in captured["headers"]

    def test_unknown_method_falls_back_to_default(self, multi_auth_module):
        mod = multi_auth_module
        connector = _connector_class(mod)()
        captured: Dict[str, Any] = {}
        with patch.object(mod.requests, "post", side_effect=_mock_post(
            {"data": {"viewer": {"login": "alice"}}}, capture=captured,
        )):
            connector.execute_operation("viewer", {}, {
                "auth_method": "totally-made-up",
                "access_token": "ghp_fallback",
            })
        # Default is bearer (DEFAULT_AUTH_METHOD); should still send Authorization
        assert captured["headers"]["Authorization"].endswith("ghp_fallback")

    def test_no_method_specified_uses_default(self, multi_auth_module):
        mod = multi_auth_module
        connector = _connector_class(mod)()
        captured: Dict[str, Any] = {}
        with patch.object(mod.requests, "post", side_effect=_mock_post(
            {"data": {"viewer": {"login": "alice"}}}, capture=captured,
        )):
            connector.execute_operation("viewer", {}, {
                "access_token": "ghp_default",
            })
        assert captured["headers"]["Authorization"].endswith("ghp_default")

    def test_two_users_same_connector_different_auth(self, multi_auth_module):
        """The headline use-case: User A uses bearer, User B uses OAuth, no
        regen needed. Same connector class, different config dicts."""
        mod = multi_auth_module
        connector = _connector_class(mod)()
        captured_a: Dict[str, Any] = {}
        captured_b: Dict[str, Any] = {}

        # User A: bearer
        with patch.object(mod.requests, "post", side_effect=_mock_post(
            {"data": {"viewer": {"login": "user-a"}}}, capture=captured_a,
        )):
            connector.execute_operation("viewer", {}, {
                "auth_method": "bearer", "access_token": "user-a-pat",
            })

        # User B: oauth2 — same connector instance!
        with patch.object(mod.requests, "post", side_effect=_mock_post(
            {"data": {"viewer": {"login": "user-b"}}}, capture=captured_b,
        )):
            connector.execute_operation("viewer", {}, {
                "auth_method": "oauth2", "oauth_token": "user-b-oauth",
            })

        assert "user-a-pat" in captured_a["headers"]["Authorization"]
        assert "user-b-oauth" in captured_b["headers"]["Authorization"]

    def test_legacy_single_auth_still_renders(self):
        """Specs without supported_methods (legacy) still produce working
        connectors using the spec.auth defaults."""
        spec = ConnectorSpec(
            name="legacy",
            display_name="Legacy",
            category=ConnectorCategory.API_SAAS,
            protocol=Protocol.GRAPHQL,
            base_url="https://api.example.com/graphql",
            auth=AuthConfig(
                type=AuthType.BEARER,
                header_name="Authorization",
                header_prefix="Bearer",
                # supported_methods left empty
            ),
            operations=[
                OperationConfig(name="test_connection", type=OperationType.CORE),
                OperationConfig(name="validate_config", type=OperationType.CORE),
                OperationConfig(name="discover_schema", type=OperationType.CORE),
                OperationConfig(name="get_capabilities", type=OperationType.CORE),
                OperationConfig(name="export", type=OperationType.SOURCE),
                OperationConfig(
                    name="ping",
                    type=OperationType.SOURCE,
                    graphql=GraphQLOperation(
                        operation_name="ping",
                        query_template="query { ping }",
                        return_type="String",
                    ),
                ),
            ],
        )
        spec.__dict__["connector_type"] = spec.name
        source = _render(spec)
        ast.parse(source)
        mod = _import_module(source, "_legacy_test")
        connector = _connector_class(mod)()

        captured: Dict[str, Any] = {}
        with patch.object(mod.requests, "post", side_effect=_mock_post(
            {"data": {"ping": "pong"}}, capture=captured,
        )):
            connector.execute_operation("ping", {}, {"access_token": "tok"})
        assert "tok" in captured["headers"]["Authorization"]
