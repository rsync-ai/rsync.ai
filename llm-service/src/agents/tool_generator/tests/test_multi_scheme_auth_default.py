"""
Multi-scheme OpenAPI auth: default-method selection + no duplicate keys.

Regression for the Gitea bug (2026-07-05): a Swagger/OpenAPI spec that declares
MORE THAN ONE apiKey transport — a query-param scheme AND a header scheme — was
mis-generated in two ways:

  1. DEFAULT_AUTH_METHOD came out as ``api_key_query`` (Gitea's ``?access_token=``,
     which the spec marks "deprecated for removal") instead of the live header
     token scheme. Root cause: ``_reconcile_auth_with_spec`` unconditionally
     preferred the query scheme, flipping the header method's transport.

  2. SUPPORTED_AUTH_METHODS emitted the key ``api_key_query`` TWICE — a dict-literal
     collision where the second entry silently overwrites the first. Root cause:
     the flip in (1) collapsed the distinct header + query methods onto one id.

Desired behaviour, asserted here:
  (a) a header-based apiKey/bearer scheme is preferred over a query-param apiKey,
      and a scheme whose description contains "deprecat" is pushed to the back so
      it never becomes the default;
  (b) SUPPORTED_AUTH_METHODS never contains a duplicate method key — enforced by
      the synthesizer AND, defensively, by the Jinja template.

VERSION: 1.0.0
"""

from __future__ import annotations

import ast
import os
import sys

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

try:
    from agents.architect_rest import (  # noqa: E402
        build_rest_spec,
        _build_auth_config,
        _reconcile_auth_with_spec,
    )
    from schemas.contract import (  # noqa: E402
        Dimension,
        Fact,
        FactSource,
        empty_contract,
    )
    from schemas.spec import AuthType, SupportedAuthMethod  # noqa: E402
    from utils.openapi_discovery import (  # noqa: E402
        _detect_spec_version,
        auth_schemes_by_type,
        build_supported_auth_methods,
        parse_security_schemes,
    )
    from generator.builder import ConnectorBuilder  # noqa: E402
except ModuleNotFoundError:  # pragma: no cover - packaged import path
    from agents.tool_generator.agents.architect_rest import (  # noqa: E402
        build_rest_spec,
        _build_auth_config,
        _reconcile_auth_with_spec,
    )
    from agents.tool_generator.schemas.contract import (  # noqa: E402
        Dimension,
        Fact,
        FactSource,
        empty_contract,
    )
    from agents.tool_generator.schemas.spec import (  # noqa: E402
        AuthType,
        SupportedAuthMethod,
    )
    from agents.tool_generator.utils.openapi_discovery import (  # noqa: E402
        _detect_spec_version,
        auth_schemes_by_type,
        build_supported_auth_methods,
        parse_security_schemes,
    )
    from agents.tool_generator.generator.builder import ConnectorBuilder  # noqa: E402


# ---------------------------------------------------------------------------
# Synthetic multi-scheme spec: query (deprecated) + header + basic
# ---------------------------------------------------------------------------

def _gitea_like_spec() -> dict:
    """Swagger 2.0 with three schemes, the query one flagged deprecated — the
    exact shape (order + deprecation) that reproduced the Gitea bug."""
    return {
        "swagger": "2.0",
        "info": {"title": "Gitea", "version": "1.26"},
        "basePath": "/api/v1",
        "host": "gitea.example.com",
        "securityDefinitions": {
            # Declared FIRST on purpose: the old code took position-0 as default.
            "AccessToken": {
                "type": "apiKey",
                "in": "query",
                "name": "access_token",
                "description": "This authentication option is deprecated for "
                               "removal in Gitea 1.23.",
            },
            "AuthorizationHeaderToken": {
                "type": "apiKey",
                "in": "header",
                "name": "Authorization",
                "description": 'API tokens must be prepended with "token" '
                               "followed by a space.",
            },
            "BasicAuth": {"type": "basic", "description": "HTTP Basic auth"},
        },
        "paths": {
            "/repos/search": {
                "get": {
                    "operationId": "repoSearch",
                    "responses": {"200": {"description": "ok"}},
                }
            }
        },
    }


