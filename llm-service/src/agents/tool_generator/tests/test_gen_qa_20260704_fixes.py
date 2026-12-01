"""RED→GREEN regressions for the 2026-07-04 popular-connector cold-review fixes.

Three generator-level defects that "gold + compiles" hid, each confirmed against a
freshly-generated connector artifact:

  F1 — pipedrive api_key_query 401. ``discoverer.start_discovery`` populated the
       contract's ``supported_auth_methods`` from the vendor variant but DROPPED
       ``query_param``. Because that dict pre-empts the fast-path vendor injection
       (which DOES forward query_param) via its ``not …get()`` guard, the built
       spec's SUPPORTED_AUTH_METHODS lost query_param and the runtime never put the
       token in the URL → every request 401s. (Regressed #354.)

  F2 — GitHub GraphQL rejected. ``connector_graphql.py.j2`` defaulted/capped the
       Relay page size at 250 (Shopify's max), but GitHub GraphQL's HARD per-
       connection maximum is 100 (``first must be within 1..100``) → every default
       export() call is rejected. Cap at 100 (Shopify still returns every row by
       paging).

  F4 — sendgrid/square 401. Their apis.guru specs declare the api_key in the
       Authorization header with an EMPTY prefix (OpenAPI's apiKey scheme has no
       prefix field), so the connector sent ``Authorization: <token>`` (no scheme).
       An apiKey/bearer credential carried in Authorization defaults to ``Bearer``.
"""

from __future__ import annotations

import asyncio
import os
import sys

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

# The tool_generator suite is collected under two conventions in the same run:
# rootdir=tool_generator (``agents.*``) and rootdir=src (``agents.tool_generator.*``).
# Under the full CI lane ``agents`` is cached as ``src/agents`` before this file
# loads, so the bare form raises — fall back to the fully-qualified form. The
# sys.path insert above still resolves the modules' own top-level imports either
# way. (Mirrors test_gen_coldreview_fixes.py / test_auth_always_emit.py.)
try:
    from agents.architect_rest import (  # noqa: E402
        _bearer_default_prefix,
        _detect_write_content_type,
        _reconcile_auth_with_spec,
    )
    from agents.discoverer import start_discovery  # noqa: E402
    from schemas.spec import AuthType  # noqa: E402
    from utils.openapi_discovery import _endpoint_write_content_type  # noqa: E402
except ModuleNotFoundError:  # rootdir=src (CI full lane)
    from agents.tool_generator.agents.architect_rest import (  # noqa: E402
        _bearer_default_prefix,
        _detect_write_content_type,
        _reconcile_auth_with_spec,
    )
    from agents.tool_generator.agents.discoverer import start_discovery  # noqa: E402
    from agents.tool_generator.schemas.spec import AuthType  # noqa: E402
    from agents.tool_generator.utils.openapi_discovery import (  # noqa: E402
        _endpoint_write_content_type,
    )

from types import SimpleNamespace  # noqa: E402


# ---------------------------------------------------------------------------
# F4 — Bearer-prefix default for api_key/bearer in the Authorization header
# ---------------------------------------------------------------------------

def test_f4_bearer_default_applies_to_empty_authorization_prefix():
    # sendgrid / square: apiKey in Authorization, empty prefix -> Bearer.
    assert _bearer_default_prefix(AuthType.API_KEY, "Authorization", "") == "Bearer"
    assert _bearer_default_prefix(AuthType.BEARER, "authorization", "") == "Bearer"  # case-insensitive


def test_f4_bearer_default_leaves_other_cases_untouched():
    # Non-Authorization header (X-API-Key, DD-API-KEY, x-shopify-access-token, …).
    assert _bearer_default_prefix(AuthType.API_KEY, "X-API-Key", "") == ""
    # A spec that DOES declare a prefix keeps it.
    assert _bearer_default_prefix(AuthType.API_KEY, "Authorization", "Token") == "Token"
    # oauth2 / basic / api_key_query are not header-bearer schemes.
    assert _bearer_default_prefix(AuthType.OAUTH2, "Authorization", "") == ""


def test_f4_reconcile_applies_bearer_for_apikey_authorization_scheme():
    # OpenAPI apiKey scheme in Authorization with no prefix (the sendgrid/square shape).
    schemes = {"api_key": {"header_name": "Authorization", "header_prefix": ""}}
    _method, _hname, hprefix, _qp = _reconcile_auth_with_spec(
        AuthType.API_KEY, "Authorization", "", None, schemes
    )
    assert hprefix == "Bearer"


