"""P1 always-emit gate: the architects must synthesize a supported_auth_method
from the resolved default auth when the vendor/spec declared none.

Root cause this guards (CAPABILITIES.md, G2):
``_build_supported_methods`` builds ONLY from ``contract.metadata["supported_auth_methods"]``.
When that's empty (single-auth API, GraphQL with no introspected auth, no-spec
path) the connector shipped ``supported_auth_methods: null`` and the connection
modal fell back to brittle per-connector credential inference — the #290/#291 bug
class. The architects now synthesize a single method from the default auth, so the
canonical contract (auth_type != none ⟹ non-empty supported_auth_methods) holds
for EVERY generated connector. auth_type=none stays empty (public APIs).

VERSION: 1.0.0
"""

from __future__ import annotations

import os
import sys

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from schemas.contract import Dimension, Fact, FactSource, empty_contract
from schemas.spec import AuthType

# The tool_generator suite is collected under two conventions: rootdir=tool_generator
# (``agents.*``) and rootdir=src (``agents.tool_generator.*``). Under the full CI
# lane the ``agents`` package is already cached as ``src/agents`` before this file
# loads, so the bare ``agents.architect_rest`` form raises — fall back to the
# fully-qualified form. The sys.path insert above still resolves the architects'
# own top-level ``from schemas``/``from utils`` imports either way.
try:
    from agents.architect_rest import _build_auth_config as build_rest_auth
    from agents.architect_graphql import _build_auth_config as build_graphql_auth
except ModuleNotFoundError:  # rootdir=src (CI full lane): agents == src/agents
    from agents.tool_generator.agents.architect_rest import _build_auth_config as build_rest_auth
    from agents.tool_generator.agents.architect_graphql import _build_auth_config as build_graphql_auth


def _contract(api_name: str, auth_type: str | None):
    """Minimal contract with just an AUTH_TYPE fact (no supported_auth_methods)."""
    c = empty_contract("s", api_name)
    if auth_type is not None:
        c.set_fact(Fact(
            dimension=Dimension.AUTH_TYPE,
            value=auth_type,
            confidence=1.0,
            source=FactSource.DOC_PARSE,
        ))
    return c


# Every credentialed auth_type must round-trip to a non-empty supported_methods.
_CREDENTIALED = ["bearer", "api_key", "api_key_query", "basic", "custom_header"]


@pytest.mark.parametrize("builder", [build_rest_auth, build_graphql_auth])
@pytest.mark.parametrize("auth_type", _CREDENTIALED)
def test_single_auth_is_synthesized_when_methods_empty(builder, auth_type):
    cfg = builder(_contract("acme", auth_type))
    assert cfg.supported_methods, (
        f"{builder.__module__}: auth_type={auth_type!r} produced empty "
        f"supported_methods — modal would fall back to per-connector inference"
    )
    methods = {m.method for m in cfg.supported_methods}
    assert cfg.type in methods, (
        f"default type {cfg.type} not represented in synthesized methods {methods}"
    )
    # The synthesized method must carry the canonical credential key(s) so the
    # modal renders a labelled field rather than a blank one.
    assert all(m.config_keys for m in cfg.supported_methods if m.method != AuthType.OAUTH2)


@pytest.mark.parametrize("builder", [build_rest_auth, build_graphql_auth])
def test_no_auth_stays_empty(builder):
    """auth_type=none must NOT get a synthesized method (public APIs declare none)."""
    cfg = builder(_contract("public-api", "none"))
    assert cfg.type == AuthType.NONE
    assert cfg.supported_methods == [], (
        "a no-auth connector must declare zero methods (else the modal demands a "
        "credential that does nothing)"
    )


@pytest.mark.parametrize("builder", [build_rest_auth, build_graphql_auth])
def test_declared_methods_are_not_overwritten(builder):
    """When the vendor/spec DID declare methods, synthesis must be a no-op."""
    c = _contract("github", "bearer")
    c.metadata["supported_auth_methods"] = [
        {"method": "bearer", "header_name": "Authorization",
         "header_prefix": "Bearer ", "config_keys": ["access_token"]},
        {"method": "oauth2", "header_name": "Authorization",
         "header_prefix": "Bearer ", "config_keys": []},
    ]
    cfg = builder(c)
    methods = [m.method for m in cfg.supported_methods]
    assert AuthType.BEARER in methods and AuthType.OAUTH2 in methods
    # exactly the two declared — no extra synthesized entry
    assert len(cfg.supported_methods) == 2
