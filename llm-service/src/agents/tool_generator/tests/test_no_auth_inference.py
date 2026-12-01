"""P1 G1 — no-auth inference: a machine-readable spec that declares ZERO
security schemes is a POSITIVE signal that the API is public, so the spec-first
path must infer ``auth_type=none`` instead of demanding a credential.

Root cause this guards (CAPABILITIES.md, G1):
the spec-first fallback in ``build_contract_from_spec`` defaulted a
no-securityScheme spec to ``api_key`` (the D5 anti-401 decision). That made every
genuinely public API ship a bogus credential field — the modal demands a token
that does nothing. An operation cannot require a scheme that isn't defined, so an
empty ``security_schemes`` from a *parsed* spec means no auth. We only infer
``none`` from a real machine-readable spec (never the no-spec path, which keeps a
conservative default + the reachability-probe safety net). Real schemes
(bearer / apiKey / oauth2) are still honoured verbatim.

VERSION: 1.0.0
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from schemas.contract import Dimension, Fact, FactSource, empty_contract

# Dual-convention import (see note in test_auth_always_emit.py): the full CI lane
# caches ``agents`` as ``src/agents`` before this loads, so the bare form raises —
# fall back to the fully-qualified ``agents.tool_generator.agents.*`` path. Both
# resolve to the same module object, so the conftest SSRF-bypass autouse (which
# patches modules named ``*.agents.discoverer``) and our own monkeypatches hit it.
try:
    import agents.discoverer as disc
    from agents.discoverer import build_contract_from_spec
except ModuleNotFoundError:  # rootdir=src (CI full lane): agents == src/agents
    import agents.tool_generator.agents.discoverer as disc
    from agents.tool_generator.agents.discoverer import build_contract_from_spec


def _spec(*, security: bool = False, scheme: str = "bearer",
          server_url: str = "https://api.demo.example") -> str:
    """Minimal valid OpenAPI 3 spec with one GET operation.

    security=False → no components.securitySchemes (public API).
    security=True  → one scheme of the requested kind + a global requirement.
    """
    spec: dict = {
        "openapi": "3.0.0",
        "info": {"title": "Demo API", "version": "1.0.0"},
        "servers": [{"url": server_url}],
        "paths": {
            "/items": {
                "get": {
                    "operationId": "listItems",
                    "responses": {"200": {"description": "ok"}},
                }
            }
        },
    }
    if security:
        if scheme == "bearer":
            schemes = {"bearerAuth": {"type": "http", "scheme": "bearer"}}
            req = [{"bearerAuth": []}]
        elif scheme == "apiKey":
            schemes = {"apiKeyAuth": {"type": "apiKey", "in": "header", "name": "X-API-Key"}}
            req = [{"apiKeyAuth": []}]
        else:  # pragma: no cover - test guard
            raise ValueError(scheme)
        spec["components"] = {"securitySchemes": schemes}
        spec["security"] = req
    return json.dumps(spec)


def _auth_type(api_name: str, spec_json: str) -> str | None:
    contract = asyncio.run(
        build_contract_from_spec(api_name, openapi_spec=spec_json)
    )
    assert contract is not None, "spec-first path returned no contract"
    fact = contract.get(Dimension.AUTH_TYPE)
    return fact.value if (fact and fact.is_present) else None


def test_no_security_scheme_spec_infers_none():
    """The core G1 fix: a parsed spec with no securitySchemes → auth_type=none."""
    assert _auth_type("public-demo-api", _spec(security=False)) == "none"


def test_bearer_security_scheme_is_preserved():
    """Regression guard: a real bearer scheme must NOT be flipped to none."""
    assert _auth_type("secured-demo-api", _spec(security=True, scheme="bearer")) == "bearer"


def test_apikey_security_scheme_is_preserved():
    """Regression guard: a real apiKey scheme must NOT be flipped to none."""
    assert _auth_type("keyed-demo-api", _spec(security=True, scheme="apiKey")) == "api_key"


def test_known_vendor_without_scheme_keeps_override_auth():
    """D5-regression guard: a known vendor whose spec omits its securityScheme
    (e.g. GitHub's apis.guru spec) must still get its real auth via the
    connector_override path (_rest_probe Step 2), NOT be flipped to none. This is
    why none-inference is safe — it only fires for UNKNOWN public APIs."""
    assert _auth_type("github", _spec(security=False)) == "bearer"


# Found 2026-10-06 on app.rsync.ai: "t-github", generated from GitHub's spec URL
# via Ask rsync.ai, came out with auth "none" -- the spec declares no
# securityScheme and the vendor override above is looked up by NAME only, so any
# name other than "github" missed it. The spec's own server host names the vendor.

def test_a_curated_vendor_host_gets_its_auth_whatever_the_connector_is_called():
    assert _auth_type("t-github", _spec(security=False, server_url="https://api.github.com")) == "bearer"


def test_an_unknown_host_with_no_scheme_still_infers_none():
    assert _auth_type("t-public", _spec(security=False, server_url="https://api.public.example")) == "none"


def test_find_vendor_by_host():
    try:
        from utils.vendor_registry import find_vendor_by_host
    except ModuleNotFoundError:  # rootdir=src (CI full lane)
        from agents.tool_generator.utils.vendor_registry import find_vendor_by_host
    assert find_vendor_by_host("api.github.com").id == "github"
    assert find_vendor_by_host("API.GitHub.com").id == "github"
    assert find_vendor_by_host("github.com") is None  # exact host, not a suffix
    assert find_vendor_by_host("api.public.example") is None
    assert find_vendor_by_host("") is None


# ---------------------------------------------------------------------------
# Reachability-probe safety net (the documented mitigation for the rare
# "spec omits its scheme AND the API actually needs auth" case): a live 401/403
# upgrades none -> the challenged scheme (or bearer when the challenge is
# unnamed). The probe must never clobber a *real* declared scheme.
# ---------------------------------------------------------------------------

class _FakeResp:
    def __init__(self, status: int, headers: dict):
        self.status_code = status
        self.headers = headers


class _FakeClient:
    def __init__(self, resp: _FakeResp):
        self._resp = resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, headers=None):
        return self._resp


class _FakeHttpx:
    def __init__(self, resp: _FakeResp):
        self._resp = resp

    def AsyncClient(self, **kwargs):
        return _FakeClient(self._resp)


def _probe_with(monkeypatch, *, initial_auth: str, status: int, www: str | None) -> str | None:
    """Run _reachability_probe against a faked HTTP response and return the
    resulting auth_type."""
    c = empty_contract("s", "probe-demo")
    c.set_fact(Fact(
        dimension=Dimension.BASE_URL, value="https://api.demo.example",
        confidence=1.0, source=FactSource.USER_PROVIDED,
    ))
    c.set_fact(Fact(
        dimension=Dimension.AUTH_TYPE, value=initial_auth,
        confidence=0.7, source=FactSource.OPENAPI_SPEC,
    ))
    headers = {"www-authenticate": www} if www is not None else {}
    monkeypatch.setattr(disc, "_httpx", lambda: _FakeHttpx(_FakeResp(status, headers)))
    monkeypatch.setattr(disc, "_is_public_host", lambda url: True)
    monkeypatch.setattr(disc, "_looks_like_valid_url", lambda s: True)
    asyncio.run(disc._reachability_probe(c, True))
    fact = c.get(Dimension.AUTH_TYPE)
    return fact.value if (fact and fact.is_present) else None


def test_probe_upgrades_none_to_challenged_bearer(monkeypatch):
    assert _probe_with(monkeypatch, initial_auth="none", status=401, www="Bearer realm=x") == "bearer"


def test_probe_upgrades_none_to_challenged_basic(monkeypatch):
    assert _probe_with(monkeypatch, initial_auth="none", status=401, www="Basic realm=x") == "basic"


def test_probe_upgrades_none_to_bearer_when_challenge_unnamed(monkeypatch):
    """401 with no WWW-Authenticate scheme → bearer last resort (unknown type)."""
    assert _probe_with(monkeypatch, initial_auth="none", status=403, www=None) == "bearer"


def test_probe_keeps_none_when_endpoint_is_public(monkeypatch):
    """A 200 confirms the spec's no-auth claim — none stays none."""
    assert _probe_with(monkeypatch, initial_auth="none", status=200, www=None) == "none"


def test_probe_never_clobbers_a_real_declared_scheme(monkeypatch):
    """A declared api_key must survive even if the live challenge names bearer —
    the upgrade fires ONLY from none, never over a real scheme."""
    assert _probe_with(monkeypatch, initial_auth="api_key", status=401, www="Bearer realm=x") == "api_key"