def test_f4_reconcile_preserves_query_param_scheme():
    # api_key_query must NOT get a Bearer prefix — it rides in the URL, not a header.
    schemes = {"api_key_query": {"query_param": "api_token"}}
    method, _hname, hprefix, qp = _reconcile_auth_with_spec(
        AuthType.API_KEY_QUERY, "Authorization", "", None, schemes
    )
    assert method == AuthType.API_KEY_QUERY
    assert qp == "api_token"
    assert hprefix == ""  # not "Bearer"


# ---------------------------------------------------------------------------
# F2 — GraphQL Relay default page size capped at 100 (GitHub's hard max)
# ---------------------------------------------------------------------------

def test_f2_graphql_relay_page_size_capped_at_100():
    tmpl = os.path.join(_TOOLGEN, "templates", "connector_graphql.py.j2")
    src = open(tmpl, encoding="utf-8").read()
    assert "min(requested, 100)" in src, "Relay page size must cap at 100 (GitHub max)"
    assert "min(requested, 250)" not in src, "250 exceeds GitHub GraphQL's hard limit"
    assert "or 250)" not in src, "default page size must also be 100, not 250"


# ---------------------------------------------------------------------------
# F1 — discoverer forwards query_param for a curated api_key_query vendor
# ---------------------------------------------------------------------------

def test_f1_pipedrive_api_key_query_param_forwarded():
    async def _run():
        contract = await start_discovery(
            api_name="pipedrive",
            vendor_id="pipedrive",
            api_variant_id="rest-v1",
            enable_reachability_probe=False,
            enable_live_introspection=False,
        )
        methods = contract.metadata.get("supported_auth_methods") or []
        akq = [m for m in methods if m.get("method") == "api_key_query"]
        assert akq, "pipedrive should expose an api_key_query auth method"
        # The exact defect: query_param was dropped here -> None -> token never in URL.
        assert akq[0].get("query_param") == "api_token"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# F3 — write-body content-type detection (form-urlencoded APIs like Twilio)
# ---------------------------------------------------------------------------

def _rb(*media_types):
    return {"content": {mt: {"schema": {}} for mt in media_types}}


def test_f3_endpoint_write_content_type_classification():
    # form ONLY when the requestBody is form-urlencoded and NOT json.
    assert _endpoint_write_content_type(_rb("application/x-www-form-urlencoded")) == "form"
    # json wins when both are declared (safe default).
    assert _endpoint_write_content_type(
        _rb("application/x-www-form-urlencoded", "application/json")
    ) == "json"
    assert _endpoint_write_content_type(_rb("application/json")) == "json"
    assert _endpoint_write_content_type(_rb("application/vnd.api+json")) == "json"
    # no body → "none"
    assert _endpoint_write_content_type(None) == "none"
    assert _endpoint_write_content_type({}) == "none"
    assert _endpoint_write_content_type({"content": {}}) == "none"


def _contract(endpoints):
    return SimpleNamespace(metadata={"operations_summary": {"endpoints": endpoints}})


def test_f3_detect_connector_write_content_type_form_when_unanimous():
    # Twilio-shape: every body-bearing write is form; bodyless writes ignored.
    eps = [
        {"method": "GET", "write_content_type": "none"},
        {"method": "POST", "write_content_type": "form"},
        {"method": "DELETE", "write_content_type": "none"},
        {"method": "POST", "write_content_type": "form"},
    ]
    assert _detect_write_content_type(_contract(eps)) == "form"


def test_f3_detect_connector_write_content_type_json_when_mixed_or_absent():
    # Any JSON-bodied write → stay json (a mixed API must not form-encode its JSON ops).
    mixed = [
        {"method": "POST", "write_content_type": "form"},
        {"method": "PATCH", "write_content_type": "json"},
    ]
    assert _detect_write_content_type(_contract(mixed)) == "json"
    # No write endpoints at all (curated vendor path, no OpenAPI) → json default.
    assert _detect_write_content_type(_contract([])) == "json"
    assert _detect_write_content_type(_contract([{"method": "GET", "write_content_type": "none"}])) == "json"
