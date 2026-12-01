"""
Vendor registry — three-tier resolution:

  Tier 1: vendor_apis.yaml      (curated, hand-maintained)
  Tier 2: learned_apis.jsonl    (read when present; no generation writes it yet)
  Tier 3: live discovery        (handled outside this module)

Public API:
  - load_vendors() / get_vendor() / list_vendors() — tiers 1 and 2
  - record_learned_api() — append a fact set to tier 2 (nothing calls it yet)

VERSION: 1.0.0
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

import yaml

from pathlib import Path


# Local connector-path resolution. vendor_registry is imported in contexts where
# only tool_generator/ is on sys.path (e.g. generate_connectors.py), so it cannot
# depend on src.utils.connector_paths. Mirrors that module's logic: the canonical
# source is versions/<current_version>/; the connector root holds only latest.json.
def _resolve_current_dir(connector_dir: Path) -> Path:
    latest = connector_dir / "latest.json"
    if latest.exists():
        try:
            cv = (json.loads(latest.read_text()).get("current_version") or "").strip()
        except Exception:
            cv = ""
        if cv:
            vdir = connector_dir / "versions" / cv
            if vdir.is_dir():
                return vdir
    return connector_dir


def _iter_connector_dirs(root):
    for latest_path in Path(root).rglob("latest.json"):
        if "versions" in latest_path.parts:
            continue
        yield latest_path.parent

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

_HERE = os.path.dirname(os.path.abspath(__file__))
_TOOLGEN = os.path.dirname(_HERE)


def _vendor_yaml_path() -> str:
    return os.getenv(
        "VENDOR_APIS_YAML",
        os.path.join(_TOOLGEN, "config", "vendor_apis.yaml"),
    )


def _learned_path() -> str:
    return os.getenv(
        "LEARNED_APIS_JSONL",
        os.path.join(_TOOLGEN, "data", "learned_apis.jsonl"),
    )


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RuntimeField:
    """A ConfigField the generated connector should declare."""
    name: str
    required: bool = True
    secret: bool = False
    default: Optional[Any] = None
    description: str = ""
    validation_regex: Optional[str] = None


@dataclass(frozen=True)
class SupportedAuth:
    """One auth method a vendor's API accepts at runtime."""
    method: str
    header_name: str = "Authorization"
    header_prefix: str = ""
    config_keys: tuple = ()
    description: str = ""
    # For ``api_key_query``: the URL query-parameter name the credential rides in
    # (e.g. ``api_token`` → ``?api_token=<token>``). Empty for header methods.
    query_param: str = ""


@dataclass(frozen=True)
class RestResourceSpec:
    """A curated REST API resource for a vendor.

    Pre-defines the correct endpoint path, pagination strategy, and response
    shape so the deterministic REST architect can build accurate ConnectorSpec
    objects without LLM involvement.  Eliminates the hallucinated base_url /
    wrong endpoint / wrong pagination bugs that the LLM pipeline produces for
    poorly-documented APIs.
    """
    name: str                         # snake_case resource name (e.g. "customers")
    endpoint: str                     # exact path (e.g. "/v1/customers")
    method: str = "GET"               # HTTP method (almost always GET for list)
    pagination_type: str = "cursor"   # cursor | offset | page | link
    pagination_param: str = "after"   # query param that advances pages
    limit_param: str = "limit"        # query param for page size
    max_page_size: int = 100          # items per request
    # Response shape hints
    response_data_key: str = ""       # "" = auto-detect; "data", "results", etc.
    cursor_path: str = ""             # dot-path to next cursor: "paging.next.after"
    cursor_mode: str = "response"     # "response" | "last_item_id" (Stripe-style)
    record_is_object: bool = False    # 2xx body IS one record (e.g. /balance) → wrap [obj]
    id_field: str = "id"              # field name for record identity
    # Write support
    supports_create: bool = False
    supports_update: bool = False
    supports_delete: bool = False
    update_method: str = "PUT"        # item-route update verb: "PUT" | "PATCH"
    # Incremental sync
    supports_incremental: bool = False
    incremental_param: str = "updated_since"
    incremental_field: str = "updated_at"
    description: str = ""


