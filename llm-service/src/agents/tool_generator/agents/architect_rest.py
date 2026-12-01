"""
Deterministic REST architect — converts a `GenerationContract` (enriched with
vendor `RestResourceSpec` data from `vendor_apis.yaml`) into a fully-formed
`ConnectorSpec` for REST API connectors.

This module is the REST counterpart to `architect_graphql.py`. It is PURELY
deterministic — no LLM calls whatsoever. All endpoint paths, pagination
strategies, response shapes, and auth configurations come from:

  1. ``contract.metadata["vendor_rest_resources"]``  — injected by the
     session fast-path from `vendor_apis.yaml` `rest_resources` entries, or
  2. ``contract.facts[Dimension.OPERATIONS]``  — synthesised by the upstream
     `ResourceSynthesizer` from Context7 docs, or
  3. A single catch-all resource derived from the base_url path, as last resort.

This eliminates the LLM hallucination bugs that the old `architect.py` had:
  - Wrong ``base_url`` (e.g. ``http://localhost:9999``)
  - Invented endpoint paths (``/v2/customers`` instead of ``/v1/customers``)
  - Wrong pagination params / cursor extraction paths
  - Wrong ``has_more`` logic for Stripe-style last-item-id cursors

VERSION: 1.0.0
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from schemas.contract import Dimension, GenerationContract

from ._helpers import get_str as _get_str, preset_to_header as _preset_to_header
from schemas.spec import (
    AuthConfig,
    CredentialHeader,
    AuthType,
    ConfigField,
    ConnectorCategory,
    ConnectorSpec,
    OperationConfig,
    OperationType,
    ParameterDefinition,
    ParameterType,
    Protocol,
    ResourceConfig,
    SupportedAuthMethod,
)

try:
    from utils.auth_inferrer import registered_oauth_provider
except ImportError:  # pragma: no cover - import-context fallback
    from ..utils.auth_inferrer import registered_oauth_provider

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Required core operations (same as GraphQL architect)
# ---------------------------------------------------------------------------

_REQUIRED_CORE_OPS = (
    ("test_connection",  "Test connectivity to the API"),
    ("validate_config",  "Validate connection configuration"),
    ("discover_schema",  "Discover available resources and their schemas"),
    ("get_capabilities", "Return connector capabilities"),
)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def _detect_write_content_type(contract: GenerationContract) -> str:
    """Connector-level write-body encoding from the OpenAPI requestBody media types.

    Some APIs accept ONLY ``application/x-www-form-urlencoded`` on writes and ignore
    a JSON body (Twilio classic → 400 "A 'To' number is required"; Stripe). Returns
    ``"form"`` ONLY when a write endpoint declares form encoding AND no write
    endpoint declares a JSON body — i.e. the API is unanimously form. A mixed or
    JSON API keeps the safe ``"json"`` default (bodyless writes are ignored). Whole-
    API uniformity is the norm, so a single connector-level flag is sufficient and
    avoids threading a per-resource flag through every write call.
    """
    summary = (getattr(contract, "metadata", None) or {}).get("operations_summary") or {}
    endpoints = summary.get("endpoints") or []
    saw_form = False
    for ep in endpoints:
        if not isinstance(ep, dict):
            continue
        if (ep.get("method") or "").upper() not in ("POST", "PUT", "PATCH"):
            continue
        wct = (ep.get("write_content_type") or "none").lower()
        if wct == "form":
            saw_form = True
        elif wct == "json":
            return "json"  # any JSON-bodied write → not unanimously form
    return "form" if saw_form else "json"


def build_rest_spec(
    contract: GenerationContract,
    *,
    connector_name: Optional[str] = None,
    display_name: Optional[str] = None,
    description: str = "",
) -> ConnectorSpec:
    """Build a deterministic `ConnectorSpec` for a REST API connector.

    Uses curated ``vendor_rest_resources`` from contract metadata (injected by
    the session fast-path from vendor_apis.yaml) when available. Falls back to
    operation names from contract facts, and finally to a single generic resource.

    Args:
        contract: Confirmed discovery contract (must have can_generate=True).
        connector_name: Snake_case connector identifier (defaults to contract.api_name).
        display_name: Human-readable display name.
        description: Free-text description.

    Returns:
        A fully-formed ConnectorSpec with Protocol.REST.

    Raises:
        ValueError: If the contract is missing required facts (base_url).
    """
    name = (connector_name or contract.api_name).strip().lower().replace(" ", "_")
    if not name:
        raise ValueError("connector_name or contract.api_name required")

    base_url = _get_str(contract, Dimension.BASE_URL) or ""
    if not base_url:
        raise ValueError("contract is missing base_url; cannot build REST spec")

    auth = _build_auth_config(contract)
    config_fields = _build_config_fields(contract)
    # F8 — surface base_url as an editable, defaulted field so self-hosted OSS
    # connections can point at the user's own instance (runtime already honours it).
    config_fields = _merge_base_url_config_field(config_fields, base_url)
    resources = _build_resources(contract)
    config_fields = _merge_path_param_fields(config_fields, resources)
    default_headers, header_config_keys = _aggregate_default_headers(contract, auth)
    config_fields = _merge_header_config_fields(config_fields, header_config_keys)
    # F7 — the spec declared no securityScheme and no auth signal was recovered,
    # so auth is `none` from spec-SILENCE. The connector still needs an (optional)
    # place to enter a credential — an auth-guarded API whose spec merely omitted
    # its scheme (Metabase) authenticates once the user pastes a key; a genuinely
    # public API leaves it blank and behaves identically.
    auth_undetermined = bool(
        auth.type == AuthType.NONE and contract.metadata.get("auth_undetermined")
    )
    # Surface the credential the connection actually needs (access_token /
    # api_key / username+password) so the UI has somewhere to enter it. Without
    # this, a spec-derived OAuth2/Bearer/API-key connector renders an empty
    # configuration_schema and can never authenticate.
    config_fields = _merge_auth_config_fields(config_fields, auth, auth_undetermined)
    _gate_auth_credentials(config_fields, auth, bool(contract.metadata.get("openapi_auth_required")))
    operations = _build_operations(resources)
    _cap_metadata, _cap_warnings = _resource_cap_info(contract, resources)

    spec = ConnectorSpec(
        name=name,
        display_name=display_name or contract.api_name.title(),
        description=description or f"REST connector for {contract.api_name}",
        category=ConnectorCategory.API_SAAS,
        protocol=Protocol.REST,
        base_url=base_url,
        auth=auth,
        config_fields=config_fields,
        resources=resources,
        operations=operations,
        supports_source=True,
        supports_destination=_has_write_resources(resources),
        destination_modes=_destination_modes(resources),
        default_headers=default_headers,
        header_config_keys=header_config_keys,
        write_content_type=_detect_write_content_type(contract),
        auth_undetermined=auth_undetermined,
        metadata=_cap_metadata,
        qa_warnings=_cap_warnings or None,
    )
    return spec


def _resource_cap_info(
    contract: GenerationContract, resources: List[ResourceConfig]
) -> Tuple[Dict[str, Any], List[str]]:
    """Return ``(spec.metadata, qa_warnings)`` surfacing the F14 resource-cap
    truncation — the dropped resource names (programmatic) plus a human-readable
    warning (rendered into metadata.json ``qa_warnings``) — so a large-API
    connector never silently omits ~90% of its collections."""
    meta: Dict[str, Any] = {
        "resource_count": len(resources),
        "generated_by": "architect_rest",
    }
    warnings: List[str] = []
    dropped = contract.metadata.get("resource_cap_dropped") or []
    if dropped:
        original = contract.metadata.get("resource_cap_original_count") or (
            len(resources) + len(dropped)
        )
        meta["resource_cap_original_count"] = original
        meta["resource_cap_dropped"] = dropped
        preview = ", ".join(dropped[:15]) + (" …" if len(dropped) > 15 else "")
        operations = (contract.metadata.get("operations_summary") or {}).get("total")
        ranked_from = (
            f", ranked across all {operations:,} operations in the spec"
            if isinstance(operations, int) and operations > 0 else ""
        )
        warnings.append(
            f"Included {len(resources):,} of {original:,} resources (capped at "
            f"{_MAX_RESOURCES:,}){ranked_from}; {len(dropped):,} were dropped: "
            f"{preview}. Raise MCP_MAX_RESOURCES to include more."
        )
    return meta, warnings


# ---------------------------------------------------------------------------
# Resource building
# ---------------------------------------------------------------------------

# Cap on the number of resources emitted for a single connector. Huge specs
# (jira ~200 ops, datadog ~168, authentik ~587) otherwise explode into 100s of
# resources, bloating the generated connector + its discover_schema output.
# We keep the RANKED top collections (see _cap_and_rank_resources), round-robin
# across namespaces so no whole family is wiped, and SURFACE the dropped set to
# the user (F14) — never a silent cap. Overridable via MCP_MAX_RESOURCES.
try:
    _MAX_RESOURCES = max(1, int(os.getenv("MCP_MAX_RESOURCES") or 40))
except (TypeError, ValueError):
    _MAX_RESOURCES = 40


# What a resource's spec says beyond its ResourceConfig, for the cut:
# (shape tier, operations under it). Tier 0 = its list GET returns an array of
# records, 1 = the spec does not say, 2 = a scalar, map or single object.
RankHints = Dict[int, Tuple[int, int]]
_NO_HINT = (1, 0)


def _resource_rank_key(rc: "ResourceConfig", hints: Optional[RankHints] = None) -> tuple:
    """Sort key: best (kept) resources sort FIRST.

    Preference order (a resource is 'better' the more syncable + top-level it is):
      1. list-capable collections (supports_list) — the syncable resources.
      2. a list of records over a reply that is not one (GitHub /zen, /emojis).
      3. more spec operations under it — the API's main objects (a repo's
         issues and pulls) over side lists (its hooks).
      4. full-CRUD / writable resources over read-only sub-resources.
      5. shallow / top-level paths (fewer '/' segments) — canonical collections
         over deep-nested sub-resources.
      6. name (alphabetical) — stable, deterministic tie-break.
    """
    depth = len([s for s in (rc.endpoint or "").split("/") if s])
    crud = -(
        int(bool(rc.supports_create))
        + int(bool(rc.supports_update))
        + int(bool(rc.supports_delete))
    )
    tier, fanout = (hints or {}).get(id(rc), _NO_HINT)
    return (0 if rc.supports_list else 1, tier, -fanout, crud, depth, rc.name or "")


def _rank_hints(resources: Dict[str, "ResourceConfig"], spec_endpoints: List[dict]) -> RankHints:
    """Shape tier and fan-out of each resource ``_spec_resources`` built from
    ``spec_endpoints`` (keyed by grouping key, as it returns them)."""
    shape: Dict[str, Any] = {}
    keys: List[str] = []
    for ep in spec_endpoints:
        if (ep.get("method") or "").upper() != "GET":
            continue  # writes count admin objects (runners, secrets) as main ones
        key = _grouping_key(ep)
        if key:
            keys.append(key)
        shape.setdefault(ep.get("path") or "", (ep.get("record_hint") or {}).get("records_array"))
    hints: RankHints = {}
    for key, rc in resources.items():
        records = shape.get(rc.endpoint or "")
        tier = 0 if records is True else 2 if records is False else 1
        fanout = sum(1 for k in keys if k == key or k.startswith(key.rstrip("/") + "/"))
        hints[id(rc)] = (tier, fanout)
    return hints


def _resource_namespace(rc: "ResourceConfig") -> str:
    """Top-level path namespace of a resource (``/api/v3/providers/oauth2`` →
    ``providers``), skipping ``api``/``rest``/``v{N}`` prefixes. Used to keep
    the cap from wiping an entire object family off a large uniform API."""
    segs = [s for s in (rc.endpoint or "").lstrip("/").split("/")
            if s and not s.startswith("{")]
    i = 0
    while i < len(segs) - 1 and (
        segs[i].lower() in {"api", "rest"} or re.fullmatch(r"v\d+", segs[i].lower())
    ):
        i += 1
    return segs[i].lower() if i < len(segs) else (rc.name or "")


def _cap_and_rank_resources(
    resources: List["ResourceConfig"], *, source: str = "spec",
    hints: Optional[RankHints] = None,
) -> Tuple[List["ResourceConfig"], List[str]]:
    """Rank + cap resources at _MAX_RESOURCES; return ``(kept, dropped_names)``.

    Ranking prefers list-capable, full-CRUD, top-level collections. When the set
    exceeds the cap we ROUND-ROBIN across top-level namespaces so a large uniform
    API (authentik 587 paths) keeps at least the top collection of EVERY family
    instead of an alphabetical prefix that silently wipes whole namespaces
    (providers/sources/policies). The dropped names are RETURNED so the caller can
    surface them in metadata + qa_warnings (F14 — never a silent cap).

    The round-robin runs over list-capable resources FIRST and only then over the
    rest, so a get-by-id or write-only resource of one family never displaces a
    syncable collection of another (ClickUp: ``folder``/``goal``/``view`` by-id
    resources took the slots of ``GET /v2/team/{team_id}/task`` — the workspace's
    tasks).

    With ``hints`` the list-capable resources split further by shape: lists of
    records first, then the ones the spec does not describe, then replies that
    are not records. GitHub's /zen, /emojis and /octocat took slots from a
    repo's issues and pulls (2026-10-06)."""
    if len(resources) <= _MAX_RESOURCES:
        return list(resources), []
    ranked = sorted(resources, key=lambda rc: _resource_rank_key(rc, hints))
    namespaces = {_resource_namespace(rc) for rc in ranked}
    shape = {id(rc): (hints or {}).get(id(rc), _NO_HINT)[0] for rc in ranked}
    kept: List["ResourceConfig"] = []
    for tier in (
        *([rc for rc in ranked if rc.supports_list and shape[id(rc)] == t] for t in (0, 1, 2)),
        [rc for rc in ranked if not rc.supports_list],
    ):
        groups: Dict[str, List["ResourceConfig"]] = {}
        for rc in tier:
            groups.setdefault(_resource_namespace(rc), []).append(rc)
        queues = [list(v) for v in groups.values()]
        if hints is not None:
            # One per namespace, then the rest by rank: further round-robin
            # rounds gave GitHub's `repos` (half its operations) 3 of 40 slots,
            # so a repo's commits lost to the second resource of every family.
            firsts = [q[0] for q in queues][: _MAX_RESOURCES - len(kept)]
            first_ids = {id(rc) for rc in firsts}
            kept.extend(firsts)
            rest = [rc for rc in tier if id(rc) not in first_ids]
            kept.extend(rest[: max(0, _MAX_RESOURCES - len(kept))])
            continue
        while len(kept) < _MAX_RESOURCES and queues:
            for q in queues:
                kept.append(q.pop(0))
                if len(kept) >= _MAX_RESOURCES:
                    break
            queues = [q for q in queues if q]
    kept_ids = {id(r) for r in kept}
    dropped = [r.name for r in ranked if id(r) not in kept_ids]
    logger.warning(
        "architect_rest: %s produced %d resources; capping (truncating) to the "
        "top %d ranked collections (round-robin across %d namespaces). Dropped %d "
        "lower-ranked resources: %s",
        source, len(resources), _MAX_RESOURCES, len(namespaces), len(dropped),
        ", ".join(dropped[:20]) + (" ..." if len(dropped) > 20 else ""),
    )
    return kept, dropped