def _gitea_schemes():
    spec = _gitea_like_spec()
    return parse_security_schemes(spec, _detect_spec_version(spec))


def _gitea_contract():
    """Populate a contract exactly as the discoverer's multi-scheme path does."""
    schemes = _gitea_schemes()
    methods = build_supported_auth_methods(schemes)
    c = empty_contract("gitea", "gitea")
    for dim, val in (
        (Dimension.PROTOCOL, "openapi"),
        (Dimension.BASE_URL, "https://gitea.example.com/api/v1"),
    ):
        c.set_fact(Fact(dimension=dim, value=val, confidence=1.0,
                        source=FactSource.OPENAPI_SPEC))
    c.metadata["openapi_auth_schemes"] = auth_schemes_by_type(schemes)
    c.metadata["supported_auth_methods"] = methods
    c.set_fact(Fact(
        dimension=Dimension.AUTH_TYPE,
        value=methods[0]["method"],
        confidence=0.95,
        source=FactSource.OPENAPI_SPEC,
    ))
    return c, methods


# ---------------------------------------------------------------------------
# 1. Ordering / default selection
# ---------------------------------------------------------------------------

def test_header_apikey_leads_query_and_deprecated_trails():
    """build_supported_auth_methods must put the header apiKey first (over the
    query one) and push the deprecated query scheme to the very back."""
    methods = build_supported_auth_methods(_gitea_schemes())
    order = [m["method"] for m in methods]
    assert order[0] == "api_key", f"header apiKey must lead, got {order}"
    # Deprecated query scheme must not lead and must trail the live basic scheme.
    assert order.index("api_key") < order.index("api_key_query")
    assert order.index("basic") < order.index("api_key_query")


def test_by_type_records_deprecation_flag():
    by_type = auth_schemes_by_type(_gitea_schemes())
    assert by_type["api_key_query"]["deprecated"] is True
    assert by_type["api_key"]["deprecated"] is False


# ---------------------------------------------------------------------------
# 2. _reconcile_auth_with_spec preserves the caller's transport
# ---------------------------------------------------------------------------

def test_reconcile_keeps_header_apikey_when_query_scheme_also_present():
    """The core fix: a header apiKey method must NOT be flipped to query just
    because the spec ALSO declares a query scheme."""
    schemes = {
        "api_key": {"header_name": "Authorization", "header_prefix": "",
                    "scheme_name": "AuthorizationHeaderToken"},
        "api_key_query": {"query_param": "access_token"},
    }
    method, header_name, _prefix, query_param = _reconcile_auth_with_spec(
        AuthType.API_KEY, "Authorization", "", None, schemes
    )
    assert method == AuthType.API_KEY
    assert header_name == "Authorization"
    assert query_param is None


def test_reconcile_keeps_query_apikey_when_header_scheme_also_present():
    schemes = {
        "api_key": {"header_name": "Authorization", "header_prefix": ""},
        "api_key_query": {"query_param": "access_token"},
    }
    method, _header_name, _prefix, query_param = _reconcile_auth_with_spec(
        AuthType.API_KEY_QUERY, "Authorization", "", None, schemes
    )
    assert method == AuthType.API_KEY_QUERY
    assert query_param == "access_token"


def test_reconcile_still_corrects_hallucinated_transport():
    """When the method's OWN transport is absent from the spec, reconcile still
    adopts whatever the spec declares (the single-method correction it exists
    for) — here a header method whose spec only has a query scheme."""
    schemes = {"api_key_query": {"query_param": "api_token"}}
    method, _header_name, _prefix, query_param = _reconcile_auth_with_spec(
        AuthType.API_KEY, "Authorization", "", None, schemes
    )
    assert method == AuthType.API_KEY_QUERY
    assert query_param == "api_token"