@dataclass(frozen=True)
class GraphQLOperationSpec:
    """A curated GraphQL operation pre-defined for a vendor API.

    When the generator runs WITHOUT live introspection (e.g. session fast-path),
    these templates replace the ``_minimal_query_template`` fallback, ensuring
    generated connectors have correct, production-ready query documents from day
    one (proper field selections, edges/node patterns for Relay connections, etc.).
    """
    name: str               # snake_case Python method name (e.g. "products")
    operation_name: str     # camelCase GraphQL field name (e.g. "products")
    operation_type: str     # "query" | "mutation" | "subscription"
    query_template: str     # Full GraphQL document
    description: str = ""
    return_type: Optional[str] = None


@dataclass(frozen=True)
class ApiVariant:
    """One API offered by a vendor (e.g., Admin GraphQL vs Admin REST)."""
    id: str
    name: str
    protocol: str
    endpoint_template: str
    docs_url: Optional[str] = None
    # Direct URL to a machine-readable OpenAPI/Swagger spec. Populated for
    # Tier-3 directory (APIs.guru) entries so selecting one feeds the
    # deterministic spec-first path with zero extra resolution. Empty for
    # curated/learned variants (they carry endpoint_template + presets).
    openapi_spec_url: Optional[str] = None
    auth_preset: Optional[str] = None
    recommended: bool = False
    reason: Optional[str] = None
    runtime_config_fields: List[RuntimeField] = field(default_factory=list)
    supported_auth_methods: List[SupportedAuth] = field(default_factory=list)
    # OAuth provider id when any supported_auth_methods entry is `oauth2`.
    # Threaded into metadata.json so the connection-modal renders the OAuth
    # Connect button alongside the auth-method picker.
    oauth_provider: Optional[str] = None
    # Pre-defined GraphQL operations with correct query templates.
    # Used by the session fast-path to avoid bare ``{ field }`` stubs.
    graphql_operations: List[GraphQLOperationSpec] = field(default_factory=list)
    # Pre-defined REST resources with correct endpoint paths and pagination.
    # Used by the deterministic REST architect to avoid LLM hallucinations
    # (wrong base_url, invented endpoints, wrong pagination params).
    rest_resources: List[RestResourceSpec] = field(default_factory=list)
    # Constant non-credential headers sent on EVERY request — the tier-1
    # analogue of an OpenAPI forced-value header param (e.g. Notion pins
    # ``Notion-Version``). Folded into ConnectorSpec.default_headers by the
    # REST architect; NEVER carries a secret (the auth dispatcher owns those).
    constant_headers: Dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Vendor:
    """A vendor and the APIs it offers."""
    id: str
    display_name: str
    category: str
    apis: List[ApiVariant]
    source_tier: int = 1   # 1=curated YAML, 2=learned

    def get_api(self, api_id: str) -> Optional[ApiVariant]:
        for a in self.apis:
            if a.id == api_id:
                return a
        return None

    def recommended_api(self) -> Optional[ApiVariant]:
        for a in self.apis:
            if a.recommended:
                return a
        return self.apis[0] if self.apis else None


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

# Module-level cache (registry rarely changes during a process lifetime).
_cache_lock = threading.Lock()
_cache: Dict[str, Vendor] = {}
_cache_mtime: float = 0.0
_cache_path: Optional[str] = None


def _parse_runtime_fields(raw: Iterable[Dict[str, Any]] | None) -> List[RuntimeField]:
    out: List[RuntimeField] = []
    for f in raw or []:
        name = (f.get("name") or "").strip()
        if not name:
            continue
        out.append(RuntimeField(
            name=name,
            required=bool(f.get("required", True)),
            secret=bool(f.get("secret", False)),
            default=f.get("default"),
            description=str(f.get("description") or ""),
            validation_regex=f.get("validation_regex"),
        ))
    return out