# Operations a spec may have and still be passed on whole. A larger spec is
# ranked first and only its top resources' endpoints are passed on: the whole
# list rides the discovery session in Redis and every discover response (a
# 13,800-operation spec's endpoint list is ~4.4 MB, its top 40 resources' ~0.2 MB).
SPEC_SUMMARY_MAX_OPERATIONS = 500


def select_spec_endpoints(spec_endpoints: List[dict]) -> Tuple[List[dict], List[str]]:
    """Rank every resource of a large spec, then keep only the endpoints of the
    ones the connector gets. Returns ``(endpoints, dropped_names)``.

    A spec of at most SPEC_SUMMARY_MAX_OPERATIONS endpoints comes back whole,
    ``dropped_names`` empty. A larger one is grouped and ranked here exactly as
    ``_build_resources`` ranks it: ``endpoints`` are the kept resources'
    endpoints and the write actions under them, in spec order, with each path
    param in its API-wide spelling; ``dropped_names`` are the resources ranked
    out. ``_build_resources`` rebuilds the same resources from ``endpoints``
    and caps nothing more. Cutting the list in spec order instead built a large
    API's connector from whatever it listed first
    (KI-GENERATOR-500-OPERATION-CUTOFF)."""
    if len(spec_endpoints) <= SPEC_SUMMARY_MAX_OPERATIONS:
        return list(spec_endpoints), []
    canonical = _with_canonical_path_params(spec_endpoints)
    resources, actions = _spec_resources(canonical)
    kept, dropped = _cap_and_rank_resources(
        list(resources.values()),
        source=f"OpenAPI spec ({len(spec_endpoints):,} operations)",
        hints=_rank_hints(resources, canonical),
    )
    kept_ids = {id(rc) for rc in kept}
    keys = {key for key, rc in resources.items() if id(rc) in kept_ids}
    keys |= {key for key, parent in actions.items() if parent in keys}
    return [ep for ep in canonical if _grouping_key(ep) in keys], dropped


def _build_resources(contract: GenerationContract) -> List[ResourceConfig]:
    """Build ResourceConfig list from vendor-curated data or contract facts."""
    # 1. Vendor-curated resources (best quality — from vendor_apis.yaml)
    vendor_resources: List[dict] = contract.metadata.get("vendor_rest_resources") or []
    if vendor_resources:
        out = []
        for vr in vendor_resources:
            rc = _resource_from_dict(vr)
            if rc is not None:
                out.append(rc)
        if out:
            logger.info(
                "architect_rest: using %d vendor-curated resources from metadata",
                len(out),
            )
            return out

    # 2. OpenAPI spec endpoints (next-best signal — the docs are authoritative).
    # Group endpoints by resource path so we can derive
    # supports_list/get/create/update/delete from real HTTP verbs the spec
    # declares. Generic: works for any API with a discoverable OpenAPI spec
    # (Petstore, Stripe, HubSpot, Twilio, Square, GitHub REST, etc.).
    summary = contract.metadata.get("operations_summary") or {}
    spec_endpoints: List[dict] = summary.get("endpoints") or []
    if spec_endpoints:
        canonical = _with_canonical_path_params(spec_endpoints)
        resources, _actions = _spec_resources(canonical)
        out = list(resources.values())
        if out:
            out, _dropped = _cap_and_rank_resources(
                out, source="OpenAPI spec endpoints",
                hints=_rank_hints(resources, canonical),
            )
            # A spec over SPEC_SUMMARY_MAX_OPERATIONS reaches here already
            # ranked: the discoverer passed on only its top resources'
            # endpoints and recorded the rest (select_spec_endpoints).
            _dropped = _dropped + list(summary.get("resources_dropped") or [])
            if _dropped:
                # F14 — surface the truncation so it isn't a silent cap the
                # user only discovers at pipeline-wiring time.
                contract.metadata["resource_cap_dropped"] = _dropped
                contract.metadata["resource_cap_original_count"] = len(out) + len(_dropped)
            logger.info(
                "architect_rest: derived %d resources from OpenAPI spec endpoints "
                "(%d of %s spec endpoints)",
                len(out), len(spec_endpoints), summary.get("total", len(spec_endpoints)),
            )
            return out

    # 3. Operations fact from contract (ResourceSynthesizer output — names only)
    ops_fact = contract.get(Dimension.OPERATIONS)
    if ops_fact and ops_fact.is_present:
        raw_ops = ops_fact.value or []
        out = []
        for op in raw_ops:
            if isinstance(op, dict):
                rc = _resource_from_dict(op)
            elif isinstance(op, str) and op:
                # Plain resource name — build a minimal ResourceConfig
                rc = _minimal_resource(op)
            else:
                rc = None
            if rc is not None:
                out.append(rc)
        if out:
            logger.info(
                "architect_rest: using %d resources from contract OPERATIONS fact",
                len(out),
            )
            return out

    # 4. Last resort: single resource from base_url tail
    base_url = _get_str(contract, Dimension.BASE_URL) or ""
    fallback_name = _infer_resource_name(base_url, contract.api_name)
    rc = _minimal_resource(fallback_name)
    logger.info(
        "architect_rest: falling back to single resource %r (no curated data)", fallback_name
    )
    return [rc]


# ---------------------------------------------------------------------------
# Spec-endpoint → ResourceConfig
# ---------------------------------------------------------------------------


# Path template variable matcher: `/pet/{petId}` → strip `{petId}` segment.
_PATH_VAR_RE = re.compile(r"/\{[^/{}]+\}")


def _resource_path_for_endpoint(path: str) -> str:
    """Collapse an OpenAPI path to its resource (collection) GROUPING KEY.

    `/pet`             → `/pet`
    `/pet/{petId}`     → `/pet`
    `/pet/findByStatus`→ `/pet/findByStatus`  (action endpoint stays distinct)
    `/store/order/{id}`→ `/store/order`

    NOTE: this strips ALL `{param}` segments and is used ONLY as the grouping
    key + the basis for the resource NAME (so `/repos/{owner}/{repo}/commits`
    groups + names as `repos_commits`). The real request path template — which
    MUST keep interior params — is computed separately by `_endpoint_template`.
    """
    cleaned = _PATH_VAR_RE.sub("", path or "")
    cleaned = cleaned.rstrip("/")
    return cleaned or "/"


def _grouping_key(ep: dict) -> Optional[str]:
    """The resource group a spec endpoint belongs to; None for one without a
    path or method (never grouped)."""
    path = (ep.get("path") or "").strip()
    method = (ep.get("method") or "").strip()
    return _resource_path_for_endpoint(path) if path and method else None


# Extracts ordered {placeholder} names from a path template.
_PATH_PARAM_NAME_RE = re.compile(r"\{([^/{}]+)\}")


