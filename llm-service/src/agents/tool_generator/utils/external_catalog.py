"""
External API catalog — APIs.guru directory integration (Tier 3).

Resolves an API *name* to a published OpenAPI spec URL so users who do not
have a spec on hand still get deterministic spec-first generation. Backs the
type-ahead picker alongside the curated ``vendor_apis.yaml`` (Tier 1) and
``learned_apis.jsonl`` (Tier 2).

Source: https://api.apis.guru/v2/list.json  (~4,000 APIs, public, no auth).
Each entry's *preferred* version contributes one ``openapi`` ApiVariant whose
``openapi_spec_url`` is the mirrored swagger URL on ``api.apis.guru``.

Caching:
  - reduced index cached in Redis (24h) — cross-replica, survives restarts
  - in-process hot cache (10 min) — avoids a Redis round-trip per keystroke

Safety (SSRF):
  - the directory itself is fetched only from the pinned ``apis.guru`` host
  - every surfaced spec URL is pinned to the ``apis.guru`` host over HTTPS, so
    the downstream spec fetch (``_fetch_spec_body``) can never be steered at an
    internal address via a poisoned catalog entry.

VERSION: 1.0.0
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from utils.vendor_registry import ApiVariant, Vendor

logger = logging.getLogger(__name__)

try:
    import httpx as _httpx
except Exception:  # pragma: no cover
    _httpx = None

try:
    import redis.asyncio as _redis  # redis>=4
except Exception:  # pragma: no cover
    _redis = None

# Reuse the exact same Redis URL resolution as the discovery session store.
from utils.session_store import _redis_url


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

APIS_GURU_LIST_URL = "https://api.apis.guru/v2/list.json"
_REDIS_CACHE_KEY = "tool_gen:catalog:apis_guru_index"
_REDIS_TTL_SECONDS = 24 * 3600
_FETCH_TIMEOUT = 20.0
# Only spec URLs on this host (or a subdomain) are ever surfaced — keeps the
# unguarded _fetch_spec_body path safe from SSRF via a poisoned catalog entry.
_PINNED_HOST = "apis.guru"

# In-process hot cache (the index is ~a few hundred KB once reduced).
_mem_index: Optional[List[Dict[str, str]]] = None
_mem_index_ts: float = 0.0
_MEM_TTL_SECONDS = 600.0  # 10 min

# Common TLDs stripped when deriving a clean slug so a directory id collides
# with (and is deduped by) the curated id — e.g. "stripe.com" -> "stripe".
_TLD_STRIP = (
    ".com", ".io", ".org", ".net", ".co", ".dev", ".ai",
    ".app", ".cloud", ".gov", ".info", ".tv",
)

_redis_client: Any = None
_redis_init_done = False


# ---------------------------------------------------------------------------
# Slug / mapping helpers
# ---------------------------------------------------------------------------

def _slugify(value: str) -> str:
    out: List[str] = []
    for ch in (value or "").lower().strip():
        if ch.isalnum():
            out.append(ch)
        elif ch in (" ", "-", "_", ".", ":", "/"):
            out.append("-")
    slug = "".join(out)
    while "--" in slug:
        slug = slug.replace("--", "-")
    return slug.strip("-")


# Service segments too generic to identify an API on their own — fold the
# provider in instead so we don't collapse every "<x>.com:api" entry to "api".
_GENERIC_SERVICE = {
    "api", "apis", "v1", "v2", "v3", "rest", "graphql", "openapi", "public", "main",
}


def _derive_id(key: str) -> str:
    """Turn an APIs.guru key ("stripe.com", "googleapis.com:adsense",
    "twilio.com:twilio_fax_v1") into a clean, collision-friendly slug.

    The provider's TLD is stripped so a directory id collides with (and is
    deduped by) the curated id — "stripe.com" -> "stripe". A meaningful
    service segment is kept ("googleapis.com:adsense" -> "googleapis-adsense"),
    but a generic one is dropped so "twilio.com:api" -> "twilio" rather than a
    useless, colliding "api"."""
    provider, _, service = key.partition(":")
    prov = provider
    low = prov.lower()
    for tld in _TLD_STRIP:
        if low.endswith(tld):
            prov = prov[: -len(tld)]
            break

    svc = service.strip()
    if not svc or svc.lower() in _GENERIC_SERVICE:
        candidate = prov
    else:
        sl_prov = _slugify(prov)
        sl_svc = _slugify(svc)
        # Avoid "twilio-twilio-fax-v1" when the service already names the provider.
        candidate = sl_svc if sl_svc.startswith(sl_prov) else f"{sl_prov}-{sl_svc}"
    return _slugify(candidate) or _slugify(key)


def _is_pinned_host(url: str) -> bool:
    """True only for HTTPS URLs on the pinned apis.guru host (or a subdomain)."""
    try:
        p = urlparse(url)
    except Exception:
        return False
    if p.scheme != "https":
        return False
    host = (p.hostname or "").lower()
    return host == _PINNED_HOST or host.endswith("." + _PINNED_HOST)


def _reduce_list(raw: Dict[str, Any]) -> List[Dict[str, str]]:
    """Flatten APIs.guru list.json into a compact, searchable index.

    Only entries whose preferred-version spec URL is pinned to apis.guru are
    kept (defends the downstream unguarded spec fetch from SSRF)."""
    out: List[Dict[str, str]] = []
    for key, entry in (raw or {}).items():
        try:
            versions = entry.get("versions") or {}
            preferred = entry.get("preferred") or next(iter(versions), "")
            ver = versions.get(preferred) or {}
            spec_url = (ver.get("swaggerUrl") or "").strip()
            if not spec_url or not _is_pinned_host(spec_url):
                continue
            info = ver.get("info") or {}
            title = (info.get("title") or key).strip()
            cats = info.get("x-apisguru-categories") or []
            category = str(cats[0]) if cats else "api_saas"
            out.append({
                "id": _derive_id(key),
                "display_name": title,
                "category": category,
                "spec_url": spec_url,
                # pre-lowered haystack for cheap substring matching
                "search": f"{key} {title}".lower(),
            })
        except Exception:
            continue
    return out


def _to_vendor(entry: Dict[str, str]) -> Vendor:
    variant = ApiVariant(
        id="openapi",
        name=entry["display_name"],
        protocol="openapi",
        endpoint_template="",
        docs_url=None,
        openapi_spec_url=entry["spec_url"],
        recommended=True,
        reason="Resolved from the APIs.guru directory — generated straight from the published spec.",
    )
    return Vendor(
        id=entry["id"],
        display_name=entry["display_name"],
        category=entry["category"],
        apis=[variant],
        source_tier=3,
    )


# ---------------------------------------------------------------------------
# Fetch + cache
# ---------------------------------------------------------------------------

def _get_redis() -> Any:
    global _redis_client, _redis_init_done
    if _redis_init_done:
        return _redis_client
    _redis_init_done = True
    if _redis is None:
        return None
    try:
        _redis_client = _redis.from_url(_redis_url(), decode_responses=False)
    except Exception as e:  # pragma: no cover
        logger.debug("apis.guru catalog: redis init failed: %s", e)
        _redis_client = None
    return _redis_client


async def _fetch_and_reduce() -> List[Dict[str, str]]:
    if _httpx is None:
        logger.warning("apis.guru catalog: httpx unavailable")
        return []
    if not _is_pinned_host(APIS_GURU_LIST_URL):  # defensive; constant is pinned
        return []
    try:
        async with _httpx.AsyncClient(timeout=_FETCH_TIMEOUT, follow_redirects=True) as client:
            resp = await client.get(
                APIS_GURU_LIST_URL,
                headers={"User-Agent": "ToolGen-Catalog/1.0"},
            )
        if resp.status_code != 200:
            logger.warning("apis.guru list.json HTTP %s", resp.status_code)
            return []
        raw = resp.json()
    except Exception as e:
        logger.warning("apis.guru list.json fetch failed: %s", e)
        return []
    idx = _reduce_list(raw)
    logger.info("apis.guru catalog: indexed %d APIs", len(idx))
    return idx


async def _load_index() -> List[Dict[str, str]]:
    """Return the reduced index, hitting (in order) the in-process cache, the
    Redis cache, then a cold fetch. Always fail-soft → returns []."""
    global _mem_index, _mem_index_ts
    now = time.time()
    if _mem_index is not None and (now - _mem_index_ts) < _MEM_TTL_SECONDS:
        return _mem_index

    client = _get_redis()
    if client is not None:
        try:
            raw = await client.get(_REDIS_CACHE_KEY)
            if raw:
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8")
                idx = json.loads(raw)
                if isinstance(idx, list) and idx:
                    _mem_index, _mem_index_ts = idx, now
                    return idx
        except Exception as e:
            logger.debug("apis.guru catalog: redis read failed: %s", e)

    idx = await _fetch_and_reduce()
    if idx:
        _mem_index, _mem_index_ts = idx, now
        if client is not None:
            try:
                await client.set(_REDIS_CACHE_KEY, json.dumps(idx), ex=_REDIS_TTL_SECONDS)
            except Exception as e:
                logger.debug("apis.guru catalog: redis write failed: %s", e)
        return idx

    # Cold fetch failed — serve a stale in-process index if we have one.
    return _mem_index or []


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

async def search_external(query: str, limit: int = 15) -> List[Vendor]:
    """Resolve a free-text API name against the APIs.guru directory.

    Prefix matches (on title or slug) rank above substring matches. Returns
    Tier-3 ``Vendor`` objects ready for ``vendor_to_json``. Fail-soft: any
    error (network, redis, parse) yields an empty list — never raises."""
    q = (query or "").strip().lower()
    if len(q) < 2:
        return []
    try:
        idx = await _load_index()
    except Exception as e:  # pragma: no cover — _load_index is already guarded
        logger.debug("apis.guru catalog: load failed: %s", e)
        return []
    if not idx:
        return []

    starts: List[Dict[str, str]] = []
    contains: List[Dict[str, str]] = []
    for e in idx:
        name = e["display_name"].lower()
        if name.startswith(q) or e["id"].startswith(q):
            starts.append(e)
        elif q in e["search"]:
            contains.append(e)

    starts.sort(key=lambda e: len(e["display_name"]))
    hits = (starts + contains)[:limit]
    return [_to_vendor(e) for e in hits]