def _parse_api(api_id_default: str, raw: Dict[str, Any]) -> Optional[ApiVariant]:
    api_id = (raw.get("id") or api_id_default or "").strip()
    name = (raw.get("name") or api_id).strip()
    protocol = (raw.get("protocol") or "").strip().lower()
    endpoint = (raw.get("endpoint_template") or "").strip()

    if not api_id or protocol not in {"rest", "graphql", "openapi"} or not endpoint:
        logger.warning(
            "Skipping malformed api entry: id=%r protocol=%r endpoint=%r",
            api_id, protocol, endpoint,
        )
        return None

    supported_methods = _parse_supported_auth_methods(raw.get("supported_auth_methods"))
    graphql_ops = _parse_graphql_operations(raw.get("graphql_operations"))
    rest_resources = _parse_rest_resources(raw.get("rest_resources"))
    # If oauth_provider isn't declared explicitly but oauth2 is in the
    # supported list, default to the vendor id (set by callers via the
    # outer parser since we don't have it here — leave as None and let
    # the parent loader fill it).
    explicit_provider = raw.get("oauth_provider")
    oauth_provider = str(explicit_provider).strip() if explicit_provider else None

    return ApiVariant(
        id=api_id,
        name=name,
        protocol=protocol,
        endpoint_template=endpoint,
        docs_url=(raw.get("docs_url") or None),
        auth_preset=(raw.get("auth_preset") or None),
        recommended=bool(raw.get("recommended", False)),
        reason=(raw.get("reason") or None),
        runtime_config_fields=_parse_runtime_fields(raw.get("runtime_config_fields")),
        supported_auth_methods=supported_methods,
        oauth_provider=oauth_provider,
        graphql_operations=graphql_ops,
        rest_resources=rest_resources,
        constant_headers=_parse_constant_headers(raw.get("constant_headers")),
    )


def _parse_graphql_operations(raw: Optional[List[Dict[str, Any]]]) -> List[GraphQLOperationSpec]:
    """Parse a ``graphql_operations`` list from the vendor YAML."""
    out: List[GraphQLOperationSpec] = []
    for entry in raw or []:
        if not isinstance(entry, dict):
            continue
        name = (entry.get("name") or "").strip()
        op_name = (entry.get("operation_name") or name).strip()
        op_type = (entry.get("operation_type") or "query").strip().lower()
        query = (entry.get("query_template") or entry.get("query") or "").strip()
        if not name or not query:
            continue
        if op_type not in {"query", "mutation", "subscription"}:
            op_type = "query"
        out.append(GraphQLOperationSpec(
            name=name,
            operation_name=op_name,
            operation_type=op_type,
            query_template=query,
            description=str(entry.get("description") or ""),
            return_type=entry.get("return_type") or None,
        ))
    return out


def _parse_rest_resources(raw: Optional[List[Dict[str, Any]]]) -> List[RestResourceSpec]:
    """Parse a ``rest_resources`` list from the vendor YAML."""
    out: List[RestResourceSpec] = []
    for entry in raw or []:
        if not isinstance(entry, dict):
            continue
        name = (entry.get("name") or "").strip()
        endpoint = (entry.get("endpoint") or "").strip()
        if not name or not endpoint:
            continue
        pagination_type = (entry.get("pagination_type") or "cursor").strip().lower()
        if pagination_type not in {"cursor", "offset", "page", "link", "none"}:
            pagination_type = "cursor"
        cursor_mode = (entry.get("cursor_mode") or "response").strip().lower()
        if cursor_mode not in {"response", "last_item_id"}:
            cursor_mode = "response"
        update_method = (entry.get("update_method") or "PUT").strip().upper()
        if update_method not in {"PUT", "PATCH"}:
            update_method = "PUT"
        out.append(RestResourceSpec(
            name=name,
            endpoint=endpoint,
            method=(entry.get("method") or "GET").strip().upper(),
            pagination_type=pagination_type,
            pagination_param=(entry.get("pagination_param") or "after").strip(),
            limit_param=(entry.get("limit_param") or "limit").strip(),
            max_page_size=int(entry.get("max_page_size") or 100),
            response_data_key=str(entry.get("response_data_key") or "").strip(),
            cursor_path=str(entry.get("cursor_path") or "").strip(),
            cursor_mode=cursor_mode,
            record_is_object=bool(entry.get("record_is_object", False)),
            id_field=str(entry.get("id_field") or "id").strip(),
            supports_create=bool(entry.get("supports_create", False)),
            supports_update=bool(entry.get("supports_update", False)),
            supports_delete=bool(entry.get("supports_delete", False)),
            update_method=update_method,
            supports_incremental=bool(entry.get("supports_incremental", False)),
            incremental_param=str(entry.get("incremental_param") or "updated_since").strip(),
            incremental_field=str(entry.get("incremental_field") or "updated_at").strip(),
            description=str(entry.get("description") or "").strip(),
        ))
    return out