def _endpoint_template(path: str) -> str:
    """The request path template for a resource, preserving ALL `{param}`
    segments — interior (`/repos/{owner}/{repo}/commits`) AND a meaningful
    trailing one (`/me/top/{type}`).

    The caller passes the COLLECTION GET's own path. The grouping step
    (`_group_endpoints_by_resource`) already prefers the collection GET over a
    fetch-by-id GET, so this path is the correct list template — no stripping
    needed (stripping a trailing param would break the #266 {param}-tail rescue
    for Spotify `/me/top/{type}` / GitLab `/projects/search/{query}`).
    """
    return (path or "").rstrip("/") or "/"


def _path_params_of(template: str) -> List[str]:
    """Ordered, de-duplicated {placeholder} names in a path template."""
    seen: List[str] = []
    for name in _PATH_PARAM_NAME_RE.findall(template or ""):
        if name not in seen:
            seen.append(name)
    return seen


# Path-param tokens that identify a single RECORD (an item id) rather than a
# required list SELECTOR.
_ID_TOKEN_SUFFIXES = {"id", "gid", "key", "uid", "uuid", "guid"}


def _is_id_like_param(name: str) -> bool:
    """True when a path-param name denotes a record identifier (`id`, `gid`,
    `petId`, `team_gid`, `issueIdOrKey`) rather than a selector (`type`,
    `query`, `format`). Tokenizes camelCase + snake_case and checks the last
    token."""
    n = (name or "").strip()
    if not n:
        return False
    tokens = [t for t in re.split(r"[_\-]|(?<=[a-z0-9])(?=[A-Z])", n) if t]
    last = tokens[-1].lower() if tokens else ""
    return last in _ID_TOKEN_SUFFIXES or n.lower() in _ID_TOKEN_SUFFIXES


def _collapse_trailing_item_id(
    endpoint: str, path_params: List[str],
) -> "tuple[str, List[str]]":
    """Collapse a trailing ``/{id-like}`` segment to the parent collection so the
    stored ``endpoint`` is the COLLECTION path.

    The item routes append ``f"/{record_id}"`` and create POSTs to ``endpoint``;
    if the endpoint itself already ends in the item id placeholder (Asana's only
    ``/teams`` route is ``GET /teams/{team_gid}``) those build
    ``/teams/{team_gid}/<id>`` / POST ``/teams/{team_gid}`` with an UNBOUND
    ``{team_gid}`` → ValueError before any request. A trailing NON-id selector
    (Spotify ``/me/top/{type}``, GitLab ``/projects/search/{query}``) is required
    to reach the list and is preserved — the #266 {param}-tail rescue.

        ``/teams/{team_gid}``                  → ``/teams``          (drop team_gid)
        ``/pets/{petId}``                      → ``/pets``           (drop petId)
        ``/me/top/{type}``                     → unchanged  (selector, not an id)
        ``/repos/{owner}/{repo}/commits/{sha}``→ unchanged  (``sha`` is not an
            id-like SUFFIX — the heuristic only collapses names ending in
            id/gid/key/uid/uuid/guid, so bare domain identifiers are kept)
        ``/repos/{owner}/{repo}/commits``      → unchanged  (no trailing param)
        ``/{id}``                              → unchanged  (no collection to fall back to)
    """
    segs = [s for s in (endpoint or "").strip("/").split("/") if s]
    if len(segs) < 2:
        return endpoint, path_params
    m = re.fullmatch(r"\{([^/{}]+)\}", segs[-1])
    if not m:
        return endpoint, path_params
    pname = m.group(1)
    if not _is_id_like_param(pname):
        return endpoint, path_params
    collapsed = "/" + "/".join(segs[:-1])
    remaining = [p for p in (path_params or []) if p != pname]
    return collapsed, remaining


def _readable_ancestor(
    resource_path: str, kept: Dict[str, "ResourceConfig"],
) -> Optional[str]:
    """The grouping key of the longest kept (GET-bearing) collection that is a
    path ancestor of `resource_path` (e.g. '/goals' for '/goals/addFollowers',
    '/repos/actions/runs' for '/repos/actions/runs/rerun'). None when the write
    bucket is an orphan (no readable parent — destination-only / singular-create).
    """
    best_key: Optional[str] = None
    rp = (resource_path or "").rstrip("/")
    for key in kept:
        k = (key or "").rstrip("/")
        if k and k != rp and rp.startswith(k + "/"):
            if best_key is None or len(k) > len(best_key):
                best_key = key
    return best_key


def _route_shape(path: str) -> str:
    """A route with its placeholder NAMES erased (``/a/{x}/b/{y}`` → ``/a/{}/b/{}``),
    so the route the generated code calls can be compared with a declared one."""
    return _PATH_PARAM_NAME_RE.sub("{}", (path or "").rstrip("/"))


def _ends_in_param(path: str) -> bool:
    """True for a route whose last segment is a placeholder (an item route)."""
    return (path or "").rstrip("/").endswith("}")


def _with_canonical_path_params(spec_endpoints: List[dict]) -> List[dict]:
    """One spelling per path param across the API (copies; never mutates).

    ClickUp spells the workspace param ``{team_id}`` on 19 routes and
    ``{team_Id}`` on 4; the generated code binds a placeholder by EXACT name from
    the connection config, so the 4 routes (incl. GET /v2/team/{team_Id}/task —
    the workspace's tasks) were unreachable with a ``team_id`` config. Names that
    differ only in case are folded to the most frequent spelling (tie → the
    lower-case one, then first seen). Placeholder names never reach the wire, so
    renaming one cannot change a request.
    """
    counts: Dict[str, Dict[str, int]] = {}
    for ep in spec_endpoints:
        for name in _PATH_PARAM_NAME_RE.findall(ep.get("path") or ""):
            spellings = counts.setdefault(name.lower(), {})
            spellings[name] = spellings.get(name, 0) + 1
    rename: Dict[str, str] = {}
    for low, spellings in counts.items():
        if len(spellings) > 1:
            # max() keeps the FIRST maximal key; dicts keep first-seen order.
            canon = max(spellings, key=lambda s: (spellings[s], s == low))
            rename.update({s: canon for s in spellings if s != canon})
    if not rename:
        return spec_endpoints
    out: List[dict] = []
    for ep in spec_endpoints:
        path = ep.get("path") or ""
        new = _PATH_PARAM_NAME_RE.sub(
            lambda m: "{" + rename.get(m.group(1), m.group(1)) + "}", path
        )
        out.append(ep if new == path else {**ep, "path": new})
    return out


def _group_endpoints_by_resource(
    spec_endpoints: List[dict],
) -> Dict[str, Dict[str, dict]]:
    """Group spec endpoints by collection path → {METHOD: endpoint_dict}.

    Returns {resource_path: {method_upper: endpoint_dict, ...}} keyed by
    the collection root; path-variable endpoints (`/pet` and `/pet/{id}`)
    merge into the same resource. Per verb it keeps the route the generated
    code would call for it: GET and POST the COLLECTION route (list / create
    call ``endpoint``), PUT/PATCH/DELETE the ITEM route (``endpoint/{id}``);
    ties keep a hinted GET, then the first seen. When a bucket has both a
    collection GET and the item GET under it, the item one is kept as
    ``GET_ITEM`` so get-by-id is still known to be declared.
    """
    routes: Dict[str, Dict[str, List[dict]]] = {}
    for ep in spec_endpoints:
        resource_path = _grouping_key(ep)
        if resource_path is None:
            continue
        method = (ep.get("method") or "").strip().upper()
        routes.setdefault(resource_path, {}).setdefault(method, []).append(ep)

    def _unhinted(ep: dict) -> bool:
        return not (ep.get("pagination_hint") or ep.get("record_hint"))

    grouped: Dict[str, Dict[str, dict]] = {}
    for resource_path, by_method in routes.items():
        bucket: Dict[str, dict] = {}
        for method, eps in by_method.items():
            if method == "GET":
                key = lambda e: (_ends_in_param(e.get("path")), _unhinted(e))  # noqa: E731
            elif method == "POST":
                key = lambda e: _ends_in_param(e.get("path"))  # noqa: E731
            else:
                key = lambda e: not _ends_in_param(e.get("path"))  # noqa: E731
            bucket[method] = sorted(eps, key=key)[0]  # stable → first seen on ties
        if "GET" in bucket:
            item_shape = _route_shape(bucket["GET"].get("path")) + "/{}"
            for ep in by_method["GET"]:
                if _route_shape(ep.get("path")) == item_shape:
                    bucket["GET_ITEM"] = ep
                    break
        grouped[resource_path] = bucket
    return grouped


def _spec_resources(
    spec_endpoints: List[dict],
) -> Tuple[Dict[str, ResourceConfig], Dict[str, str]]:
    """The resources spec endpoints define, before the cap.

    Returns ``(resources, actions)``: ``resources`` maps a grouping key to its
    ResourceConfig; ``actions`` maps each write-only group left out under a
    readable parent to the parent's grouping key."""
    grouped = _group_endpoints_by_resource(spec_endpoints)
    # Pass 1: readable collections (GET-bearing buckets). These are the
    # syncable resources.
    kept: Dict[str, ResourceConfig] = {}
    for resource_path, methods_info in grouped.items():
        # F10 — also admit POST-only dotted-RPC list endpoints
        # ('/documents.list') as readable collections in pass 1.
        if "GET" not in methods_info and not (
            "POST" in methods_info and _is_post_list_path(resource_path)
        ):
            continue
        rc = _resource_from_spec_endpoints(resource_path, methods_info)
        if rc is not None:
            kept[resource_path] = rc
    # Pass 2: write-only buckets (no GET). One under a readable ANCESTOR
    # (/goals/{gid}/addFollowers, POST /v2/task/{task_id}/merge) is an
    # action on that parent's records, not a create/update/delete of the
    # parent: the generated create/update/delete call the PARENT's own
    # routes, so ORing these verbs into it (the old fold) advertised
    # calls the spec never declares. Leave them out. With NO readable
    # ancestor (destination-only API; singular-/bulk-create with no
    # matching list; ClickUp checklist items) keep a standalone write
    # resource so write capability isn't silently lost. Ancestors come
    # from the pass-1 snapshot only, so the result is order-independent.
    readable = dict(kept)
    actions: Dict[str, str] = {}
    for resource_path, methods_info in grouped.items():
        # Skip buckets already kept in pass 1 (GET collections + F10
        # POST-list reads) — only genuine write-only orphans remain.
        if "GET" in methods_info or resource_path in kept:
            continue
        parent = _readable_ancestor(resource_path, readable)
        if parent is not None:
            logger.debug(
                "architect_rest: leaving out write-only action group %r "
                "under a readable parent (methods=%s)",
                resource_path, sorted(methods_info.keys()),
            )
            actions[resource_path] = parent
        else:
            rc = _resource_from_spec_endpoints(
                resource_path, methods_info, allow_write_only=True
            )
            if rc is not None:
                kept[resource_path] = rc
    return kept, actions