# ---------------------------------------------------------------------------
# 3. AuthConfig: correct default + no duplicate methods
# ---------------------------------------------------------------------------

def test_build_auth_config_default_is_header_not_deprecated_query():
    c, _methods = _gitea_contract()
    cfg = _build_auth_config(c)
    assert cfg.type == AuthType.API_KEY, (
        f"default must be the header apiKey, not the deprecated query scheme; "
        f"got {cfg.type}"
    )
    assert cfg.header_name == "Authorization"
    assert cfg.query_param is None


def test_build_auth_config_has_no_duplicate_methods():
    c, _methods = _gitea_contract()
    cfg = _build_auth_config(c)
    seen = [m.method for m in cfg.supported_methods]
    assert len(seen) == len(set(seen)), f"duplicate auth methods: {seen}"
    assert set(seen) == {AuthType.API_KEY, AuthType.API_KEY_QUERY, AuthType.BASIC}


# ---------------------------------------------------------------------------
# 4. End-to-end: rendered connector.py
# ---------------------------------------------------------------------------

def _class_attr_node(code: str, attr: str):
    """Return the AST value node assigned to a class attribute `attr`."""
    tree = ast.parse(code)
    for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
        for stmt in cls.body:
            if isinstance(stmt, ast.Assign):
                for tgt in stmt.targets:
                    if isinstance(tgt, ast.Name) and tgt.id == attr:
                        return stmt.value
    return None


def _rendered_gitea_code() -> str:
    c, _methods = _gitea_contract()
    spec = build_rest_spec(c, connector_name="gitea", display_name="Gitea")
    result = ConnectorBuilder().build(spec)
    ast.parse(result.code)  # must be valid Python
    return result.code


def test_rendered_default_auth_method_is_header():
    code = _rendered_gitea_code()
    node = _class_attr_node(code, "DEFAULT_AUTH_METHOD")
    assert node is not None, "DEFAULT_AUTH_METHOD not emitted"
    assert isinstance(node, ast.Constant)
    assert node.value == "api_key", (
        f"DEFAULT_AUTH_METHOD should be the header apiKey, got {node.value!r}"
    )


def test_rendered_supported_auth_methods_has_no_duplicate_keys():
    code = _rendered_gitea_code()
    node = _class_attr_node(code, "SUPPORTED_AUTH_METHODS")
    assert node is not None and isinstance(node, ast.Dict)
    keys = [k.value for k in node.keys if isinstance(k, ast.Constant)]
    assert len(keys) == len(set(keys)), f"duplicate SUPPORTED_AUTH_METHODS keys: {keys}"
    # All three schemes survive as selectable methods.
    assert set(keys) == {"api_key", "api_key_query", "basic"}


def test_template_guard_dedupes_even_a_malformed_spec():
    """Defensive template guard: even if the spec object itself carries duplicate
    supported_methods (hand-edited / malformed), the rendered dict must emit each
    method key at most once."""
    c, _methods = _gitea_contract()
    spec = build_rest_spec(c, connector_name="gitea", display_name="Gitea")
    # Inject a duplicate method the synthesizer would normally never produce.
    spec.auth.supported_methods.append(SupportedAuthMethod(
        method=AuthType.API_KEY,
        header_name="X-Evil-Dup",
        header_prefix="",
        config_keys=["api_key"],
    ))
    code = ConnectorBuilder().build(spec).code
    ast.parse(code)
    node = _class_attr_node(code, "SUPPORTED_AUTH_METHODS")
    keys = [k.value for k in node.keys if isinstance(k, ast.Constant)]
    assert len(keys) == len(set(keys)), f"template failed to dedupe: {keys}"
    assert keys.count("api_key") == 1
    # First occurrence wins — the real header, not the injected duplicate.
    assert "X-Evil-Dup" not in code