def _parse_constant_headers(raw: Any) -> Dict[str, str]:
    """Parse an api-variant ``constant_headers`` map (header name -> fixed value).

    Only string name/value pairs with a non-empty value survive — these become
    constant ``default_headers`` sent on every request. Never a credential.
    """
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, str] = {}
    for k, v in raw.items():
        key = str(k).strip()
        val = "" if v is None else str(v).strip()
        if key and val:
            out[key] = val
    return out


_VALID_AUTH_METHODS = {"bearer", "api_key", "api_key_query", "basic", "oauth2", "custom_header", "none"}


def vendor_entry_hash(vendor_id: str, api_id: str) -> Optional[str]:
    """Return a sha256 hash of the YAML entry that drives generation.

    Used by audit item #12 (auto-regen on vendor_apis.yaml change). Stored
    in metadata.json at generation time as `source_hash`; comparing
    current hash to stored tells us when a connector is stale and should
    be regenerated.

    Only the fields that affect generation are hashed (endpoint, auth,
    supported_methods, runtime_config_fields, docs_url). Cosmetic fields
    like `display_name`, `recommended`, `reason` are excluded — they're
    UI hints, not generation drivers.
    """
    import hashlib
    vendors = load_vendors()
    vendor = vendors.get(vendor_id)
    if vendor is None:
        return None
    api = vendor.get_api(api_id)
    if api is None:
        return None
    payload: Dict[str, Any] = {
        "vendor_id": vendor.id,
        "api_id": api.id,
        "protocol": api.protocol,
        "endpoint_template": api.endpoint_template,
        "docs_url": api.docs_url,
        "auth_preset": api.auth_preset,
        "oauth_provider": api.oauth_provider,
        "runtime_config_fields": [
            {
                "name": f.name, "required": f.required, "secret": f.secret,
                "default": f.default, "validation_regex": f.validation_regex,
            }
            for f in api.runtime_config_fields
        ],
        "supported_auth_methods": [
            {
                "method": m.method, "header_name": m.header_name,
                "header_prefix": m.header_prefix, "config_keys": list(m.config_keys),
            }
            for m in api.supported_auth_methods
        ],
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def find_stale_connectors(connectors_root: str) -> List[Dict[str, Any]]:
    """Scan generated connectors and return those whose source_hash differs.

    Compares each metadata.json's `source_hash` (recorded at generation)
    to the current vendor_apis.yaml entry hash. Returns the list of stale
    connectors with enough context to drive regeneration:
      [{"connector_id": "shopify-admin-graphql", "vendor_id": "shopify",
        "api_id": "admin-graphql", "stored_hash": "...", "current_hash": "..."}]

    Missing source_hash (older connectors generated before this field
    existed) is treated as stale so they get regenerated under the new
    schema on the next sweep.
    """
    stale: List[Dict[str, Any]] = []
    if not os.path.isdir(connectors_root):
        return stale
    # Each connector's metadata lives in its canonical version dir
    # (versions/<current_version>/metadata.json); discover roots via latest.json.
    for connector_dir in _iter_connector_dirs(connectors_root):
        meta_path = _resolve_current_dir(connector_dir) / "metadata.json"
        if not meta_path.exists():
            continue
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        vendor_id = (meta.get("vendor_id") or "").strip()
        api_id = (meta.get("api_variant_id") or meta.get("api_id") or "").strip()
        if not vendor_id or not api_id:
            continue
        current = vendor_entry_hash(vendor_id, api_id)
        stored = (meta.get("source_hash") or "").strip()
        if current and current != stored:
            stale.append({
                "connector_id": meta.get("connector_type") or connector_dir.name,
                "vendor_id": vendor_id,
                "api_id": api_id,
                "stored_hash": stored or None,
                "current_hash": current,
            })
    return stale


def _parse_supported_auth_methods(raw: Optional[List[Dict[str, Any]]]) -> List[SupportedAuth]:
    out: List[SupportedAuth] = []
    for entry in raw or []:
        if not isinstance(entry, dict):
            continue
        method = (entry.get("method") or "").strip().lower()
        if method not in _VALID_AUTH_METHODS:
            logger.warning("Skipping unknown auth method: %r", method)
            continue
        keys = entry.get("config_keys") or []
        if isinstance(keys, str):
            keys = [keys]
        keys = tuple(str(k).strip().lower() for k in keys if k)
        out.append(SupportedAuth(
            method=method,
            header_name=str(entry.get("header_name") or "Authorization"),
            header_prefix=str(entry.get("header_prefix") or ""),
            config_keys=keys,
            description=str(entry.get("description") or ""),
            query_param=str(entry.get("query_param") or ""),
        ))
    return out


def _parse_vendor(vendor_id: str, raw: Dict[str, Any], tier: int = 1) -> Optional[Vendor]:
    apis_raw = raw.get("apis") or []
    apis: List[ApiVariant] = []
    for entry in apis_raw:
        api = _parse_api(api_id_default="", raw=entry)
        if api is None:
            continue
        # Backfill oauth_provider from vendor id when the API declares oauth2
        # but didn't set an explicit provider. This matches the OAuth handler
        # convention (provider id = vendor slug).
        if api.oauth_provider is None and any(
            sa.method == "oauth2" for sa in api.supported_auth_methods
        ):
            api = replace(api, oauth_provider=vendor_id)
        apis.append(api)
    if not apis:
        return None
    return Vendor(
        id=vendor_id,
        display_name=str(raw.get("display_name") or vendor_id.title()),
        category=str(raw.get("category") or "api_saas"),
        apis=apis,
        source_tier=tier,
    )


def load_vendors(force: bool = False) -> Dict[str, Vendor]:
    """Load (and cache) the curated YAML registry. Reloads if file changed.

    Returns dict {vendor_id: Vendor}. Empty dict if YAML missing or malformed.
    """
    global _cache, _cache_mtime, _cache_path
    path = _vendor_yaml_path()

    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return {}

    with _cache_lock:
        if not force and _cache_path == path and _cache_mtime == mtime and _cache:
            return _cache

        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = yaml.safe_load(f) or {}
        except Exception as e:
            logger.warning("vendor_apis.yaml load failed: %s", e)
            return {}

        out: Dict[str, Vendor] = {}
        for vid, vraw in (raw or {}).items():
            if not isinstance(vraw, dict):
                continue
            v = _parse_vendor(vid, vraw, tier=1)
            if v is not None:
                out[vid] = v

        _cache = out
        _cache_mtime = mtime
        _cache_path = path
        return out


def get_vendor(vendor_id: str, include_learned: bool = True) -> Optional[Vendor]:
    """Resolve a vendor across Tier 1 → Tier 2 (learned)."""
    if not vendor_id:
        return None
    key = vendor_id.strip().lower()

    tier1 = load_vendors().get(key)
    if tier1 is not None:
        return tier1

    if include_learned:
        learned = _load_learned_index().get(key)
        if learned is not None:
            return learned

    return None


def find_vendor_by_host(host: str) -> Optional[Vendor]:
    """The curated (Tier 1) vendor whose API lives at ``host``, or None.

    For a spec whose connector name is not the vendor's (e.g. "t-github" built
    from GitHub's spec): the spec's server host still names the vendor. Exact
    host only, templated hosts skipped, and None when two vendors share it.
    """
    host = (host or "").strip().lower()
    if not host:
        return None
    found: Dict[str, Vendor] = {}
    for vid, v in load_vendors().items():
        for api in v.apis:
            url = urlparse(api.endpoint_template or "")
            if "{" in url.netloc:
                continue
            if (url.hostname or "").lower() == host:
                found[vid] = v
    return next(iter(found.values())) if len(found) == 1 else None


def list_vendors(include_learned: bool = True, query: Optional[str] = None) -> List[Vendor]:
    """List all known vendors. `query` does case-insensitive substring matching
    on vendor id and display name; useful for type-ahead UIs."""
    out = list(load_vendors().values())
    if include_learned:
        out += list(_load_learned_index().values())

    if query:
        q = query.strip().lower()
        out = [
            v for v in out
            if q in v.id.lower() or q in v.display_name.lower()
        ]

    out.sort(key=lambda v: (v.source_tier, v.id))
    return out


# ---------------------------------------------------------------------------
# Tier 2 — learned APIs (append-only JSONL)
# ---------------------------------------------------------------------------

def record_learned_api(
    vendor_id: str,
    display_name: str,
    category: str,
    api: Dict[str, Any],
    source: str = "user_generation",
) -> None:
    """Append a single learned-API record to the JSONL.

    Format per line:
      {
        "ts": iso8601,
        "vendor_id": "...",
        "display_name": "...",
        "category": "...",
        "source": "user_generation" | "verify_drift" | ...,
        "api": { ...ApiVariant fields... }
      }

    Append is best-effort; failure does not raise. After append, triggers
    a size-gated compaction so the file doesn't grow unbounded over time.
    """
    if not vendor_id or not api:
        return
    path = _learned_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    except OSError:
        pass

    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "vendor_id": vendor_id.strip().lower(),
        "display_name": display_name or vendor_id,
        "category": category or "api_saas",
        "source": source,
        "api": api,
    }
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, separators=(",", ":")) + "\n")
    except OSError as e:
        logger.warning("learned_apis append failed (%s): %s", path, e)
        return

    # Best-effort compaction. Cheap when below threshold (single stat()).
    try:
        compact_learned_apis_if_needed(path)
    except Exception as e:
        # Never fail an append because compaction had a hiccup.
        logger.debug("compact_learned_apis_if_needed failed: %s", e)