# Path tail patterns that indicate an action/operation endpoint, not a
# resource. Spec endpoints like `/user/login`, `/auth/refresh`,
# `/pet/{petId}/uploadImage` are RPC-style operations, not collections —
# treating them as resources confuses the connector at runtime and fails
# protocol-invariant validation (no list/pagination semantics).
_ACTION_PATH_TAILS = {
    "login", "logout", "signin", "signout", "register", "signup",
    "refresh", "revoke", "verify", "authenticate", "authorize", "callback",
    "upload", "download", "import", "export",
    "activate", "deactivate", "enable", "disable",
    "ping", "health", "status", "version", "info", "whoami",
}

# Top-level prefixes that are operational, not resource collections.
_ACTION_PATH_PREFIXES = {
    "auth", "oauth", "session", "token", "login", "logout",
}

# F13 — RPC/action verbs that appear as a path tail on a query-runner or command
# endpoint (metabase POST /api/dataset & /card/{id}/query, sonarr POST
# /api/v3/command, /database/{id}/sync). These have NO list/pagination semantics;
# modeling them as syncable data resources or as import/upsert destinations makes
# the whole batch 400/404 and pollutes discover_schema with pseudo-tables. Kept
# deliberately narrow — 'search'/'test'/'bulk' are legit read collections on many
# APIs and are NOT included (a read-only /search wrongly offered as a WRITE target
# is handled by the write-capability gate, not by dropping the resource).
_ACTION_TAIL_VERBS = {
    "dataset", "query", "command", "run", "execute",
    "trigger", "sync", "refresh", "scan",
}


# F10 — JSON-RPC / dotted-RPC collection reads ('/documents.list',
# '/collections.list', '/documents.search') accept POST, not GET, and return a
# collection. Recognised so they become list-capable resources
# (``list_method='POST'``) instead of being dropped or mis-modeled as writes.
_POST_LIST_ACTIONS = {"list", "search"}


def _is_post_list_path(path: str) -> bool:
    """True for a dotted/plain RPC list endpoint (``/documents.list``,
    ``/search``) — the tail's action (after any ``.``) is a collection read verb."""
    segments = [s for s in (path or "").lstrip("/").split("/") if s]
    if not segments:
        return False
    tail = segments[-1].lower()
    action = tail.rsplit(".", 1)[-1] if "." in tail else tail
    return action in _POST_LIST_ACTIONS


def _resource_from_spec_endpoints(
    resource_path: str,
    methods_info: Dict[str, dict],
    *,
    allow_write_only: bool = False,
) -> Optional[ResourceConfig]:
    """Build a ResourceConfig from a group of (METHOD → endpoint) entries.

    HTTP verb → capability mapping:
        GET    → supports_list and/or supports_get
        POST   → supports_create
        PUT    → supports_update
        PATCH  → supports_update
        DELETE → supports_delete

    Each verb counts only when its endpoint is the route the generated code
    calls for it — list GET / create POST on ``endpoint``, get / update /
    delete on ``endpoint/{id}`` (see ``_declared`` below).

    Skips action-style endpoints (`/auth/login`, `/.../uploadImage`,
    `/health`, etc.) — those are RPC operations, not collections.
    """
    segments = [s for s in resource_path.lstrip("/").split("/") if s]
    if not segments:
        return None
    # Resource NAME only: drop leading api/rest/v{N} path prefixes so
    # `/api/v2/pokemon` → "pokemon" instead of the machine-ugly "api_v2_pokemon".
    # The request path / grouping key / endpoint_template keep the full prefix
    # (see endpoint_template below) — only the human-facing name is cleaned.
    # Front-anchored with a len>1 guard so a literal `/api`- or `/v2`-only path
    # still yields a non-empty name. Mirrors _infer_resource_name's skip-set.
    name_segments = list(segments)
    while len(name_segments) > 1 and (
        name_segments[0].lower() in {"api", "rest"}
        or re.fullmatch(r"v\d+", name_segments[0].lower())
    ):
        name_segments.pop(0)
    tail = segments[-1].lower()
    # The operational prefix is judged AFTER the version prefix: ClickUp's
    # POST /v2/oauth/token was kept as an "oauth_token" resource.
    head = name_segments[0].lower()
    # F13 — also reject RPC action tails (dataset/query/command/sync/…) so a
    # query-runner or command endpoint is never modeled as a data resource.
    if (
        tail in _ACTION_PATH_TAILS
        or head in _ACTION_PATH_PREFIXES
        or tail in _ACTION_TAIL_VERBS
    ):
        return None

    # A readable collection MUST expose a GET (list/read). A bucket with only
    # POST/PUT/DELETE is an RPC-style write-action (e.g. Asana
    # /goals/{gid}/addFollowers, /portfolios/{gid}/addItem) — NOT a syncable
    # collection. The caller (_build_resources) leaves out such buckets under a
    # readable ancestor collection (actions on the parent's records), and only
    # calls us with allow_write_only=True
    # for ORPHAN writes that have NO readable ancestor (destination-only APIs;
    # singular-/bulk-create with no matching list) — those we keep as a
    # write-only resource so write capability isn't silently lost.
    # F10 — a POST-only '/documents.list' / '/documents.search' is a collection
    # READ in JSON-RPC/dotted-RPC APIs (Outline), not a write. Treat POST as the
    # list verb rather than dropping/folding the bucket as write-only.
    post_list = (
        "GET" not in methods_info
        and "POST" in methods_info
        and _is_post_list_path(resource_path)
    )
    if "GET" not in methods_info and not allow_write_only and not post_list:
        logger.debug(
            "architect_rest: skipping write-only endpoint group %r "
            "(no GET; methods=%s)", resource_path, sorted(methods_info.keys()),
        )
        return None

    name = _snake_case("_".join(name_segments)) or _snake_case("_".join(segments)) or ""
    if not name:
        return None

    # F10 — list read verb: POST for a dotted-RPC list endpoint, else GET.
    list_method = "POST" if post_list else "GET"

    # Track 2 (gold quality): the discoverer distills compact hints from the
    # list (GET) operation's query params + 2xx response schema. Use them to
    # set real pagination / cursor / data-key / id_field. Hints are
    # conservative — absent fields fall back to safe defaults (cursor pagination
    # with runtime auto-discovery / "id"), so a thin spec (e.g. Petstore) stays
    # correct, just silver. (Previously the fallback was "none", which silently
    # capped list endpoints at page 1 — see the pagination_type default below.)
    get_ep = methods_info.get("GET") or {}
    pag = get_ep.get("pagination_hint") or {}
    rec = get_ep.get("record_hint") or {}

    # Preserve the FULL request path template (with {param} placeholders) from
    # the collection GET — NOT the param-stripped grouping key. So
    # `/repos/{owner}/{repo}/commits` stays intact (was collapsed to the 404'ing
    # `/repos/commits`). For a write-only orphan (no GET) use the write path so
    # its {param} template is preserved too. Falls back to the grouping key only
    # if no method carries a path (defensive). The connector substitutes
    # path_params at request time.
    primary_ep = (
        get_ep
        or methods_info.get("POST") or methods_info.get("PUT")
        or methods_info.get("PATCH") or methods_info.get("DELETE") or {}
    )
    endpoint_template = _endpoint_template(primary_ep.get("path") or "") if primary_ep.get("path") else resource_path
    path_params = _path_params_of(endpoint_template)
    # Collapse a trailing item-id so the stored endpoint is the COLLECTION: the
    # generated item routes append f"/{record_id}" and create POSTs to endpoint,
    # so a trailing {..._gid}/{id} (a resource whose only route is the item path,
    # e.g. Asana GET /teams/{team_gid}) would crash on an unbound placeholder.
    endpoint_template, path_params = _collapse_trailing_item_id(endpoint_template, path_params)

    # A verb is supported only when the spec declares the exact route the
    # generated code calls for it: list → GET endpoint, create → POST endpoint,
    # get/update/delete → endpoint/{id}. Checking the verb alone advertised
    # `list_folder` for ClickUp's GET /v2/folder/{folder_id} (→ 404 on
    # /v2/folder) and update/delete on /v2/team/{team_id}/time_entries/tags,
    # whose PUT/DELETE take no id. An endpoint dict without a path (legacy
    # callers) is taken at its word.
    coll_shape = _route_shape(endpoint_template)
    item_shape = coll_shape + "/{}"

    def _declared(method: str, shape: str) -> bool:
        ep = methods_info.get(method)
        if ep is None:
            return False
        return not ep.get("path") or _route_shape(ep["path"]) == shape

    supports_list = post_list or _declared("GET", coll_shape)
    supports_get = _declared("GET", item_shape) or _declared("GET_ITEM", item_shape)
    # For a POST-list bucket the POST IS the read — it is not a create verb.
    supports_create = not post_list and _declared("POST", coll_shape)
    # Update verb for the item route: prefer PATCH when the spec exposes it
    # (HubSpot/Intercom item routes 405 on PUT), else PUT.
    patch_declared = _declared("PATCH", item_shape)
    supports_update = patch_declared or _declared("PUT", item_shape)
    update_method = "PATCH" if patch_declared else "PUT"
    supports_delete = _declared("DELETE", item_shape)
    if not (supports_list or supports_get or supports_create
            or supports_update or supports_delete):
        logger.debug(
            "architect_rest: skipping endpoint group %r — none of its routes is "
            "one the generated connector calls (methods=%s)",
            resource_path, sorted(methods_info.keys()),
        )
        return None

    # A next-cursor field in the response implies cursor pagination even when
    # the query param wasn't recognized by name. When the spec carries NO
    # pagination hint at all (thin/curl-derived specs), do NOT degrade to
    # single-page ("none") — that silently drops every record past page 1 for
    # list endpoints (the common case). Default to cursor with an empty
    # cursor_path so PaginationHandler auto-discovers the cursor at runtime,
    # bounded by seen_cursors / max_pages (stops cleanly after one page if none
    # is found — see the rationale below). Mirrors _resource_from_dict's
    # "cursor" default for vendor presets; a genuinely single-page endpoint
    # costs at most one extra bounded request.
    pagination_type = pag.get("pagination_type") or "cursor"
    cursor_path = rec.get("cursor_path", "") or ""
    cursor_mode = rec.get("cursor_mode") or "response"
    # Two date path params are the window to read (Upstox
    # .../{to_date}/{from_date}): one request per run, its start fed from the
    # run's since. Not paging, and not a connection setting.
    date_range = pag.get("date_range") or None
    if date_range:
        pagination_type = "none"

    # Cursor pagination whose next-cursor field can't be located statically in
    # the spec response schema (e.g. Asana documents next_page.offset only in the
    # param's prose, not the 2xx schema). Do NOT degrade to single-page: keep it
    # as cursor with an empty cursor_path. BaseMCPConnector.PaginationHandler
    # auto-discovers the cursor location at runtime (scanning the known cursor
    # containers — next_page.offset, cursors.after, _metadata.next, next_marker,
    # …) and stops cleanly after one page if none is found. The loop is bounded
    # by seen_cursors / duplicate-hash / max_pages guards, so an empty path can
    # never infinite-loop — making runtime discovery strictly better than the old
    # hardcoded single-page degrade. The protocol invariant permits this case.
    if pagination_type == "cursor" and cursor_mode == "response" and not cursor_path:
        logger.info(
            "resource %r: cursor pagination detected but the spec declares no "
            "response cursor path — leaving cursor_path empty for runtime "
            "auto-discovery in PaginationHandler",
            name,
        )

    if pagination_type == "none":
        pagination_param = ""
    else:
        pagination_param = pag.get("pagination_param") or _default_pagination_param(pagination_type)

    # Stripe-style keyset: the next request names the last record read
    # (`starting_after=<id>`) and the body carries only `has_more`, no cursor.
    # Left in "response" mode the runtime finds no cursor and stops after page one.
    if (pagination_type == "cursor" and not cursor_path
            and pagination_param.lower() in _LAST_ITEM_ID_PARAMS):
        cursor_mode = "last_item_id"

    # The spec shows no way to page this list: no paging param and no next-cursor
    # field. The runtime then probes offset and page after page one, and warns on
    # the run when neither works, instead of silently reading one page. A POST
    # list is left out: its paging goes in the body, which a probe does not set.
    paging_undocumented = (
        list_method == "GET"
        and not date_range
        and not pag.get("pagination_type")
        and not cursor_path
        and not rec.get("record_is_object")
    )

    # Incremental only when the spec shows both halves: a modified-since filter
    # on the request and a modified-time field on the record (the watermark).
    # Either alone gives a re-run that reads everything, or one that sends a
    # filter with no checkpoint to fill it.
    incremental_param = pag.get("incremental_param") or ""
    updated_field = rec.get("updated_field") or ""
    if date_range:
        incremental_param = date_range["start"]
    supports_incremental = bool(incremental_param and updated_field)

    # Settings in the URL are part of a row's key when the rows cannot name
    # themselves: positional rows, or a declared key that names a path param
    # (a candle belongs to the instrument in its URL). Copy them onto each row.
    record_columns = rec.get("record_columns") or None
    primary_keys = rec.get("primary_keys") or None
    window = {date_range["start"], date_range["end"]} if date_range else set()
    url_settings = [p for p in path_params if p not in window]
    stamp_params = None
    if url_settings and (record_columns or set(primary_keys or []) & set(url_settings)):
        stamp_params = url_settings

    return ResourceConfig(
        name=name,
        endpoint=endpoint_template,
        path_params=path_params,
        id_field=rec.get("id_field") or "id",
        supports_list=supports_list,
        supports_get=supports_get,
        supports_create=supports_create,
        supports_update=supports_update,
        supports_delete=supports_delete,
        update_method=update_method,
        list_method=list_method,
        pagination_type=pagination_type,
        pagination_param=pagination_param,
        # Send a page-size param only when the spec DECLARES one. An invented
        # `limit` breaks strict APIs that reject unknown fields (NASA APOD →
        # HTTP 400 "incorrect field passed"), and a lenient API ignores it and
        # serves its own page size — then every page is "short" next to our 100
        # and PaginationHandler stopped after page 1 (ClickUp: 20 of 120 tasks).
        # An empty limit_param sends none and tells the runtime the server's page
        # size is unknown, so a short page is not taken as the end.
        limit_param=pag.get("limit_param") or "",
        max_page_size=100,
        page_start=pag.get("page_start", 1) if pagination_type == "page" else 1,
        response_data_key=rec.get("response_data_key", "") or "",
        cursor_path=cursor_path,
        cursor_mode=cursor_mode,
        record_is_object=bool(rec.get("record_is_object", False)),
        paging_undocumented=paging_undocumented,
        supports_incremental=supports_incremental,
        incremental_param=incremental_param if supports_incremental else "updated_since",
        incremental_field=updated_field if supports_incremental else "updated_at",
        date_range=date_range,
        record_columns=record_columns,
        stamp_params=stamp_params,
        primary_keys=primary_keys,
    )


