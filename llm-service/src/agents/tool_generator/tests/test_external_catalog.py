"""
Unit tests — external API catalog (Tier 3, APIs.guru directory).

Covers:
  - _derive_id: TLD stripping, generic-service folding, provider+service join
  - _is_pinned_host: SSRF host pin (apis.guru only, HTTPS only)
  - _reduce_list: preferred-version selection, non-pinned/missing spec skipped,
    title/category mapping
  - _to_vendor: Tier-3 Vendor with openapi_spec_url on the variant
  - search_external: prefix-before-substring ranking, min-query guard,
    fail-soft on empty index (monkeypatched — no network)

VERSION: 1.0.0
"""

from __future__ import annotations

import asyncio
import os
import sys

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from utils import external_catalog as ec
from utils.vendor_registry import Vendor


# ---------------------------------------------------------------------------
# _derive_id
# ---------------------------------------------------------------------------

def test_derive_id_strips_tld_and_folds_generic_service():
    assert ec._derive_id("stripe.com") == "stripe"
    assert ec._derive_id("github.com") == "github"
    # generic service segment dropped, provider kept (no useless "api"/"v2" id)
    assert ec._derive_id("twilio.com:api") == "twilio"
    assert ec._derive_id("foo.com:v2") == "foo"
    # meaningful service kept and joined with provider
    assert ec._derive_id("googleapis.com:adsense") == "googleapis-adsense"
    # service already names the provider -> no double prefix
    assert ec._derive_id("twilio.com:twilio_fax_v1") == "twilio-fax-v1"


# ---------------------------------------------------------------------------
# _is_pinned_host  (SSRF guard)
# ---------------------------------------------------------------------------

def test_is_pinned_host_allows_only_apis_guru_https():
    assert ec._is_pinned_host("https://api.apis.guru/v2/specs/x/openapi.json")
    assert ec._is_pinned_host("https://apis.guru/x.json")
    # SSRF / scheme defenses
    assert not ec._is_pinned_host("https://169.254.169.254/openapi.json")
    assert not ec._is_pinned_host("http://api.apis.guru/x.json")        # not https
    assert not ec._is_pinned_host("https://evil.com/apis.guru.json")    # path tricks
    assert not ec._is_pinned_host("https://apis.guru.evil.com/x.json")  # suffix trick
    assert not ec._is_pinned_host("")


# ---------------------------------------------------------------------------
# _reduce_list / _to_vendor
# ---------------------------------------------------------------------------

_SAMPLE_LIST = {
    "stripe.com": {
        "preferred": "2022-11-15",
        "versions": {
            "2009-01-01": {
                "swaggerUrl": "https://api.apis.guru/v2/specs/stripe.com/old/openapi.json",
                "info": {"title": "Old Stripe"},
            },
            "2022-11-15": {
                "swaggerUrl": "https://api.apis.guru/v2/specs/stripe.com/2022-11-15/openapi.json",
                "info": {"title": "Stripe API", "x-apisguru-categories": ["financial"]},
            },
        },
    },
    # off-host spec URL -> must be skipped (SSRF pin)
    "evil.com": {
        "preferred": "1.0",
        "versions": {"1.0": {
            "swaggerUrl": "https://169.254.169.254/openapi.json",
            "info": {"title": "Evil"},
        }},
    },
    # missing swaggerUrl -> skipped
    "nospec.com": {
        "preferred": "1.0",
        "versions": {"1.0": {"info": {"title": "No Spec"}}},
    },
}


def test_reduce_list_picks_preferred_skips_unsafe_and_missing():
    idx = ec._reduce_list(_SAMPLE_LIST)
    ids = {e["id"] for e in idx}
    assert ids == {"stripe"}            # evil + nospec dropped
    e = idx[0]
    assert e["display_name"] == "Stripe API"        # preferred version, not "Old Stripe"
    assert e["category"] == "financial"
    assert e["spec_url"].endswith("/2022-11-15/openapi.json")


def test_to_vendor_is_tier3_with_spec_url():
    idx = ec._reduce_list(_SAMPLE_LIST)
    v = ec._to_vendor(idx[0])
    assert isinstance(v, Vendor)
    assert v.source_tier == 3
    assert len(v.apis) == 1
    api = v.apis[0]
    assert api.protocol == "openapi"
    assert api.openapi_spec_url.endswith("/openapi.json")
    assert api.recommended is True


# ---------------------------------------------------------------------------
# search_external  (monkeypatched index — no network)
# ---------------------------------------------------------------------------

def test_search_external_ranks_prefix_first(monkeypatch):
    index = [
        {"id": "acme-billing", "display_name": "Zzz Billing", "category": "x",
         "spec_url": "https://api.apis.guru/a.json", "search": "zzz billing acme"},
        {"id": "acme", "display_name": "Acme API", "category": "x",
         "spec_url": "https://api.apis.guru/b.json", "search": "acme api"},
    ]

    async def fake_load():
        return index

    monkeypatch.setattr(ec, "_load_index", fake_load)

    res = asyncio.run(ec.search_external("acme"))
    assert {v.id for v in res} == {"acme", "acme-billing"}
    # prefix match on the shorter title ranks first
    assert res[0].id == "acme"


def test_search_external_short_query_returns_empty():
    assert asyncio.run(ec.search_external("a")) == []
    assert asyncio.run(ec.search_external("")) == []


def test_search_external_failsoft_on_empty_index(monkeypatch):
    async def empty_load():
        return []

    monkeypatch.setattr(ec, "_load_index", empty_load)
    assert asyncio.run(ec.search_external("stripe")) == []