# Tunable size threshold. 5 MB is enough to hold tens of thousands of
# entries before compaction kicks in, but small enough that compaction
# stays under a second on a cold disk.
LEARNED_APIS_MAX_BYTES = int(os.getenv("LEARNED_APIS_MAX_BYTES", str(5 * 1024 * 1024)))


def compact_learned_apis_if_needed(path: Optional[str] = None) -> Optional[Dict[str, int]]:
    """Compact the learned-APIs JSONL when it grows past the size threshold.

    Compaction de-duplicates by (vendor_id, api.id) keeping the latest
    record (by line order in the file) and rotates older snapshots to
    `learned_apis.<UTC-date>.jsonl` next to the live file. Idempotent —
    safe to call from any append path.

    Returns a stats dict {"before": N, "after": N} when compaction ran,
    or None when the file is below threshold / missing.
    """
    p = path or _learned_path()
    try:
        if not os.path.exists(p):
            return None
        if os.path.getsize(p) < LEARNED_APIS_MAX_BYTES:
            return None
    except OSError:
        return None

    # Parse + dedupe in memory. Keep last write per (vendor_id, api.id).
    by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    total = 0
    try:
        with open(p, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                total += 1
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                vid = (rec.get("vendor_id") or "").strip().lower()
                api = rec.get("api") or {}
                aid = (api.get("id") or "").strip().lower()
                if not vid or not aid:
                    continue
                by_key[(vid, aid)] = rec
    except OSError as e:
        logger.warning("compact_learned_apis read failed (%s): %s", p, e)
        return None

    # Rotate the original before overwriting; gives operators an offline
    # copy if a regression is suspected.
    rotated = f"{p}.{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.bak"
    try:
        os.replace(p, rotated)
    except OSError as e:
        logger.warning("compact_learned_apis rotate failed (%s): %s", p, e)
        return None

    try:
        with open(p, "w", encoding="utf-8") as f:
            for rec in by_key.values():
                f.write(json.dumps(rec, separators=(",", ":")) + "\n")
    except OSError as e:
        logger.warning("compact_learned_apis write failed (%s): %s", p, e)
        # Best-effort restore so we don't lose data.
        try:
            os.replace(rotated, p)
        except OSError:
            pass
        return None

    logger.info(
        "learned_apis compacted: %d lines → %d unique (rotated to %s)",
        total, len(by_key), rotated,
    )
    return {"before": total, "after": len(by_key)}


def _load_learned_index() -> Dict[str, Vendor]:
    """Build a Vendor index from the JSONL.

    De-duplication: keys are vendor_id. Records are merged by api.id, with
    later records winning. Vendors with at least 1 valid api are returned.
    """
    path = _learned_path()
    if not os.path.exists(path):
        return {}

    raw_by_vendor: Dict[str, Dict[str, Any]] = {}
    api_by_vendor: Dict[str, Dict[str, ApiVariant]] = {}

    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                vid = (rec.get("vendor_id") or "").strip().lower()
                if not vid:
                    continue
                raw_by_vendor.setdefault(vid, {
                    "display_name": rec.get("display_name") or vid,
                    "category": rec.get("category") or "api_saas",
                })
                api_raw = rec.get("api") or {}
                api = _parse_api(api_id_default=api_raw.get("id", ""), raw=api_raw)
                if api is not None:
                    api_by_vendor.setdefault(vid, {})[api.id] = api
    except OSError as e:
        logger.warning("learned_apis read failed (%s): %s", path, e)
        return {}

    out: Dict[str, Vendor] = {}
    for vid, meta in raw_by_vendor.items():
        apis = list(api_by_vendor.get(vid, {}).values())
        if not apis:
            continue
        out[vid] = Vendor(
            id=vid,
            display_name=meta["display_name"],
            category=meta["category"],
            apis=apis,
            source_tier=2,
        )
    return out


# ---------------------------------------------------------------------------
# Serialisation helpers (for HTTP responses)
# ---------------------------------------------------------------------------

def vendor_to_json(v: Vendor) -> Dict[str, Any]:
    return {
        "id": v.id,
        "display_name": v.display_name,
        "category": v.category,
        "source_tier": v.source_tier,
        "apis": [
            {
                "id": a.id,
                "name": a.name,
                "protocol": a.protocol,
                "endpoint_template": a.endpoint_template,
                "docs_url": a.docs_url,
                "openapi_spec_url": a.openapi_spec_url,
                "auth_preset": a.auth_preset,
                "recommended": a.recommended,
                "reason": a.reason,
                "runtime_config_fields": [
                    {
                        "name": rf.name,
                        "required": rf.required,
                        "secret": rf.secret,
                        "default": rf.default,
                        "description": rf.description,
                        "validation_regex": rf.validation_regex,
                    } for rf in a.runtime_config_fields
                ],
                "supported_auth_methods": [
                    {
                        "method": sa.method,
                        "header_name": sa.header_name,
                        "header_prefix": sa.header_prefix,
                        "config_keys": list(sa.config_keys),
                        "description": sa.description,
                    } for sa in a.supported_auth_methods
                ],
                "constant_headers": dict(a.constant_headers),
                "graphql_operations": [
                    {
                        "name": go.name,
                        "operation_name": go.operation_name,
                        "operation_type": go.operation_type,
                        "query_template": go.query_template,
                        "description": go.description,
                        "return_type": go.return_type,
                    } for go in a.graphql_operations
                ],
                "rest_resources": [
                    {
                        "name": rr.name,
                        "endpoint": rr.endpoint,
                        "method": rr.method,
                        "pagination_type": rr.pagination_type,
                        "pagination_param": rr.pagination_param,
                        "limit_param": rr.limit_param,
                        "max_page_size": rr.max_page_size,
                        "response_data_key": rr.response_data_key,
                        "cursor_path": rr.cursor_path,
                        "cursor_mode": rr.cursor_mode,
                        "id_field": rr.id_field,
                        "supports_create": rr.supports_create,
                        "supports_update": rr.supports_update,
                        "supports_delete": rr.supports_delete,
                        "update_method": rr.update_method,
                        "supports_incremental": rr.supports_incremental,
                        "incremental_param": rr.incremental_param,
                        "incremental_field": rr.incremental_field,
                        "description": rr.description,
                    } for rr in a.rest_resources
                ],
            } for a in v.apis
        ],
    }


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------

def _reset_cache_for_tests() -> None:
    """Clear caches so tests with custom fixture YAML files load cleanly."""
    global _cache, _cache_mtime, _cache_path
    with _cache_lock:
        _cache = {}
        _cache_mtime = 0.0
        _cache_path = None