def _resource_from_dict(d: dict) -> Optional[ResourceConfig]:
    """Parse a ResourceConfig from a dict (vendor_rest_resources entry or ops fact)."""
    name = (d.get("name") or "").strip().lower().replace(" ", "_")
    endpoint = (d.get("endpoint") or "").strip()
    if not name:
        return None
    # Allow endpoint-less entries — derive from name
    if not endpoint:
        endpoint = f"/{name}"

    pagination_type = (d.get("pagination_type") or "cursor").strip().lower()
    if pagination_type not in {"cursor", "offset", "page", "link", "none"}:
        pagination_type = "cursor"

    cursor_mode = (d.get("cursor_mode") or "response").strip().lower()
    if cursor_mode not in {"response", "last_item_id"}:
        cursor_mode = "response"

    update_method = str(d.get("update_method") or "PUT").strip().upper()
    if update_method not in {"PUT", "PATCH"}:
        update_method = "PUT"

    return ResourceConfig(
        name=name,
        endpoint=endpoint,
        id_field=str(d.get("id_field") or "id"),
        supports_list=True,
        supports_get=True,
        supports_create=bool(d.get("supports_create", False)),
        supports_update=bool(d.get("supports_update", False)),
        supports_delete=bool(d.get("supports_delete", False)),
        update_method=update_method,
        pagination_type=pagination_type,
        pagination_param=str(d.get("pagination_param") or _default_pagination_param(pagination_type)),
        limit_param=str(d.get("limit_param") or "limit"),
        max_page_size=int(d.get("max_page_size") or 100),
        supports_incremental=bool(d.get("supports_incremental", False)),
        incremental_param=str(d.get("incremental_param") or "updated_since"),
        incremental_field=str(d.get("incremental_field") or "updated_at"),
        response_data_key=str(d.get("response_data_key") or ""),
        cursor_path=str(d.get("cursor_path") or ""),
        cursor_mode=cursor_mode,
        record_is_object=bool(d.get("record_is_object", False)),
    )


def _minimal_resource(name: str) -> ResourceConfig:
    """Build a minimal ResourceConfig when we have only the resource name."""
    slug = _snake_case(name) or "resource"
    endpoint = f"/{slug.replace('_', '-')}"
    return ResourceConfig(
        name=slug,
        endpoint=endpoint,
        pagination_type="cursor",
        pagination_param="after",
        limit_param="limit",
        max_page_size=100,
    )


# Cursor params whose value is the id of the last record read, not a token.
_LAST_ITEM_ID_PARAMS = {"starting_after", "after_id", "since_id"}


def _default_pagination_param(pagination_type: str) -> str:
    return {
        "cursor": "after",
        "offset": "offset",
        "page": "page",
        "link": "",
        "none": "",
    }.get(pagination_type, "after")


def _has_write_resources(resources: List[ResourceConfig]) -> bool:
    return any(r.supports_create or r.supports_update or r.supports_delete for r in resources)


def _destination_modes(resources: List[ResourceConfig]) -> List[str]:
    """Map detected resource verbs to the destination write modes the generated
    connector will actually implement (kept in lockstep with the template):
      POST   (supports_create) -> "append"  (import_data)
      PUT/PATCH (supports_update) -> "upsert" (upsert_data)
      DELETE (supports_delete) -> "delete"  (delete_data)
    Order is stable (append, upsert, delete) so generated metadata is
    deterministic. Empty when no resource has a write verb."""
    modes: List[str] = []
    if any(r.supports_create for r in resources):
        modes.append("append")
    if any(r.supports_update for r in resources):
        modes.append("upsert")
    if any(r.supports_delete for r in resources):
        modes.append("delete")
    return modes


# ---------------------------------------------------------------------------
# Operation building
# ---------------------------------------------------------------------------


def _build_operations(resources: List[ResourceConfig]) -> List[OperationConfig]:
    """Build operation list: core ops + export + import_data."""
    ops: List[OperationConfig] = []

    # Core ops
    for op_name, desc in _REQUIRED_CORE_OPS:
        ops.append(OperationConfig(
            name=op_name,
            type=OperationType.CORE,
            description=desc,
        ))

    # Generic export (always present)
    ops.append(OperationConfig(
        name="export",
        type=OperationType.SOURCE,
        description="Export records from a REST resource with automatic pagination",
        parameters=[
            ParameterDefinition(name="resource", type=ParameterType.STRING, required=True,
                                description="Resource name to export"),
            ParameterDefinition(name="max_pages", type=ParameterType.INTEGER, required=False,
                                default=10, description="Maximum pages to fetch"),
            ParameterDefinition(name="max_records", type=ParameterType.INTEGER, required=False,
                                default=10000, description="Maximum records to return"),
            ParameterDefinition(name="since", type=ParameterType.STRING, required=False,
                                description="Incremental sync cursor (ISO-8601 timestamp)"),
            ParameterDefinition(name="cursor", type=ParameterType.STRING, required=False,
                                description="Pagination resumption cursor"),
        ],
    ))

    # Destination ops, gated on the modes the resources actually support so the
    # generated method set matches metadata.destination_modes (the planner trusts
    # that list). append→import_data, upsert→upsert_data, delete→delete_data.
    modes = _destination_modes(resources)
    if "append" in modes:
        ops.append(OperationConfig(
            name="import_data",
            type=OperationType.DESTINATION,
            description="Append records into a REST resource (POST)",
            parameters=[
                ParameterDefinition(name="resource", type=ParameterType.STRING, required=True,
                                    description="Target resource name"),
                ParameterDefinition(name="records", type=ParameterType.ARRAY, required=True,
                                    description="Records to import"),
            ],
        ))
    if "upsert" in modes:
        ops.append(OperationConfig(
            name="upsert_data",
            type=OperationType.DESTINATION,
            description="Idempotently upsert records into a REST resource (PUT on id, POST on miss)",
            parameters=[
                ParameterDefinition(name="resource", type=ParameterType.STRING, required=True,
                                    description="Target resource name"),
                ParameterDefinition(name="records", type=ParameterType.ARRAY, required=True,
                                    description="Records to upsert"),
                ParameterDefinition(name="key_fields", type=ParameterType.ARRAY, required=False,
                                    description="Columns identifying a row (defaults to the resource id field)"),
            ],
        ))
    if "delete" in modes:
        ops.append(OperationConfig(
            name="delete_data",
            type=OperationType.DESTINATION,
            description="Delete records from a REST resource by id (DELETE)",
            parameters=[
                ParameterDefinition(name="resource", type=ParameterType.STRING, required=True,
                                    description="Target resource name"),
                ParameterDefinition(name="records", type=ParameterType.ARRAY, required=True,
                                    description="Records (each carrying the key) to delete"),
                ParameterDefinition(name="key_fields", type=ParameterType.ARRAY, required=False,
                                    description="Columns identifying a row (defaults to the resource id field)"),
            ],
        ))

    # Per-resource source ops so tools/list + the connector card surface the
    # vendor's actual resources (stripe.charges, hubspot.contacts, ...) rather
    # than just the generic `export` dispatcher. Matches the GraphQL architect
    # which emits one op per discovered resource. The connector's runtime
    # dispatcher normalizes these back to `export(resource=...)` via the rsplit
    # prefix-strip added in the REST template.
    for r in resources:
        ops.append(OperationConfig(
            name=r.name,
            type=OperationType.SOURCE,
            description=f"Export records from {r.name} ({r.endpoint})",
        ))

    return ops


# ---------------------------------------------------------------------------
# Auth + config fields
# ---------------------------------------------------------------------------

# Canonical connection-config field(s) per auth type. MUST match the field name
# Canonical-first ordering for a method's config_keys. This sets the runtime auth
# dispatcher's PRIORITY (connector.py.j2 _get_headers reads the FIRST-present key),
# so a generated connector always has a well-defined key to read.
#
# NOTE (post-#496): config_keys[0] is NOT necessarily the connection-form field.
# When the dedup keeps a VENDOR-named credential (Notion integration_token) as the
# sole configuration_schema property, the form (splitMethodCredentialKeys) renders
# that schema-backed key, and ConnectorSpec.config_aliases (build_config_aliases in
# schemas/spec.py) maps it to the other config_keys so the orchestrator pre-start
# gate (missingRequiredConfig) accepts any of them — matching the runtime. The
# canonical-first order below only decides which key wins when MULTIPLE are present.
_CANONICAL_CONFIG_KEYS: Dict[AuthType, List[str]] = {
    AuthType.API_KEY: ["api_key"],
    AuthType.API_KEY_QUERY: ["api_key"],
    AuthType.BEARER: ["access_token", "token"],
    AuthType.OAUTH2: ["access_token"],
    AuthType.CUSTOM_HEADER: ["access_token"],
    AuthType.BASIC: ["username", "password"],
}


def _config_key_for_header(header_name: str) -> str:
    """Deterministic connection-config field name for an extra credential header.

    ``DD-APPLICATION-KEY`` -> ``dd_application_key``. Uses the FULL normalized
    header name (no prefix stripping) so it can never collide with the primary
    ``api_key`` field or another extra header's key.
    """
    key = re.sub(r"[^a-z0-9]+", "_", (header_name or "").lower()).strip("_")
    return key or "extra_credential"


def _canonical_config_keys(method: AuthType, existing: List[str]) -> List[str]:
    """Return config_keys with the canonical credential field(s) first, keeping
    any extra (vendor/LLM) keys as lower-priority fallbacks."""
    canonical = _CANONICAL_CONFIG_KEYS.get(method)
    if not canonical:
        return existing
    extras = [k for k in existing if k not in canonical]
    return canonical + extras


# F12 — scheme-NAME tokens that mark a non-standard Authorization credential
# (Jellyfin 'CustomAuthentication' = `Authorization: MediaBrowser Token="…"`,
# not `Bearer`). For these we must NOT force the Bearer prefix — the raw token
# is closer to correct, and the connector surfaces an editable prefix. Kept
# narrow so SendGrid/Square-style apiKey-in-Authorization schemes keep Bearer.
_CUSTOM_AUTH_SCHEME_TOKENS = (
    "custom", "mediabrowser", "emby", "hmac", "signature", "hawk", "aws",
)


def _is_custom_auth_scheme_name(scheme_name: Optional[str]) -> bool:
    low = (scheme_name or "").strip().lower()
    return bool(low) and any(tok in low for tok in _CUSTOM_AUTH_SCHEME_TOKENS)


def _bearer_default_prefix(
    method: AuthType,
    header_name: str,
    header_prefix: str,
    scheme_name: Optional[str] = None,
    bare_token: bool = False,
) -> str:
    """Default an empty Authorization-header prefix to "Bearer".

    An apiKey/bearer credential carried in the ``Authorization`` header almost
    universally uses the ``Bearer <token>`` scheme, but OpenAPI's ``apiKey``
    scheme has no prefix field, so specs (notably apis.guru: SendGrid, Square)
    declare Authorization with an EMPTY prefix. The connector then sends
    ``Authorization: <token>`` (no scheme) and every request 401s. When the
    credential goes in the Authorization header as api_key/bearer with no
    explicit prefix, default to ``Bearer``. Non-Authorization headers
    (X-API-Key, DD-API-KEY, x-shopify-access-token, …) and specs that DO declare
    a prefix are left untouched.

    F12 — EXCEPT when the security scheme NAME is a non-standard custom scheme
    (Jellyfin ``CustomAuthentication``): forcing ``Bearer`` there is confidently
    wrong (the API wants ``MediaBrowser Token="…"``), so leave the prefix empty
    (raw token) rather than guess a scheme the spec never declared.

    And EXCEPT when the scheme's description documents the bare form
    (``bare_token``, see openapi_discovery._scheme_documents_bare_token): ClickUp's
    personal token is ``Authorization: pk_...``, and ``Bearer pk_...`` 401s.
    """
    if bare_token or _is_custom_auth_scheme_name(scheme_name):
        return header_prefix
    if (
        method in (AuthType.API_KEY, AuthType.BEARER)
        and (header_name or "").strip().lower() == "authorization"
        and not (header_prefix or "").strip()
    ):
        return "Bearer"
    return header_prefix


def _reconcile_auth_with_spec(
    method: AuthType,
    header_name: str,
    header_prefix: str,
    query_param: Optional[str],
    schemes: Dict[str, Dict[str, Any]],
) -> Tuple[AuthType, str, str, Optional[str]]:
    """Override an auth method's wire details (where the credential goes) with
    the parsed OpenAPI security scheme — the spec is ground truth.

    A vendor/LLM-supplied method can hallucinate the header name or even the
    transport: Pipedrive's apiKey came out as the "Authorization" header with a
    "?api_token=" query-param description, when the spec actually declares the
    "x-api-token" *header*. When a parsed scheme matches this method's family,
    trust the spec for the header name / prefix / query-param (and flip apiKey
    header↔query when the spec disagrees with the guess).

    ``schemes`` is contract.metadata["openapi_auth_schemes"] (see
    utils.openapi_discovery.auth_schemes_by_type). Empty when no spec was parsed,
    in which case the inputs pass through unchanged.
    """
    if method in (AuthType.API_KEY, AuthType.API_KEY_QUERY):
        query_scheme = schemes.get("api_key_query")
        header_scheme = schemes.get("api_key")

        def _as_query(qp: str) -> Tuple[AuthType, str, str, Optional[str]]:
            return (AuthType.API_KEY_QUERY, "Authorization", "", qp)

        def _as_header(hs: Dict[str, Any]) -> Tuple[AuthType, str, str, Optional[str]]:
            h_name = hs["header_name"]
            return (
                AuthType.API_KEY,
                h_name,
                _bearer_default_prefix(
                    AuthType.API_KEY, h_name,
                    hs.get("header_prefix") or "",
                    hs.get("scheme_name"),
                    bool(hs.get("bare_token")),
                ),
                None,
            )

        # PRESERVE the caller's chosen transport when the spec declares a matching
        # scheme. A multi-scheme spec (Gitea: apiKey-in-query AND apiKey-in-header)
        # produces one supported-method per transport; the old query-first override
        # collapsed BOTH to api_key_query — a duplicate SUPPORTED_AUTH_METHODS key
        # AND the deprecated query scheme silently becoming the default. Only when
        # the method's OWN transport is absent from the spec do we adopt the other
        # (the single-method hallucination-correction the reconcile was built for).
        if method == AuthType.API_KEY_QUERY:
            if query_scheme and query_scheme.get("query_param"):
                return _as_query(query_scheme["query_param"])
            if header_scheme and header_scheme.get("header_name"):
                return _as_header(header_scheme)
        else:  # method == AuthType.API_KEY (header)
            if header_scheme and header_scheme.get("header_name"):
                return _as_header(header_scheme)
            if query_scheme and query_scheme.get("query_param"):
                return _as_query(query_scheme["query_param"])
        return method, header_name, _bearer_default_prefix(method, header_name, header_prefix), query_param

    info = schemes.get(method.value)
    _scheme_name = info.get("scheme_name") if info else None
    _bare = bool(info.get("bare_token")) if info else False
    if info and info.get("header_name"):
        header_name = info["header_name"]
        if info.get("header_prefix"):
            header_prefix = info["header_prefix"]
    return method, header_name, _bearer_default_prefix(
        method, header_name, header_prefix, _scheme_name, _bare), query_param


def _build_auth_config(contract: GenerationContract) -> AuthConfig:
    """Build AuthConfig from contract facts + metadata."""
    supported = _build_supported_methods(contract)

    raw_auth = _get_str(contract, Dimension.AUTH_TYPE)
    default_type = AuthType.BEARER
    header_name = "Authorization"
    header_prefix = "Bearer"
    query_param: Optional[str] = None
    env_var = "MCP_API_KEY"

    if raw_auth:
        raw = raw_auth.strip().lower()
        try:
            default_type = AuthType(raw)
        except ValueError:
            # Vendor preset — map to canonical header
            default_type = AuthType.CUSTOM_HEADER
            header_name = _preset_to_header(raw)
            header_prefix = ""
            env_var = f"{raw.upper().replace('-', '_')}_TOKEN"

    if supported:
        for sm in supported:
            if sm.method == default_type:
                header_name = sm.header_name or header_name
                header_prefix = (sm.header_prefix or "").rstrip()
                query_param = sm.query_param or query_param
                break
        else:
            first = supported[0]
            default_type = first.method
            header_name = first.header_name
            header_prefix = (first.header_prefix or "").rstrip()
            query_param = first.query_param

    # Spec ground-truth override: when the OpenAPI spec was parsed, trust it for
    # WHERE the default method's credential goes (header name vs. query param),
    # correcting any vendor/LLM hallucination. No-op when no spec was parsed.
    schemes = contract.metadata.get("openapi_auth_schemes") or {}
    default_type, header_name, header_prefix, query_param = _reconcile_auth_with_spec(
        default_type, header_name, header_prefix, query_param, schemes
    )

    # api_key_query MUST carry a query-parameter name (AuthConfig validation). When
    # neither the spec nor the vendor supplied one, fall back to the canonical
    # credential key so the connector validates and the runtime sends ?api_key=…
    if default_type == AuthType.API_KEY_QUERY and not query_param:
        query_param = "api_key"

    # d04 — composite auth: the spec may require SEVERAL credential headers TOGETHER
    # on every call (Datadog's DD-API-KEY *and* DD-APPLICATION-KEY). The primary
    # one is carried by the default method above; the rest are declared here as
    # extra_required_headers so the connector stamps ALL of them. Exclude the
    # primary header and the standard non-credential headers to avoid duplicates.
    extra_required: List[CredentialHeader] = []
    _skip_headers = {(header_name or "").lower(), "authorization", "content-type", "accept"}
    for _e in (contract.metadata.get("extra_required_credential_headers") or []):
        if not isinstance(_e, dict):
            continue
        _hn = str(_e.get("header_name") or "").strip()
        if not _hn or _hn.lower() in _skip_headers:
            continue
        _skip_headers.add(_hn.lower())
        extra_required.append(CredentialHeader(
            header_name=_hn,
            config_keys=[_config_key_for_header(_hn)],
            header_prefix="",
        ))

    # Always-emit (canonical auth contract): a credentialed connector MUST declare
    # at least one supported_auth_method, otherwise the connection modal falls back
    # to brittle per-connector credential inference (the #290/#291 bug class) and
    # the metadata template emits a null supported_auth_methods. When the vendor/
    # spec declared no methods but the connector still needs a credential,
    # synthesize a single method from the resolved default auth. No-op for
    # auth_type=none (public APIs legitimately declare zero methods).
    if not supported and default_type != AuthType.NONE:
        supported.append(SupportedAuthMethod(
            method=default_type,
            header_name=header_name,
            header_prefix=header_prefix,
            query_param=query_param,
            config_keys=_canonical_config_keys(default_type, []),
        ))

    oauth_provider = contract.metadata.get("oauth_provider") or None
    has_oauth2 = default_type == AuthType.OAUTH2 or any(
        sm.method == AuthType.OAUTH2 for sm in supported
    )
    if oauth_provider and not has_oauth2:
        oauth_provider = None
    # Generic provider linkage (the "pipedrive gap"): when oauth2 is offered at
    # all — even as a SECONDARY method (e.g. pipedrive's primary api_key +
    # secondary oauth2, which the old default-type-only fallback never linked) —
    # and the connector name matches a registered provider, link it so the
    # connection modal renders a Connect button instead of a paste-token box.
    # Registry-gated on EXACT membership: we never invent an unregistered
    # provider (that would 400 at /v1/oauth/authorize).
    if has_oauth2 and not oauth_provider:
        oauth_provider = registered_oauth_provider(contract.api_name)
    # Last resort: oauth2 as the PRIMARY method must carry a non-empty provider
    # (AuthConfig.validate_auth_config enforces it). A registerable-but-
    # unconnectable provider id beats failing generation outright.
    if default_type == AuthType.OAUTH2 and not oauth_provider:
        oauth_provider = _snake_case(contract.api_name) or "api"
    # Mirror the resolved provider onto the oauth2 supported-method so the modal
    # resolves it per method (method.oauth_provider ?? connector.oauth_provider).
    if oauth_provider:
        for sm in supported:
            if sm.method == AuthType.OAUTH2 and not sm.oauth_provider:
                sm.oauth_provider = oauth_provider

    # AuthConfig.validate_auth_config requires oauth_provider for OAUTH2 and
    # username_env/password_env for BASIC. Handle gracefully.
    kwargs: Dict[str, Any] = dict(
        type=default_type,
        header_name=header_name,
        header_prefix=header_prefix,
        query_param=query_param,
        env_var=env_var,
        supported_methods=supported,
        extra_required_headers=extra_required,
        oauth_provider=oauth_provider,
    )
    if default_type == AuthType.BASIC:
        kwargs["username_env"] = "BASIC_AUTH_USERNAME"
        kwargs["password_env"] = "BASIC_AUTH_PASSWORD"

    # OAuth2 flow details (grant type + authorize/token/refresh URLs) the
    # discoverer captured from the spec. Without these the connector registers a
    # blank provider and a client_credentials API is mis-generated as
    # authorization_code. Only applied when OAuth2 is actually offered.
    oauth_flow = contract.metadata.get("oauth_flow") or {}
    has_oauth = default_type == AuthType.OAUTH2 or any(
        sm.method == AuthType.OAUTH2 for sm in supported
    )
    if oauth_flow and has_oauth:
        if oauth_flow.get("flow_type"):
            kwargs["grant_type"] = oauth_flow["flow_type"]
        if oauth_flow.get("authorize_url"):
            kwargs["authorize_url"] = oauth_flow["authorize_url"]
        if oauth_flow.get("token_url"):
            kwargs["token_url"] = oauth_flow["token_url"]
        if oauth_flow.get("refresh_url"):
            kwargs["refresh_url"] = oauth_flow["refresh_url"]
        if oauth_flow.get("scopes"):
            kwargs["oauth_scopes"] = list(oauth_flow["scopes"])

    return AuthConfig(**kwargs)


def _build_supported_methods(contract: GenerationContract) -> List[SupportedAuthMethod]:
    raw = contract.metadata.get("supported_auth_methods") or []
    schemes = contract.metadata.get("openapi_auth_schemes") or {}
    out: List[SupportedAuthMethod] = []
    # Dedupe by resolved method id: SUPPORTED_AUTH_METHODS is a dict literal keyed
    # by method, so two entries that resolve to the same method would collide and
    # the second would silently overwrite the first. Two distinct input entries
    # CAN collapse to one method after reconciliation (a hallucinated header
    # api_key corrected to a query scheme that another entry already declares), so
    # keep the FIRST occurrence and drop later duplicates. First-wins preserves
    # the priority order build_supported_auth_methods established.
    seen_methods: set = set()
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        method = (entry.get("method") or "").strip().lower()
        try:
            method_enum = AuthType(method)
        except ValueError:
            continue
        header_name = str(entry.get("header_name") or "Authorization")
        header_prefix = str(entry.get("header_prefix") or "")
        query_param = entry.get("query_param") or None
        config_keys = [str(k) for k in (entry.get("config_keys") or [])]
        # Spec ground truth wins over the vendor/LLM entry's wire details, and
        # config_keys are pinned to the canonical credential field so the runtime
        # dispatcher and the connection form agree on the same key.
        method_enum, header_name, header_prefix, query_param = _reconcile_auth_with_spec(
            method_enum, header_name, header_prefix, query_param, schemes
        )
        if method_enum in seen_methods:
            continue
        seen_methods.add(method_enum)
        out.append(SupportedAuthMethod(
            method=method_enum,
            header_name=header_name,
            header_prefix=header_prefix,
            query_param=query_param,
            config_keys=_canonical_config_keys(method_enum, config_keys),
            description=str(entry.get("description") or ""),
        ))
    return out


def _aggregate_default_headers(
    contract: GenerationContract, auth,
) -> Tuple[Dict[str, str], List[str]]:
    """Aggregate per-endpoint header hints into:
      - ``default_headers`` {name: value}: constant non-auth headers with a
        fixed value (e.g. an API-version pin) — sent on every request.
      - ``header_config_keys`` [name]: headers the API needs on (nearly) every
        call but for which the spec declares NO fixed value (e.g. Notion's
        ``Notion-Version``). These are surfaced as connection CONFIG FIELDS the
        user fills; the connector then sends ``config[name]`` as the header.

    A valued header is always emitted as a constant (safe to send everywhere).
    A valueless header is surfaced only when ubiquitous (≥3 endpoints or ≥half),
    so per-call one-off headers don't pollute the config. The auth header is
    excluded (the auth dispatcher owns it).
    """
    summary = contract.metadata.get("operations_summary") or {}
    endpoints = summary.get("endpoints") or []
    try:
        auth_header = (getattr(auth, "header_name", "") or "").lower()
    except Exception:
        auth_header = ""
    n_eps = len(endpoints) or 1
    counts: Dict[str, int] = {}
    values: Dict[str, str] = {}
    for ep in endpoints:
        if not isinstance(ep, dict):
            continue
        hh = ep.get("header_hint")
        if not isinstance(hh, dict):
            continue
        for k, v in hh.items():
            if not k or k.lower() == auth_header:
                continue
            counts[k] = counts.get(k, 0) + 1
            if v and k not in values:
                values[k] = str(v)

    default_headers: Dict[str, str] = {}
    header_config_keys: List[str] = []
    for k, c in counts.items():
        if k in values:                       # fixed value → constant header
            default_headers[k] = values[k]
        elif c >= 3 or c >= max(1, n_eps // 2):  # ubiquitous + valueless → config
            header_config_keys.append(k)

    # Tier-1 vendor-declared constant headers (vendor_apis.yaml constant_headers,
    # e.g. Notion-Version) have no operations_summary to flow through — fold them
    # in directly. Forced values, so always emitted; the auth header is excluded
    # (the auth dispatcher owns it).
    vendor_headers = contract.metadata.get("vendor_default_headers") or {}
    if isinstance(vendor_headers, dict):
        for k, v in vendor_headers.items():
            if k and v is not None and str(k).lower() != auth_header:
                default_headers[str(k)] = str(v)

    # OData v4 (Dataverse / Dynamics 365, SAP OData) request headers. These are
    # never declared as OpenAPI parameters (and `Prefer` is dropped by
    # _infer_required_headers as a standard header), so inject them for any OData
    # contract: OData-Version/OData-MaxVersion pin the protocol version;
    # `Prefer: odata.maxpagesize=N` requests server-driven paging so the response
    # carries @odata.nextLink (followed by the runtime cursor path). setdefault
    # keeps any spec-declared value winning. Fix #3.
    if contract.metadata.get("is_odata"):
        for _hk, _hv in (
            ("OData-Version", "4.0"),
            ("OData-MaxVersion", "4.0"),
            ("Prefer", "odata.maxpagesize=100"),
        ):
            if _hk.lower() != auth_header:
                default_headers.setdefault(_hk, _hv)

    return default_headers, sorted(header_config_keys)


def _merge_header_config_fields(
    config_fields: List[ConfigField],
    header_config_keys: List[str],
) -> List[ConfigField]:
    """Surface each ubiquitous-but-valueless required header (e.g.
    Notion-Version) as a connection ConfigField so the user supplies it; the
    connector then sends config[name] as that header. Deduped against existing
    fields. Marked optional (required=False) so it never blocks generation/QA;
    the connector sends it only when the user provides a value."""
    existing = {f.name for f in config_fields}
    out = list(config_fields)
    for name in header_config_keys:
        if name and name not in existing:
            existing.add(name)
            out.append(ConfigField(
                name=name,
                type=ParameterType.STRING,
                required=False,
                secret=False,
                description=(
                    f"Request header '{name}' the API expects on every call "
                    f"(the spec declares no fixed value; provide one, e.g. an "
                    f"API version like '2022-06-28'). Sent when set."
                ),
            ))
    return out


def _merge_path_param_fields(
    config_fields: List[ConfigField],
    resources: List[ResourceConfig],
) -> List[ConfigField]:
    """Surface COLLECTION-SCOPING path-params ({owner}, {repo}, …) as a
    connection ConfigField so the UI/user can supply them.

    A path-param that is the FINAL segment of its endpoint (``{petId}`` in
    ``/pet/{petId}``, ``{orderId}`` in ``/store/order/{orderId}``) identifies a
    single item — it is per-request, not a connection setting, so surfacing it
    as connection config just clutters the form (Petstore leaked
    petId/orderId/username this way). We keep only ancestor params that scope a
    collection (``{owner}/{repo}`` in ``/repos/{owner}/{repo}/issues``).

    Marked optional (required=False): each ID is needed only by the tables
    under it, so the connection saves without it and the table picker
    (``discover_schema``) leaves those tables out until it is set. Shown up
    front (``ui_tier="basic"``), never under Advanced settings, and its text
    names the tables that need it — ClickUp's list_id hid there as "Path
    parameter 'list_id' used by …", so every list table was picked without it
    and failed at run time. Deduped against existing fields.
    """
    existing = {f.name for f in config_fields}
    tables: Dict[str, List[str]] = {}
    for r in resources:
        # A date window is filled per run from since, never by the user.
        window = {r.date_range["start"], r.date_range["end"]} if r.date_range else set()
        for p in (r.path_params or []):
            if not p or p in existing or p in window:
                continue
            # Skip single-item identifiers (terminal path segment) — per-request,
            # not a connection setting.
            if _is_terminal_path_param(r.endpoint, p):
                continue
            names = tables.setdefault(p, [])
            if r.name not in names:
                names.append(r.name)
    out = list(config_fields)
    for p, names in tables.items():
        shown = ", ".join(names[:_PATH_ID_TABLES_SHOWN])
        if len(names) > _PATH_ID_TABLES_SHOWN:
            shown += f" and {len(names) - _PATH_ID_TABLES_SHOWN} more"
        out.append(ConfigField(
            name=p,
            type=ParameterType.STRING,
            required=False,
            secret=False,
            ui_tier="basic",
            description=(
                f"Needed to sync {shown}. Leave empty if you don't sync those."
            ),
        ))
    return out


# Tables a path-ID field's description names before "and N more".
_PATH_ID_TABLES_SHOWN = 5


def _is_terminal_path_param(endpoint: str, param: str) -> bool:
    """True when ``{param}`` is the LAST path segment of ``endpoint`` — i.e. a
    single-item identifier (``/pet/{petId}``) rather than a collection-scoping
    ancestor (``/repos/{owner}/{repo}/issues``)."""
    segs = [s for s in (endpoint or "").strip("/").split("/") if s]
    return bool(segs) and segs[-1] == "{" + param + "}"


def _merge_auth_config_fields(
    config_fields: List[ConfigField],
    auth: AuthConfig,
    auth_undetermined: bool = False,
) -> List[ConfigField]:
    """Surface the credential a connection needs as a config field so the
    connection form actually collects it.

    A spec-derived OAuth2 / Bearer / API-key connector otherwise renders an
    empty (or path-param-only) configuration_schema — the UI has nowhere to
    enter a token, so test_connection can never authenticate (Petstore's OAuth2
    spec produced a schema with zero credential fields). We add the credential
    under the exact config key the rendered connector reads at runtime — see
    ``_get_headers`` in connector.py.j2: OAuth2/Bearer/custom-header read
    ``config["access_token"]``, api_key reads ``config["api_key"]``, basic reads
    ``config["username"]``/``config["password"]``. Added required=False;
    ``_gate_auth_credentials`` then decides whether it is required (offline QA
    fills a required field with a test value, qa.py ``_get_test_config``).
    secret=True so the UI masks it. Deduped against existing fields.

    ``auth_undetermined`` (F7): auth is `none` from spec-SILENCE. Add an OPTIONAL
    ``api_key`` field so a user CAN supply a credential for an auth-guarded API
    whose spec merely omitted its scheme — while a genuinely public API leaves it
    blank and the connector sends no auth header (identical to a plain none).
    """
    if auth is None or auth.type == AuthType.NONE:
        if auth_undetermined:
            existing = {f.name for f in config_fields}
            if "api_key" not in existing:
                return list(config_fields) + [ConfigField(
                    name="api_key",
                    type=ParameterType.STRING,
                    required=False,
                    secret=True,
                    description="API key, if this API requires one. Leave blank for public endpoints.",
                )]
        return config_fields
    existing = {f.name for f in config_fields}
    out = list(config_fields)

    def _add(name: str, description: str, secret: bool = True) -> None:
        if name not in existing:
            existing.add(name)
            out.append(ConfigField(
                name=name,
                type=ParameterType.STRING,
                required=False,
                secret=secret,
                description=description,
            ))

    # Surface a credential field for EVERY supported auth method (multi-auth),
    # not just the default — otherwise a user who picks a non-default method
    # (e.g. api_key on a connector whose default is oauth2) has no field to enter
    # it. Falls back to the single default type when no multi-auth list exists.
    # Iterate the FULL method objects (not just their types) so each single-secret
    # scheme can honor its interchangeable ``config_keys``. A credential already
    # surfaced under ANY alias — e.g. a vendor field like ``integration_token`` carried
    # in by _build_config_fields — must NOT get a second, redundant box: the runtime
    # auth dispatcher reads the token from the FIRST present config_key
    # (connector.py.j2 _get_headers), so a single field authenticates. Basic auth is
    # exempt — its keys (username, password) are DISTINCT required fields, not aliases.
    methods = list(auth.supported_methods or [])
    method_iter = (
        [(m.method, list(m.config_keys or [])) for m in methods]
        if methods
        else [(auth.type, list(_CANONICAL_CONFIG_KEYS.get(auth.type) or []))]
    )

    def _add_single_secret(canonical: str, description: str, aliases: List[str]) -> None:
        # Interchangeable aliases all resolve one secret; skip if any is already collected.
        if existing & set(aliases):
            return
        _add(canonical, description)

    for t, keys in method_iter:
        if t in (AuthType.API_KEY, AuthType.API_KEY_QUERY):
            _add_single_secret("api_key", "API key used to authenticate requests.", keys or ["api_key"])
        elif t == AuthType.BASIC:
            _add("username", "Username for HTTP Basic authentication.", secret=False)
            _add("password", "Password for HTTP Basic authentication.")
        elif t == AuthType.NONE:
            continue
        else:
            # BEARER / OAUTH2 / CUSTOM_HEADER read the token from the first present config_key.
            _add_single_secret(
                "access_token",
                "Access token / bearer credential used to authenticate requests.",
                keys or ["access_token", "token"],
            )

    # Extra co-required credential headers (Datadog-style AND auth) each need
    # their own secret field so the connection form collects every required token.
    for _h in (auth.extra_required_headers or []):
        for _k in (_h.config_keys or []):
            _add(_k, f"Credential for the required '{_h.header_name}' header.")
    return out


def _gate_auth_credentials(
    config_fields: List[ConfigField],
    auth: AuthConfig,
    doc_requires_auth: bool,
) -> None:
    """Say which case each credential is: required, or declared optional.

    Every credential field is added optional (``_merge_auth_config_fields``), and
    no method said so: stripe's bug, generated. The connection form and the
    orchestrator's pre-start gate then saved a connection with no token, and the
    auth contract (llm-service/tests/test_connector_auth_contract.py) refused it.

    When every operation of the document requires one non-oauth method
    (``doc_requires_auth``), its credential field becomes required, and so does
    each co-required header's (Datadog-style AND); ``config_aliases`` then lets
    the other spellings through. Anything one ``required`` list cannot say (an
    operation open to anonymous calls, alternative methods, no requirement in
    the document) declares ``credentials_optional`` on each method still
    ungated, and leaves the check to the first call. oauth methods are left
    alone: the Connect flow owns their credential. A field the generator
    already requires is kept as it is.
    """
    by_name = {f.name.lower(): f for f in config_fields}

    def _kind(m: SupportedAuthMethod) -> str:
        return getattr(m.method, "value", m.method)

    def _form_fields(m: SupportedAuthMethod) -> List[str]:
        # The fields the connection form renders for m (splitMethodCredentialKeys).
        keys = list(m.config_keys or [])
        if _kind(m) == "basic":
            return keys
        return [k for k in keys if k.lower() in by_name] or keys[:1]

    def _gated(m: SupportedAuthMethod) -> bool:
        return m.credentials_optional or any(
            k.lower() in by_name and by_name[k.lower()].required for k in _form_fields(m)
        )

    methods = [m for m in auth.declared_methods if _kind(m) not in ("oauth2", "oauth")]
    if doc_requires_auth and len(methods) == 1 and not methods[0].credentials_optional:
        keys = [k for k in _form_fields(methods[0]) if k.lower() in by_name]
        keys += [k for h in (auth.extra_required_headers or [])
                 for k in (h.config_keys or []) if k.lower() in by_name]
        if keys:
            for k in keys:
                by_name[k.lower()].required = True
            return
    if all(_gated(m) for m in methods):
        return
    if not auth.supported_methods:
        # A method derived from the flat auth fields: the flag goes on the connector.
        auth.credentials_optional = True
        return
    for m in methods:
        if not _gated(m):
            m.credentials_optional = True


def _merge_base_url_config_field(
    config_fields: List[ConfigField], base_url: str
) -> List[ConfigField]:
    """F8 — surface ``base_url`` as an editable per-connection config field.

    Self-hosted OSS runs on the user's OWN host, but the generator baked the
    spec's server URL as a hidden constant, so the connection form had nowhere to
    enter the instance URL — every request hit the baked default (a vendor cloud,
    ``localhost``, or a hostless ``/api``). The connector runtime already honours
    ``connection_config['base_url']`` (``configure_from_connection`` in
    connector.py.j2); the only gap was surfacing the field.

    Additive, optional, and DEFAULTED to the generate-time value → zero
    regression for fixed-SaaS (the default already works, the user ignores the
    field) while self-hosted users override it. Skipped when a ``base_url`` field
    already exists or a domain-derivation field (``helpdesk_domain_name``) already
    yields base_url."""
    existing = {f.name for f in config_fields}
    if "base_url" in existing or "helpdesk_domain_name" in existing:
        return config_fields
    return list(config_fields) + [ConfigField(
        name="base_url",
        type=ParameterType.STRING,
        required=False,
        secret=False,
        default=base_url or None,
        env_var="MCP_BASE_URL",
        description=(
            "Base URL of your API instance (e.g. https://your-host). Defaults to "
            "the value from the API spec — override it to point at your own "
            "self-hosted server."
        ),
    )]


def _build_config_fields(contract: GenerationContract) -> List[ConfigField]:
    """Convert RUNTIME_FIELDS fact into ConfigField objects."""
    out: List[ConfigField] = []
    fact = contract.get(Dimension.RUNTIME_FIELDS)
    if fact is None or not fact.is_present:
        return out
    seen: set[str] = set()
    for raw in fact.value or []:
        if not isinstance(raw, dict):
            continue
        name = (raw.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        out.append(ConfigField(
            name=name,
            type=ParameterType.STRING,
            required=bool(raw.get("required", True)),
            secret=bool(raw.get("secret", False)),
            default=raw.get("default"),
            description=str(raw.get("description") or ""),
            validation_regex=raw.get("validation_regex") or None,
        ))
    return out


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _infer_resource_name(base_url: str, api_name: str) -> str:
    """Infer a generic resource name from the API's base_url path or name."""
    if base_url:
        # /v1/customers → customers; /api → api
        path = base_url.rstrip("/").rsplit("/", 1)[-1]
        if path and path not in {"v1", "v2", "v3", "api", "rest", ""}:
            return _snake_case(path) or _snake_case(api_name) or "records"
    return _snake_case(api_name) or "records"


_SNAKE_RE_1 = _SNAKE_RE_2 = None


def _snake_case(s: str) -> str:
    """camelCase / PascalCase / kebab-case → snake_case."""
    global _SNAKE_RE_1, _SNAKE_RE_2
    if not s:
        return ""
    if _SNAKE_RE_1 is None:
        _SNAKE_RE_1 = re.compile(r"(.)([A-Z][a-z]+)")
        _SNAKE_RE_2 = re.compile(r"([a-z0-9])([A-Z])")
    s = s.replace("-", "_")
    s = _SNAKE_RE_1.sub(r"\1_\2", s)
    s = _SNAKE_RE_2.sub(r"\1_\2", s)
    s = re.sub(r"[^a-z0-9_]", "_", s.lower())
    s = re.sub(r"_+", "_", s).strip("_")
    if s and s[0].isdigit():
        s = "res_" + s
    return s
