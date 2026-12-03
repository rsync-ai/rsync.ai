"""
Discoverer — populates a `GenerationContract` from available signals.

This is the *coordinator* for the discovery phase. It does NOT itself probe
APIs (that's the job of utility modules in Phase 2/3). For Phase 0a, it
accepts user-provided hints and packages them into a contract; later phases
will plug in:
  - protocol_detector       (Phase 2)
  - graphql_introspection   (Phase 3)
  - vendor_registry         (Phase 0b)
  - existing docs_fetcher   (already present)

Keeping this module thin lets us evolve probes independently without breaking
the contract surface.

VERSION: 1.0.0
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from schemas.contract import (
    Dimension,
    Fact,
    FactSource,
    GenerationContract,
    Question,
    empty_contract,
)
from utils.graphql_doc_parser import parse_html_docs
from utils.graphql_introspection import IntrospectionResult, introspect, parse_introspection
from utils.pinned_dns import pinned_async_client
from src.utils.spec_limits import (
    SpecRefusedError,
    SpecUnreadableError,
    check_spec_size,
    parse_spec,
    read_capped,
)
from utils.openapi_discovery import (
    AuthSchemeType,
    DiscoveryStage,
    OpenAPIDiscoveryResult,
    SecurityScheme,
    auth_schemes_by_type,
    build_supported_auth_methods,
    co_required_credential_headers,
    every_operation_requires_auth,
    oauth_flow_from_schemes,
    discover_openapi_spec,
    infer_auth_header_from_endpoints,
    parse_openapi_spec,
)
from utils.auth_inferrer import infer_auth_type
from utils.protocol_detector import detect_protocol
from utils.discovery_telemetry import discovery_span, record_contract_state
from utils.session_store import new_session_id

from ._helpers import is_direct_spec_url
from .architect_rest import select_spec_endpoints
from utils.vendor_registry import ApiVariant, Vendor, find_vendor_by_host, get_vendor

logger = logging.getLogger(__name__)


def _httpx():
    """Lazy import — keeps unit tests offline."""
    try:
        import httpx  # type: ignore
        return httpx
    except ImportError:
        return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

async def start_discovery(
    api_name: str,
    docs_url: Optional[str] = None,
    protocol_hint: Optional[str] = None,    # "rest" | "graphql" | "openapi" | "auto"
    base_url_hint: Optional[str] = None,
    vendor_id: Optional[str] = None,        # e.g., "shopify"
    api_variant_id: Optional[str] = None,   # e.g., "admin-graphql"
    enable_live_introspection: bool = False,
    openapi_spec: Optional[str] = None,     # inline OpenAPI/Swagger (JSON/YAML)
    openapi_spec_url: Optional[str] = None, # URL to an OpenAPI/Swagger spec
    graphql_schema: Optional[str] = None,   # inline GraphQL introspection JSON
    graphql_endpoint: Optional[str] = None, # GraphQL endpoint for live introspection
    enable_reachability_probe: bool = False,  # credential-free endpoint + auth probe
) -> GenerationContract:
    """Bootstrap a discovery session.

    Order of operations:
      1. Vendor registry lookup (Tier 1 YAML + Tier 2 learned APIs)
      2. Probe pipeline (Phase 4): URL/HTML protocol detection + GraphQL
         introspection (live optional) + SDL/example doc parsing
      3. Explicit user hints override or fill remaining gaps
      4. Compute remaining questions + evaluate critical-dim coverage

    `enable_live_introspection` defaults False so unit tests stay offline;
    production callers (api-gateway) flip it on.
    """
    api_name = (api_name or "").strip().lower()
    if not api_name:
        raise ValueError("api_name is required")

    with discovery_span(
        "start",
        api_name=api_name,
        docs_url=docs_url or "",
        protocol_hint=protocol_hint or "",
        vendor_id=vendor_id or "",
        api_variant_id=api_variant_id or "",
        enable_live_introspection=enable_live_introspection,
    ) as _span:
        contract = empty_contract(session_id=new_session_id(), api_name=api_name)
        contract.metadata["docs_url"] = docs_url

        # --- Spec-first fast path ---
        # When the caller supplies (or pastes) a machine-readable contract —
        # OpenAPI/Swagger or GraphQL introspection — build the discovery
        # contract deterministically from it and skip the LLM/Context7 probe
        # entirely. This is the scalable path: any API with a spec generates
        # correct resources without per-API curation. Falls through to normal
        # discovery only if the spec can't be parsed.
        if openapi_spec or openapi_spec_url or graphql_schema or graphql_endpoint:
            spec_contract = await build_contract_from_spec(
                api_name,
                openapi_spec=openapi_spec,
                openapi_spec_url=openapi_spec_url,
                graphql_schema=graphql_schema,
                graphql_endpoint=graphql_endpoint,
                docs_url=docs_url,
                base_url=base_url_hint,
            )
            if spec_contract is not None:
                # Preserve the session id allocated above so the caller's
                # store.put()/return contract uses a stable id.
                spec_contract.session_id = contract.session_id
                spec_contract.metadata.setdefault("docs_url", docs_url)
                await _reachability_probe(spec_contract, enable_reachability_probe)
                spec_contract.questions = compute_questions(spec_contract)
                spec_contract.evaluate()
                record_contract_state(_span, spec_contract)
                return spec_contract
            logger.info(
                "spec-first discovery: no usable spec parsed for %s; "
                "falling through to standard discovery", api_name,
            )

        # --- Vendor / variant resolution (Tier 1 lookup) ---
        resolved_vendor_id = (vendor_id or api_name).strip().lower()
        vendor = get_vendor(resolved_vendor_id)
        resolved_variant_id = api_variant_id

        # Composite-name fallback: deployed connectors on disk use the
        # convention `{vendor}-{variant}` (e.g. `shopify-admin-graphql`,
        # `google-bigquery`). When the user — or a deep-link — passes that
        # full slug as `api_name`, the direct vendor lookup misses because
        # vendor_apis.yaml keys it as `shopify`, not `shopify-admin-graphql`.
        # Without this fallback, the wizard would punt to NEEDS INPUT and
        # ask non-experts for endpoint/auth/operations even though the
        # preset is fully populated. Walk the `-`-separated prefix until a
        # vendor matches; remainder becomes the variant id.
        if vendor is None and not vendor_id and "-" in resolved_vendor_id:
            parts = resolved_vendor_id.split("-")
            for i in range(len(parts) - 1, 0, -1):
                candidate_vendor = "-".join(parts[:i])
                candidate_variant = "-".join(parts[i:])
                v = get_vendor(candidate_vendor)
                if v is None:
                    continue
                # Only accept if the candidate variant actually exists on
                # the vendor — otherwise we'd silently bind the wrong API.
                if v.get_api(candidate_variant) is not None:
                    vendor = v
                    resolved_variant_id = resolved_variant_id or candidate_variant
                    logger.info(
                        "composite api_name=%r resolved to vendor=%r variant=%r",
                        api_name, candidate_vendor, candidate_variant,
                    )
                    break

        if vendor is not None:
            contract.set_fact(Fact(
                dimension=Dimension.VENDOR,
                value=vendor.id,
                confidence=1.0,
                source=FactSource.VENDOR_YAML if vendor.source_tier == 1 else FactSource.LEARNED_API,
                evidence=f"vendor resolved from {'curated YAML' if vendor.source_tier == 1 else 'learned APIs'}",
            ))
            variant: Optional[ApiVariant] = None
            if resolved_variant_id:
                variant = vendor.get_api(resolved_variant_id)
                if variant is None:
                    logger.info("api_variant_id=%r not found in vendor %r", resolved_variant_id, vendor.id)
            if variant is None and len(vendor.apis) == 1:
                variant = vendor.apis[0]
            if variant is None:
                variant = vendor.recommended_api()

            if variant is not None and (resolved_variant_id or len(vendor.apis) == 1):
                _apply_variant_to_contract(contract, vendor, variant)
            else:
                contract.metadata["available_variants"] = [
                    {
                        "id": a.id,
                        "name": a.name,
                        "protocol": a.protocol,
                        "recommended": a.recommended,
                        "reason": a.reason,
                    } for a in vendor.apis
                ]
        elif vendor_id:
            contract.set_fact(Fact(
                dimension=Dimension.VENDOR,
                value=vendor_id,
                confidence=0.7,
                source=FactSource.USER_PROVIDED,
                evidence=f"user-provided vendor '{vendor_id}' (not in registry)",
            ))

        # --- Probe pipeline (Phase 4) ---
        # Phase 12: always run probe when operations are missing OR when
        # protocol/base_url/auth aren't all confidently set. The probe is a
        # no-op for dimensions already filled, so this is safe.
        ops_missing = not contract.get(Dimension.OPERATIONS).is_present
        if ops_missing or not _has_complete_critical_facts(contract):
            # Vendor lookup may have set docs_url in metadata; prefer it
            effective_docs_url = docs_url or contract.metadata.get("docs_url")
            await _probe_pipeline(
                contract,
                docs_url=effective_docs_url,
                protocol_hint=protocol_hint,
                enable_live_introspection=enable_live_introspection,
            )

        # --- Explicit hints override or fill gaps ---
        if protocol_hint and protocol_hint.lower() in {"rest", "graphql", "openapi"}:
            contract.set_fact(Fact(
                dimension=Dimension.PROTOCOL,
                value=protocol_hint.lower(),
                confidence=1.0,
                source=FactSource.USER_PROVIDED,
                evidence="user-selected protocol",
            ))

        if base_url_hint:
            if _looks_like_valid_url(base_url_hint):
                contract.set_fact(Fact(
                    dimension=Dimension.BASE_URL,
                    value=base_url_hint,
                    confidence=0.95,
                    source=FactSource.USER_PROVIDED,
                    evidence="user-provided base URL",
                ))
            else:
                logger.info("Rejecting base_url_hint=%r (not a valid HTTP URL)", base_url_hint)

        await _reachability_probe(contract, enable_reachability_probe)
        contract.questions = compute_questions(contract)
        contract.evaluate()
        record_contract_state(_span, contract)
        return contract


def _apply_variant_to_contract(
    contract: GenerationContract,
    vendor: Vendor,
    variant: ApiVariant,
) -> None:
    """Populate facts from a chosen vendor API variant."""
    src = FactSource.VENDOR_YAML if vendor.source_tier == 1 else FactSource.LEARNED_API

    contract.set_fact(Fact(
        dimension=Dimension.API_VARIANT,
        value=variant.id,
        confidence=1.0,
        source=src,
        evidence=f"variant '{variant.name}' from {vendor.id}",
    ))
    contract.set_fact(Fact(
        dimension=Dimension.PROTOCOL,
        value=variant.protocol,
        confidence=1.0,
        source=src,
        evidence=f"vendor declares {variant.protocol}",
    ))
    contract.set_fact(Fact(
        dimension=Dimension.BASE_URL,
        value=variant.endpoint_template,
        confidence=1.0,
        source=src,
        evidence="vendor endpoint template (placeholders resolved at connection time)",
    ))

    # Auth type comes from auth_preset key — defer resolution to Phase 4
    # which will look it up in auth_rules.yaml. For now, mark as known
    # if a preset exists; Phase 4 will hydrate the actual type.
    if variant.auth_preset:
        contract.set_fact(Fact(
            dimension=Dimension.AUTH_TYPE,
            value=variant.auth_preset,        # key into auth_rules.yaml
            confidence=0.95,
            source=src,
            evidence=f"auth_preset='{variant.auth_preset}' (resolved at generation time)",
        ))

    # RUNTIME_FIELDS — emitted as part of the generated connector spec.
    if variant.runtime_config_fields:
        contract.set_fact(Fact(
            dimension=Dimension.RUNTIME_FIELDS,
            value=[
                {
                    "name": rf.name,
                    "required": rf.required,
                    "secret": rf.secret,
                    "default": rf.default,
                    "description": rf.description,
                    "validation_regex": rf.validation_regex,
                } for rf in variant.runtime_config_fields
            ],
            confidence=1.0,
            source=src,
            evidence="runtime fields declared by vendor entry",
        ))

    # Phase 12: thread supported auth methods through contract metadata so the
    # architect can populate spec.auth.supported_methods. The connector
    # template's runtime dispatcher reads this to handle multiple auth flows.
    if variant.supported_auth_methods:
        contract.metadata["supported_auth_methods"] = [
            {
                "method": sa.method,
                "header_name": sa.header_name,
                "header_prefix": sa.header_prefix,
                "config_keys": list(sa.config_keys),
                "description": sa.description,
                # api_key_query carries the credential in ?<query_param>=… — forward it
                # so the built spec's SUPPORTED_AUTH_METHODS keeps query_param and the
                # runtime actually injects the token into the URL. Omitting it here (while
                # this discover-time dict pre-empts the fast-path vendor injection, which
                # DOES forward query_param) silently dropped it → api_key_query 401s.
                "query_param": sa.query_param,
            } for sa in variant.supported_auth_methods
        ]

    # Surface the OAuth provider id when the vendor declares one. The
    # architect copies it to spec.auth.oauth_provider so the metadata
    # template emits `oauth_provider`, which the connection modal uses to
    # render the OAuth Connect button alongside the multi-auth picker.
    if variant.oauth_provider:
        contract.metadata["oauth_provider"] = variant.oauth_provider

    if variant.docs_url:
        contract.metadata["docs_url"] = variant.docs_url

    # OPERATIONS from vendor YAML — these are the curated, production-ready
    # operation list. Without setting this fact at discovery time the wizard
    # would prompt the user for operations even though the YAML already
    # ships them (e.g. Shopify Admin GraphQL ships shop/products/orders/
    # customers/collections/inventory_items). The architect re-uses the
    # full query_template later via `vendor_graphql_operations` metadata
    # injected by session_fast_path.
    op_names: List[str] = []
    if variant.protocol == "graphql" and variant.graphql_operations:
        op_names = [go.name for go in variant.graphql_operations if go.name]
    elif variant.protocol in ("rest", "openapi") and variant.rest_resources:
        op_names = [r.name for r in variant.rest_resources if r.name]
    if op_names:
        contract.set_fact(Fact(
            dimension=Dimension.OPERATIONS,
            value=op_names,
            confidence=1.0,
            source=src,
            evidence=f"{len(op_names)} operations curated in vendor YAML for {vendor.id}/{variant.id}",
        ))


async def confirm_answers(
    contract: GenerationContract,
    answers: Dict[str, Any],
) -> GenerationContract:
    """Apply user-provided answers to a contract and re-evaluate.

    `answers` is a flat dict keyed by Dimension.value (e.g., "auth_type": "bearer").
    Unknown keys are ignored (defensive — the UI may send extras).
    """
    with discovery_span(
        "confirm",
        session_id=contract.session_id,
        api_name=contract.api_name,
        answer_keys=list((answers or {}).keys()),
    ) as _span:
        contract = await _confirm_answers_inner(contract, answers)
        record_contract_state(_span, contract)
        return contract


async def _confirm_answers_inner(
    contract: GenerationContract,
    answers: Dict[str, Any],
) -> GenerationContract:
    for key, value in (answers or {}).items():
        try:
            dim = Dimension(key)
        except ValueError:
            logger.debug("Ignoring unknown answer key: %s", key)
            continue
        if value is None or (isinstance(value, str) and not value.strip()):
            continue

        # API_VARIANT picks trigger a vendor-aware variant application
        if dim is Dimension.API_VARIANT:
            vendor_fact = contract.get(Dimension.VENDOR)
            vendor = get_vendor(vendor_fact.value) if vendor_fact and vendor_fact.is_present else None
            if vendor is None:
                logger.warning("Rejecting api_variant answer: vendor unresolved")
                continue
            variant = vendor.get_api(str(value))
            if variant is None:
                logger.warning("Rejecting api_variant answer %r: not in vendor %r", value, vendor.id)
                continue
            _apply_variant_to_contract(contract, vendor, variant)
            # available_variants is no longer needed once chosen
            contract.metadata.pop("available_variants", None)
            continue

        # Validation per dimension
        if dim is Dimension.PROTOCOL and value not in {"rest", "graphql", "openapi"}:
            logger.warning("Rejecting protocol answer: %r", value)
            continue
        if dim is Dimension.BASE_URL and not _looks_like_valid_url(str(value)):
            logger.warning("Rejecting base_url answer: %r", value)
            continue
        if dim is Dimension.AUTH_TYPE and value not in {
            "bearer", "api_key", "api_key_query", "basic", "oauth2", "none", "custom_header",
        }:
            logger.warning("Rejecting auth_type answer: %r", value)
            continue
        if dim is Dimension.OPERATIONS:
            if not isinstance(value, list) or not value:
                logger.warning("Rejecting empty/non-list operations answer: %r", value)
                continue

        contract.set_fact(Fact(
            dimension=dim,
            value=value,
            confidence=1.0,
            source=FactSource.USER_PROVIDED,
            evidence="user confirmation",
        ))

    contract.questions = compute_questions(contract)
    contract.evaluate()
    return contract


# ---------------------------------------------------------------------------
# Question generation
# ---------------------------------------------------------------------------

def compute_questions(contract: GenerationContract) -> List[Question]:
    """Generate questions the user can actually answer.

    Policy (Phase 13d): the wizard never asks the user about *facts the
    documentation carries* — protocol, base_url, auth_type, and the list
    of operations are all extracted by the probe pipeline
    (utils/openapi_discovery + utils/auth_inferrer + protocol_detector +
    graphql_doc_parser). When the probe can't determine one of those,
    the contract's `evaluate()` step sets can_generate=False with a
    structured refusal_reason that the UI surfaces instead.

    Things we still ask the user (because only they can answer):
      - API_VARIANT when a vendor has multiple plausible APIs.
      - Detected operations as a confirm-and-trim multi-select (default
        = all checked) — keeps the affordance to opt out of noisy ops
        without burdening the user with naming them.
    """
    questions: List[Question] = []

    # API_VARIANT — when a vendor has multiple APIs and user hasn't picked.
    # Only the user can disambiguate which variant they want; nothing in
    # the docs tells us "I want admin vs storefront".
    variants = contract.metadata.get("available_variants") or []
    variant_fact = contract.get(Dimension.API_VARIANT)
    if variants and (variant_fact is None or not variant_fact.is_present):
        questions.append(Question(
            dimension=Dimension.API_VARIANT,
            prompt=f"Which {contract.api_name} API do you want to use?",
            kind="choice",
            choices=[
                {
                    "value": v["id"],
                    "label": v["name"] + (" (recommended)" if v.get("recommended") else ""),
                } for v in variants
            ],
            help_text="Multiple APIs are available — pick the one your integration needs.",
        ))

    # OPERATIONS — only when the probe DID detect names but the user might
    # want to opt some out. We never prompt with free-text "what operations
    # should this connector support?": the user doesn't know, and if the
    # probe found nothing, the contract's refusal_reason covers it.
    ops = contract.get(Dimension.OPERATIONS)
    if ops is None or not ops.is_present:
        summary = contract.metadata.get("operations_summary") or {}
        suggested = list(summary.get("names") or [])
        if suggested:
            choices = [{"value": n, "label": n} for n in suggested[:200]]
            questions.append(Question(
                dimension=Dimension.OPERATIONS,
                prompt=f"{len(suggested)} operations detected — confirm which to include",
                kind="multi_choice",
                choices=choices,
                default=suggested,
                help_text="All operations are selected by default. Uncheck any you don't need.",
            ))

    return questions


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Probe pipeline (Phase 4)
# ---------------------------------------------------------------------------


_FETCH_HTML_TIMEOUT = 10.0  # seconds
_DISCOVERER_UA = "ToolGen-Discoverer/1.0"


class _Fetched:
    """A response whose body was read under the spec cap (``text`` is empty
    unless the status is 200)."""

    __slots__ = ("status_code", "headers", "text")

    def __init__(self, status_code, headers, text: str):
        self.status_code = status_code
        self.headers = headers
        self.text = text


async def _ssrf_guarded_get(
    url: str,
    *,
    timeout: float,
    headers: Dict[str, str],
    max_redirects: int = 3,
) -> Optional[_Fetched]:
    """GET a user-supplied discovery URL with an SSRF guard on every hop.

    The discovery / spec-resolution path fetches arbitrary user-provided URLs
    (openapi_spec_url, docs_url) server-side, so an attacker could aim them at an
    internal / cloud-metadata address (169.254.169.254, localhost, RFC1918) — or
    use a public URL that 30x-redirects to one. httpx's own ``follow_redirects``
    would skip the per-hop check, so redirects are OFF and we follow them
    manually, re-validating each hop's host with ``_is_public_host`` (DNS
    resolution runs off the event loop). Returns the final response, or
    ``None`` when a hop is blocked / the redirect budget is exhausted.

    The body is streamed and refused past the spec limit (SpecTooLargeError),
    so a tiny request aiming openapi_spec_url / docs_url at a huge document
    never holds it whole in memory — the request-body middleware never sees it.

    This is the spec-resolution gate; it is NOT the allowlist-based doc fetcher
    in ``utils/fetch_manager.py`` (that path keeps its own allowlist).
    """
    httpx = _httpx()
    if httpx is None:
        return None
    current = url
    async with pinned_async_client(httpx, timeout=timeout, follow_redirects=False) as client:
        for _ in range(max_redirects + 1):
            if not await asyncio.to_thread(_is_public_host, current):
                logger.warning(
                    "SSRF guard blocked non-public host for discovery fetch: %s", current
                )
                return None
            async with client.stream("GET", current, headers=headers) as resp:
                status = getattr(resp, "status_code", None)
                if status is not None and 300 <= status < 400:
                    location = (resp.headers or {}).get("location")
                    if location:
                        current = urljoin(current, location)
                        continue
                if status != 200:
                    return _Fetched(status, resp.headers, "")
                text = await read_capped(resp, source_url=url)
                return _Fetched(status, resp.headers, text)
    logger.warning("SSRF guard: redirect budget exhausted for %s", url)
    return None


async def _fetch_html(url: str, timeout: float = _FETCH_HTML_TIMEOUT) -> Optional[str]:
    """Best-effort GET — returns None on any failure. SSRF-guarded
    (see _ssrf_guarded_get): docs_url is user-supplied, so non-public /
    redirect-to-internal hosts are rejected before the body is returned.

    The one failure it raises: SpecRefusedError for a URL that is itself a
    spec (``is_direct_spec_url``). There the refusal is the answer; None left
    the protocol undetected and the user with "missing: operations" instead of
    the size. A docs PAGE over the limit is still skipped."""
    if not url or not _looks_like_valid_url(url):
        return None
    try:
        resp = await _ssrf_guarded_get(
            url, timeout=timeout, headers={"User-Agent": _DISCOVERER_UA}
        )
        if resp is None or resp.status_code != 200:
            return None
        ct = (resp.headers.get("content-type") or "").lower()
        if "html" not in ct and "text" not in ct and ct != "":
            return None
        return resp.text
    except SpecRefusedError as e:
        if is_direct_spec_url(url):
            raise
        logger.debug("html fetch refused for %s: %s", url, e)
        return None
    except Exception as e:  # mining is best-effort
        logger.debug("html fetch failed for %s: %s", url, e)
        return None


async def _fetch_spec_body(url: str, timeout: float = _FETCH_HTML_TIMEOUT) -> Optional[str]:
    """GET an OpenAPI spec body — accepts JSON/YAML content types.

    Counterpart to _fetch_html, used when we already know the URL points
    at a spec (caller checked the .json/.yaml extension). Skips the
    content-type filter that _fetch_html applies for HTML mining.
    SSRF-guarded (see _ssrf_guarded_get): the URL is user-supplied
    (openapi_spec_url), so non-public / redirect-to-internal hosts are rejected.

    A spec over the size limit raises SpecRefusedError instead of returning
    None: None makes the caller fall back to scraping the docs, and the user
    never learns why the connector came out worse. Whether its parse fits in
    memory is checked by ``parse_spec`` when the caller parses it.
    """
    if not url or not _looks_like_valid_url(url):
        return None
    try:
        resp = await _ssrf_guarded_get(
            url, timeout=timeout, headers={"User-Agent": _DISCOVERER_UA}
        )
        if resp is None or resp.status_code != 200:
            return None
        text = resp.text
    except SpecRefusedError:
        raise
    except Exception as e:
        logger.debug("spec fetch failed for %s: %s", url, e)
        return None
    check_spec_size(text, source_url=url)
    return text


def _parse_graphql_schema(text: str) -> Tuple[IntrospectionResult, Dict[str, Any]]:
    """Inline introspection JSON -> (parsed, raw payload). parse_introspection
    wants the payload dict; accept either the raw body or a {"data": {...}}
    envelope. Runs in a worker thread (``parse_spec``)."""
    raw = json.loads(text)
    if isinstance(raw, dict) and "data" in raw:
        raw = raw["data"]
    return parse_introspection(raw), raw


def _has_complete_critical_facts(contract: GenerationContract) -> bool:
    """True when protocol + base_url + auth_type are all present at high
    confidence (operations may still be filled by the probe pipeline)."""
    for dim in (Dimension.PROTOCOL, Dimension.BASE_URL, Dimension.AUTH_TYPE):
        f = contract.get(dim)
        if f is None or not f.is_present or f.confidence < 0.9:
            return False
    return True


async def build_contract_from_spec(
    api_name: str,
    *,
    openapi_spec: Optional[str] = None,
    openapi_spec_url: Optional[str] = None,
    graphql_schema: Optional[str] = None,
    graphql_endpoint: Optional[str] = None,
    docs_url: Optional[str] = None,
    base_url: Optional[str] = None,
) -> Optional[GenerationContract]:
    """Build a confirmed GenerationContract directly from a machine-readable
    API contract — OpenAPI/Swagger (REST) or GraphQL introspection — bypassing
    the LLM/Context7 path entirely.

    This is the deterministic "spec-first" source: resources/operations come
    from the spec itself (complete, exact, repeatable) instead of being scraped
    from doc text by an LLM (partial, non-deterministic). It generalises to ANY
    API that publishes a spec, and lets a user paste their own swagger/openapi
    or GraphQL introspection.

    Returns a contract with ``can_generate`` evaluated, or ``None`` when no spec
    could be obtained / parsed (the caller then falls back to the agentic
    pipeline).
    """
    api_name = (api_name or "").strip().lower()
    if not api_name:
        return None

    contract = empty_contract(session_id=new_session_id(), api_name=api_name)
    if docs_url:
        contract.metadata["docs_url"] = docs_url

    is_graphql = bool(graphql_schema or graphql_endpoint)

    if is_graphql:
        contract.set_fact(Fact(
            dimension=Dimension.PROTOCOL,
            value="graphql",
            confidence=1.0,
            source=FactSource.USER_PROVIDED,
            evidence="GraphQL schema/endpoint supplied to /v1/generate",
        ))

        result: Optional[IntrospectionResult] = None
        raw_introspection: Optional[Dict[str, Any]] = None

        # 1) Inline introspection JSON (user-pasted), parsed off the event loop.
        if graphql_schema:
            try:
                result, raw_introspection = await parse_spec(graphql_schema, _parse_graphql_schema)
            except SpecRefusedError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning("build_contract_from_spec: parse_introspection failed: %s", e)
                result = None

        # 2) Live introspection against the endpoint. SSRF guard: graphql_endpoint
        #    is user-supplied and POSTed to server-side, so reject non-public hosts
        #    (169.254.169.254 / localhost / RFC1918) before probing. introspect()
        #    POSTs with httpx redirects disabled, so a single pre-fetch host check
        #    suffices (no redirect-follow to re-validate).
        if (result is None or not getattr(result, "total_operations", 0)) and graphql_endpoint:
            if not await asyncio.to_thread(_is_public_host, graphql_endpoint):
                logger.warning(
                    "SSRF guard blocked non-public graphql_endpoint: %s", graphql_endpoint
                )
            else:
                try:
                    probe = await introspect(graphql_endpoint)
                    if probe.success and probe.result is not None:
                        result = probe.result
                        raw_introspection = getattr(probe, "raw", None)
                except SpecRefusedError:
                    raise
                except Exception as e:  # noqa: BLE001
                    logger.warning("build_contract_from_spec: live introspection failed: %s", e)

        if result is None or not getattr(result, "total_operations", 0):
            return None

        # Persist the RAW introspection payload so the deterministic fast-path
        # (which re-reads the contract from the session store, losing the parsed
        # IntrospectionResult object) can re-`parse_introspection` it and feed
        # type-correct selection sets to the GraphQL architect. Without this the
        # fast path falls back to a blind name heuristic that emits Relay
        # edges/node for every plural field — invalid on non-Relay APIs.
        if raw_introspection is not None:
            contract.metadata["graphql_introspection_raw"] = raw_introspection

        ops = _operations_summary(result)
        contract.set_fact(Fact(
            dimension=Dimension.OPERATIONS,
            value=ops["names"],
            confidence=1.0,
            source=FactSource.INTROSPECTION,
            evidence=f"{result.total_operations} operations from GraphQL introspection",
        ))
        contract.metadata["operations_summary"] = ops

        endpoint = graphql_endpoint or base_url
        if endpoint:
            contract.set_fact(Fact(
                dimension=Dimension.BASE_URL,
                value=endpoint,
                confidence=1.0,
                source=FactSource.USER_PROVIDED,
                evidence="GraphQL endpoint supplied to /v1/generate",
            ))

        # Introspection cannot reveal auth. Default to bearer (the dominant
        # GraphQL convention; e.g. GitHub, Shopify). The user supplies the
        # actual token at connection time; runtime supports overriding.
        if not contract.get(Dimension.AUTH_TYPE).is_present:
            contract.set_fact(Fact(
                dimension=Dimension.AUTH_TYPE,
                value="bearer",
                confidence=0.7,
                source=FactSource.HEURISTIC,
                evidence="GraphQL default (introspection does not expose auth)",
            ))

    else:
        # REST / OpenAPI.
        if not (openapi_spec or openapi_spec_url or docs_url):
            return None
        contract.set_fact(Fact(
            dimension=Dimension.PROTOCOL,
            value="openapi" if (openapi_spec or openapi_spec_url) else "rest",
            confidence=1.0,
            source=FactSource.USER_PROVIDED if (openapi_spec or openapi_spec_url) else FactSource.HEURISTIC,
            evidence="OpenAPI spec supplied to /v1/generate" if (openapi_spec or openapi_spec_url)
                     else "REST auto-discovery from docs_url",
        ))

        # Honour an explicit caller-supplied base_url over the spec's
        # servers[0].url. OpenAPI `servers` entries are frequently RELATIVE
        # (e.g. "/api/v3"), which renders a broken relative default in the
        # connector; a base_url passed to /v1/generate is authoritative. Set it
        # at confidence 1.0 so _rest_probe (which writes servers[0].url at 0.95)
        # does not override it. Mirrors the GraphQL branch above.
        if base_url and base_url.strip():
            contract.set_fact(Fact(
                dimension=Dimension.BASE_URL,
                value=base_url.strip(),
                confidence=1.0,
                source=FactSource.USER_PROVIDED,
                evidence="base_url supplied to /v1/generate",
            ))

        # _rest_probe fills BASE_URL / OPERATIONS / AUTH_TYPE from the spec
        # (inline, direct URL, or well-known-path discovery from docs_url).
        await _rest_probe(
            contract,
            docs_url=openapi_spec_url or docs_url,
            html=None,
            inline_spec=openapi_spec,
        )

        ops = contract.get(Dimension.OPERATIONS)
        # Only treat as spec-first when operations actually came from a parsed
        # OpenAPI spec — otherwise (no spec found, only weak doc signals) defer
        # to the agentic pipeline rather than emit a hollow connector.
        if not (ops and ops.is_present and ops.source == FactSource.OPENAPI_SPEC):
            return None

        # Reaching here means a real spec was parsed (OPERATIONS came from
        # FactSource.OPENAPI_SPEC, asserted above) yet AUTH_TYPE is still unset:
        # Step 1 found no securityScheme AND the name-based override / doc-keyword
        # inference in _rest_probe committed nothing. An OpenAPI operation cannot
        # require a scheme that isn't declared, so a parsed spec with zero schemes
        # is a POSITIVE no-auth signal → infer `none`. This is the spec-first half
        # of the G1 no-auth inference (CAPABILITIES.md): a public API must ship
        # auth_type=none, not a bogus credential field the modal demands but the
        # API ignores.
        #
        # Real-auth APIs are unaffected: a declared scheme sets AUTH_TYPE in Step 1
        # (so we never reach here), and a known vendor that omits the scheme (e.g.
        # GitHub's apis.guru spec — the D5 case) is committed by the connector_-
        # override path in _rest_probe Step 2 before this. The only residual risk —
        # a spec that omits its scheme AND is unknown AND needs auth — is caught at
        # /v1/discover time by the reachability probe, which upgrades none → the
        # live-challenged scheme on a 401/403 (see _reachability_probe). We infer
        # `none` ONLY from a machine-readable spec, never from the no-spec path.
        if not contract.get(Dimension.AUTH_TYPE).is_present:
            contract.set_fact(Fact(
                dimension=Dimension.AUTH_TYPE,
                value="none",
                confidence=0.7,
                source=FactSource.OPENAPI_SPEC,
                evidence="OpenAPI spec declares no securityScheme — public/no-auth API",
            ))
            # F7 — `none` here is inferred from spec-SILENCE (no scheme AND no
            # recovered header signal), not a confirmed-public API. Mark it so the
            # architect emits a connector that STILL injects an optional credential
            # when the user configures one — a genuinely public API sends nothing
            # (unchanged), but an auth-guarded API whose spec merely omitted its
            # scheme can authenticate without regeneration. The live reachability
            # probe (/v1/discover) may still UPGRADE this to a concrete scheme.
            contract.metadata["auth_undetermined"] = True

    contract.evaluate()
    return contract


def _is_public_host(url: str) -> bool:
    """True iff every IP the URL's host resolves to is a global (public) address.

    SSRF guard for probing an *arbitrary user-provided* base URL: the
    allowlist-based doc-fetch validator is the wrong gate here (it would block
    legitimate API hosts), so we instead allow any public host but reject
    private / loopback / link-local / reserved / multicast targets. Best-effort:
    a DNS failure or any non-global IP returns False. Blocking — call off the
    event loop.
    """
    try:
        host = urlparse(url).hostname
    except Exception:
        return False
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return False
    if not infos:
        return False
    for info in infos:
        ip = info[4][0]
        try:
            addr = ipaddress.ip_address(ip.split("%")[0])
        except ValueError:
            return False
        if not addr.is_global or addr.is_multicast:
            return False
    return True


async def _reachability_probe(
    contract: GenerationContract,
    enabled: bool,
) -> None:
    """Credential-free reachability + auth-confirmation probe.

    At discovery time we have NO user credentials, so we can't preview data —
    but we CAN prove the endpoint is real and confirm the inferred auth scheme:
    an unauthenticated GET to the base URL that returns 401/403 with a
    ``WWW-Authenticate`` header tells us the host resolves over TLS *and* which
    auth scheme it challenges for. The full data preview (which needs the
    user's token) belongs at connection-test time, not here.

    Best-effort; never raises. Off by default so unit tests stay offline — the
    ``/v1/discover`` route flips it on. Writes
    ``contract.metadata['reachability_probe']`` and may boost the AUTH_TYPE
    fact's confidence when the live challenge agrees with the inferred scheme.
    """
    if not enabled:
        return
    base_fact = contract.get(Dimension.BASE_URL)
    if not base_fact or not base_fact.is_present or not isinstance(base_fact.value, str):
        return
    base_url = base_fact.value
    # Skip templated base URLs (e.g. https://{shop}.myshopify.com) and junk.
    if "{" in base_url or not _looks_like_valid_url(base_url):
        return

    httpx = _httpx()
    if httpx is None:
        return

    # SSRF guard — allow any *public* host (the base URL is explicit user input,
    # so the doc-fetch allowlist doesn't apply) but block private / loopback /
    # reserved targets. DNS resolution runs off the event loop.
    try:
        public = await asyncio.to_thread(_is_public_host, base_url)
    except Exception as e:  # noqa: BLE001
        logger.debug("reachability probe: host check raised for %s: %s", base_url, e)
        return
    if not public:
        contract.metadata["reachability_probe"] = {
            "reachable": False,
            "status": None,
            "auth_confirmed": False,
            "detail": "endpoint host is private, blocked, or could not be resolved",
            "www_authenticate": None,
        }
        return

    probe: Dict[str, Any] = {
        "reachable": False,
        "status": None,
        "auth_confirmed": False,
        "detail": "",
        "www_authenticate": None,
    }
    try:
        async with pinned_async_client(httpx, timeout=5.0, follow_redirects=False) as client:
            resp = await client.get(
                base_url, headers={"User-Agent": "rsync-toolgen-probe/1.0"}
            )
        status = resp.status_code
        www = resp.headers.get("www-authenticate", "") or ""
        probe["reachable"] = True
        probe["status"] = status
        probe["www_authenticate"] = www or None

        low = www.lower()
        scheme: Optional[str] = None
        if "bearer" in low:
            scheme = "bearer"
        elif "basic" in low:
            scheme = "basic"
        elif "oauth" in low or "openid" in low:
            scheme = "oauth2"
        elif "digest" in low:
            scheme = "bearer"

        if status in (401, 403):
            auth_fact = contract.get(Dimension.AUTH_TYPE)
            # G1 safety net: when a spec declared no auth (auth_type=none) but
            # the live endpoint challenges for a credential, the 401/403 is a
            # positive credential signal that overrides the spec's omission. This
            # is the deliberate mitigation for the rare "spec omits its scheme AND
            # the API actually needs auth" case.
            spec_said_none = bool(
                auth_fact and auth_fact.is_present and auth_fact.value == "none"
            )
            if scheme:
                probe["auth_confirmed"] = scheme
                probe["detail"] = f"HTTP {status}; WWW-Authenticate confirms {scheme}"
                if auth_fact and auth_fact.is_present and auth_fact.value == scheme:
                    contract.set_fact(Fact(
                        dimension=Dimension.AUTH_TYPE,
                        value=auth_fact.value,
                        confidence=min(1.0, float(auth_fact.confidence) + 0.1),
                        source=auth_fact.source,
                        evidence=f"{auth_fact.evidence} [confirmed live by WWW-Authenticate]",
                    ))
                elif spec_said_none:
                    # Upgrade none → the exact live-challenged scheme.
                    contract.set_fact(Fact(
                        dimension=Dimension.AUTH_TYPE,
                        value=scheme,
                        confidence=0.9,
                        source=FactSource.HEURISTIC,
                        evidence=f"spec declared no auth, but live HTTP {status} WWW-Authenticate requires {scheme}",
                    ))
            else:
                probe["detail"] = f"HTTP {status} (auth required; no scheme in WWW-Authenticate)"
                if spec_said_none:
                    # Positive credential signal of UNKNOWN type → bearer as the
                    # conservative last resort (better an unused token field than a
                    # connector that silently sends no auth to a guarded endpoint).
                    contract.set_fact(Fact(
                        dimension=Dimension.AUTH_TYPE,
                        value="bearer",
                        confidence=0.6,
                        source=FactSource.HEURISTIC,
                        evidence=f"spec declared no auth, but live HTTP {status} requires a credential (scheme unspecified)",
                    ))
        elif status is not None and 200 <= status < 300 and not www:
            # Non-challenge success (200/204/…, no WWW-Authenticate): the
            # endpoint answered an unauthenticated GET without demanding a
            # credential → it is public. Record that, and — symmetric to the
            # none→scheme UPGRADE above — DOWNGRADE a low-confidence heuristic
            # bearer guess back to "none". This fixes the GraphQL case: an
            # introspected public API (e.g. countries.trevorblades.com → HTTP
            # 204) otherwise keeps the bearer DEFAULT that
            # build_contract_from_spec stamps on every GraphQL contract and
            # ships a connector that falsely advertises bearer auth. Strictly
            # gated to the heuristic GraphQL bearer default — vendor-preset
            # (VENDOR_YAML/LEARNED_API), user-provided, and live-confirmed auth
            # facts are never touched.
            probe["detail"] = f"HTTP {status} (endpoint public — no auth challenge)"
            auth_fact = contract.get(Dimension.AUTH_TYPE)
            proto_fact = contract.get(Dimension.PROTOCOL)
            is_graphql = bool(proto_fact and proto_fact.is_present and proto_fact.value == "graphql")
            if (
                is_graphql
                and auth_fact and auth_fact.is_present
                and auth_fact.value == "bearer"
                and auth_fact.source == FactSource.HEURISTIC
            ):
                probe["auth_confirmed"] = "none"
                contract.set_fact(Fact(
                    dimension=Dimension.AUTH_TYPE,
                    value="none",
                    confidence=0.8,
                    source=FactSource.HEURISTIC,
                    evidence=f"live HTTP {status} with no WWW-Authenticate challenge — endpoint public (no auth)",
                ))
        else:
            probe["detail"] = f"HTTP {status} (host reachable)"
    except Exception as e:  # noqa: BLE001
        logger.debug("reachability probe failed for %s: %s", base_url, e)
        probe["detail"] = f"network error: {type(e).__name__}"

    contract.metadata["reachability_probe"] = probe


async def _probe_pipeline(
    contract: GenerationContract,
    docs_url: Optional[str],
    protocol_hint: Optional[str],
    enable_live_introspection: bool,
) -> None:
    """Run the deterministic discovery probes.

    Steps (best-effort; raises only SpecRefusedError, for a docs URL that is
    itself a spec too large to read — see _fetch_html — or a live
    introspection answer too large to read — see introspect):
      1. Fetch docs HTML (skip if no URL)
      2. Detect protocol from URL + HTML signals
      3. If GraphQL detected: parse SDL/example queries from HTML to fill
         the OPERATIONS dimension; optionally probe a live introspection
         endpoint when `enable_live_introspection` is True.
    """
    html = None
    if docs_url:
        html = await _fetch_html(docs_url)

    # --- Protocol detection ---
    if not contract.get(Dimension.PROTOCOL).is_present:
        guess = detect_protocol(url=docs_url, html=html)
        evidences = guess.evidence
        if guess.confidence >= 0.5:
            contract.set_fact(Fact(
                dimension=Dimension.PROTOCOL,
                value=guess.protocol,
                confidence=guess.confidence,
                source=FactSource.HEURISTIC,
                evidence=f"detector aggregate ({len(evidences)} signals)",
            ))
            contract.metadata.setdefault("protocol_evidence", []).extend([
                {
                    "signal": e.signal,
                    "protocol": e.protocol,
                    "weight": e.weight,
                    "detail": e.detail,
                } for e in evidences
            ])

    # Resolve effective protocol (probe result OR user hint)
    proto = None
    pf = contract.get(Dimension.PROTOCOL)
    if pf and pf.is_present:
        proto = pf.value
    elif protocol_hint and protocol_hint.lower() in {"rest", "graphql", "openapi"}:
        proto = protocol_hint.lower()

    # --- GraphQL operations from HTML doc parser ---
    if proto == "graphql" and html and not contract.get(Dimension.OPERATIONS).is_present:
        try:
            doc_result = parse_html_docs(html)
        except Exception as e:
            logger.debug("html doc parser failed: %s", e)
            doc_result = None

        if doc_result and (doc_result.queries or doc_result.mutations):
            ops = _operations_summary(doc_result)
            # Doc-parsed operations are *candidates*, not authoritative. Even
            # when an SDL anchor was found, the docs page might be a tutorial
            # schema (Contentful's "lessonCollection" / "germanUser" pattern)
            # rather than the real API's queryable surface. Setting
            # confidence below MIN_CRITICAL_CONFIDENCE (0.6) means the
            # contract won't unlock can_generate from doc-parse alone —
            # the user must confirm via live introspection or vendor YAML.
            # The names still surface in operations_summary so the UI can
            # show "detected via docs (low confidence)" and let the
            # operations multi-select pre-populate.
            contract.set_fact(Fact(
                dimension=Dimension.OPERATIONS,
                value=ops["names"],
                confidence=0.5,
                source=FactSource.DOC_PARSE,
                evidence=(
                    f"{len(doc_result.queries)} queries, "
                    f"{len(doc_result.mutations)} mutations parsed from docs "
                    "(candidate names — needs introspection or vendor confirmation)"
                ),
            ))
            contract.metadata["operations_summary"] = ops

    # --- Live introspection (opt-in) ---
    if (
        proto == "graphql"
        and enable_live_introspection
        and not _operations_have_high_confidence(contract)
    ):
        # Try the docs URL as a candidate endpoint first (low-success but free)
        endpoint = docs_url if docs_url and "/graphql" in (docs_url or "") else None
        # SSRF guard: docs_url is user-supplied and POSTed server-side, so reject
        # non-public hosts (169.254.169.254 / localhost / RFC1918) before probing,
        # mirroring build_contract_from_spec (:744). introspect() POSTs with httpx
        # redirects disabled, so a single pre-fetch host check suffices.
        if endpoint and not await asyncio.to_thread(_is_public_host, endpoint):
            logger.warning("SSRF guard blocked non-public docs_url endpoint: %s", endpoint)
            endpoint = None
        if endpoint:
            probe = await introspect(endpoint)
            if probe.success and probe.result is not None:
                ops = _operations_summary(probe.result)
                contract.set_fact(Fact(
                    dimension=Dimension.OPERATIONS,
                    value=ops["names"],
                    confidence=1.0,
                    source=FactSource.INTROSPECTION,
                    evidence=(
                        f"introspected {probe.result.total_operations} operations"
                        + (" (minimal fallback)" if probe.fallback_used else "")
                    ),
                ))
                contract.metadata["operations_summary"] = ops
                # Introspection also gives us the endpoint authoritative-ly
                if not contract.get(Dimension.BASE_URL).is_present:
                    contract.set_fact(Fact(
                        dimension=Dimension.BASE_URL,
                        value=endpoint,
                        confidence=1.0,
                        source=FactSource.INTROSPECTION,
                        evidence="endpoint responded to __schema query",
                    ))

    # --- REST / OpenAPI inference from docs ---
    # The REST equivalent of the GraphQL branch above. Calls the same
    # OpenAPI discovery used at generation time (utils/openapi_discovery.py
    # via docs_fetcher.py → doc_researcher) and the auth-keyword inference
    # used by architect.py, so the wizard inherits all the existing
    # extraction logic without asking the user about facts the docs carry.
    if proto in {"rest", "openapi"}:
        await _rest_probe(contract, docs_url=docs_url, html=html)


def _operations_have_high_confidence(contract: GenerationContract) -> bool:
    f = contract.get(Dimension.OPERATIONS)
    return bool(f and f.is_present and f.confidence >= 0.9)


# ---------------------------------------------------------------------------
# REST / OpenAPI probe — fills BASE_URL, OPERATIONS, AUTH_TYPE from docs
# ---------------------------------------------------------------------------

# Maps OpenAPI security scheme types to rsync.ai's canonical auth_type values.
# These four are what the connector runtime + spec.auth.method understand:
# bearer / api_key / basic / oauth2 / none. Anything we can't classify
# leaves AUTH_TYPE empty so the architect's fallback (auth_inferrer) runs.
def _scheme_to_auth_type(scheme: SecurityScheme) -> Optional[str]:
    st = scheme.scheme_type
    if st == AuthSchemeType.HTTP_BEARER:
        return "bearer"
    if st == AuthSchemeType.HTTP_BASIC:
        return "basic"
    if st == AuthSchemeType.API_KEY:
        # apiKey carried in the URL query string (e.g. ?api_token=…) is a
        # distinct wire format from the header variant — keep them apart so the
        # connector injects the credential where the API actually reads it.
        return "api_key_query" if scheme.api_key_in == "query" else "api_key"
    if st == AuthSchemeType.OAUTH2 or st == AuthSchemeType.OPENID_CONNECT:
        return "oauth2"
    return None


def _pick_primary_scheme(schemes: List[SecurityScheme]) -> Optional[SecurityScheme]:
    """Prefer OAuth2 → Bearer → API key → Basic when an API offers multiple.

    Matches the practical priority operators expect: OAuth is the most
    capable, basic is the weakest. When no scheme maps to a canonical
    rsync.ai auth_type, returns the first scheme so the caller can still
    surface evidence (and the architect's fallback can re-infer).
    """
    if not schemes:
        return None
    priority = [
        AuthSchemeType.OAUTH2,
        AuthSchemeType.OPENID_CONNECT,
        AuthSchemeType.HTTP_BEARER,
        AuthSchemeType.API_KEY,
        AuthSchemeType.HTTP_BASIC,
    ]
    for p in priority:
        for s in schemes:
            if s.scheme_type == p:
                return s
    return schemes[0]


# Hosts that serve a spec FILE from a repository, never the API it describes. A
# relative server URL resolved there would bake the code host as the base_url.
_CODE_HOSTS = frozenset({
    "raw.githubusercontent.com",
    "gist.githubusercontent.com",
    "github.com",
    "gitlab.com",
    "bitbucket.org",
})


def _spec_server_url(result: OpenAPIDiscoveryResult) -> Optional[str]:
    """The absolute base URL a spec declares, resolving a relative one.

    OpenAPI 3 resolves a relative ``servers[0].url`` ('/api/v3') against the
    URL the document is served from (petstore3 serves its spec at
    /api/v3/openapi.json and declares '/api/v3'). ``parse_base_url`` refuses a
    relative URL (F9: the spec alone has no host), so it arrives here as
    ``relative_server_url``. With no location (a pasted spec) or a location on a
    code host, there is no host to resolve against: None, and the contract keeps
    its ``missing: base_url`` refusal."""
    if result.base_url:
        return result.base_url
    rel, spec_url = result.relative_server_url, result.spec_url
    if not rel or not spec_url:
        return None
    spec_host = (urlparse(spec_url).hostname or "").lower()
    if not spec_host or spec_host in _CODE_HOSTS:
        return None
    joined = urljoin(spec_url, rel)
    parsed = urlparse(joined)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return joined.rstrip("/") or joined


async def _rest_probe(
    contract: GenerationContract,
    docs_url: Optional[str],
    html: Optional[str],
    inline_spec: Optional[str] = None,
) -> None:
    """REST/OpenAPI equivalent of the GraphQL branches above.

    Steps (best-effort; raises only SpecRefusedError, for a spec too large
    to read — see _fetch_spec_body — or a pasted spec that does not parse):
      1. discover_openapi_spec — finds OpenAPI/Swagger spec via the docs URL
         or HTML link mining. When found, fills BASE_URL, OPERATIONS, and
         AUTH_TYPE from the spec.
      2. infer_auth_type fallback — when (1) didn't surface auth (no spec,
         or spec lacked security schemes), parse the docs HTML with the
         same keyword classifier the architect already uses at generation
         time. This catches Stripe-style API-key docs, Bearer-token docs,
         OAuth2 docs, etc., without requiring an OpenAPI spec.

    The contract carries an `openapi_discovery` payload in metadata for
    the UI to surface "operations detected from spec" as evidence.
    """
    if not contract.api_name:
        return

    # Step 1: OpenAPI spec discovery
    base_url_for_probe = None
    base_fact = contract.get(Dimension.BASE_URL)
    if base_fact and base_fact.is_present and isinstance(base_fact.value, str):
        base_url_for_probe = base_fact.value

    # If the user pasted a direct spec URL (.json/.yaml), trust it: fetch
    # the bytes and parse directly. This bypasses the allowlist-based URL
    # validator (utils/url_validator) which is designed for crawler-style
    # link mining where the URL came from a docs page we don't know. The URL
    # is explicit user input from the wizard, but it is STILL SSRF-guarded:
    # the fetch below goes through _fetch_spec_body -> _ssrf_guarded_get ->
    # _is_public_host, which rejects link-local / loopback / RFC1918 targets
    # (e.g. the cloud metadata endpoint) and re-validates every redirect hop.
    # Do not remove that guard on the assumption "user input is trusted".
    direct_spec_url = docs_url if is_direct_spec_url(docs_url) else None

    result: OpenAPIDiscoveryResult = OpenAPIDiscoveryResult(success=False)

    # Inline spec body (user-pasted OpenAPI/Swagger) takes precedence over any
    # fetch/discovery — it's explicit, authoritative user input. Parsing it
    # here lets it reuse the exact same fact-application logic below.
    if inline_spec:
        try:
            result = await parse_spec(inline_spec, parse_openapi_spec)
            if result.success:
                result.discovery_stage = DiscoveryStage.METADATA
        except SpecRefusedError:
            raise
        except Exception as e:  # noqa: BLE001
            # The parser's own text can quote the document, so it stays in the log.
            logger.debug("parse_openapi_spec failed for inline spec: %s", e)
            result = OpenAPIDiscoveryResult(success=False, error="it is not valid JSON or YAML")
        # The pasted document is the source. One that does not parse is refused:
        # falling through to discovery below built the connector from whatever
        # the network served instead.
        if not result.success:
            reason = result.error or "it is not an OpenAPI or Swagger document"
            raise SpecUnreadableError(
                f"The OpenAPI document could not be read: {reason}. Nothing was "
                "fetched from the network; fix the document and retry."
            )

    if not result.success and direct_spec_url:
        spec_body = await _fetch_spec_body(direct_spec_url)
        if spec_body:
            try:
                result = await parse_spec(spec_body, parse_openapi_spec, source_url=direct_spec_url)
                if result.success:
                    result.spec_url = direct_spec_url
                    result.discovery_stage = DiscoveryStage.METADATA
            except SpecRefusedError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.debug("parse_openapi_spec failed for direct URL %s: %s", direct_spec_url, e)
                result = OpenAPIDiscoveryResult(success=False)

    if not result.success:
        # Fall back to the allowlist-gated discovery (mines HTML for spec
        # links, hits well-known paths). Used when the user gave us a docs
        # landing page rather than a direct spec URL.
        try:
            result = await discover_openapi_spec(
                service_name=contract.api_name,
                base_url=base_url_for_probe,
                metadata_spec_url=None,
                html_content=html,
            )
        except SpecRefusedError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.debug("openapi discovery failed: %s", e)
            result = OpenAPIDiscoveryResult(success=False)

    if result.success:
        contract.metadata["openapi_discovery"] = {
            "spec_url": result.spec_url,
            "spec_version": result.spec_version,
            "discovery_stage": result.discovery_stage.value if result.discovery_stage else None,
            "endpoints_count": len(result.endpoints),
            "security_schemes_count": len(result.security_schemes),
        }

        # BASE_URL — from spec.servers[0].url. Only set if the spec gave us
        # something better than what we already had.
        resolved_base = _spec_server_url(result)
        if resolved_base and (
            base_fact is None
            or not base_fact.is_present
            or (base_fact.confidence or 0) < 0.9
        ):
            contract.set_fact(Fact(
                dimension=Dimension.BASE_URL,
                value=resolved_base,
                confidence=0.95,
                source=FactSource.OPENAPI_SPEC,
                evidence=f"servers[0].url from OpenAPI spec at {result.spec_url or 'discovered location'}",
            ))

        # OPERATIONS — list of operation_id / "METHOD path".
        if result.endpoints and not _operations_have_high_confidence(contract):
            names: List[str] = []
            # Preserve full endpoint structure so downstream consumers
            # (architect_rest, write_detector, mock_profile builder) can
            # derive supports_create / supports_update / supports_delete
            # from real HTTP verbs instead of re-deriving from doc text.
            # Without this, write_detector falls back to ResourceSynthesizer
            # over Context7 docs and undercounts write endpoints for any API
            # whose docs index is sparse (Petstore: 8 write endpoints in spec,
            # 0 detected before this change).
            endpoint_dicts: List[Dict[str, Any]] = []
            for ep in result.endpoints:
                name = ep.operation_id or f"{ep.method.upper()} {ep.path}"
                names.append(name)
                endpoint_dicts.append({
                    "path": ep.path,
                    "method": ep.method.upper(),
                    "operation_id": ep.operation_id or name,
                    "description": ep.summary or ep.description or "",
                    # Compact spec-derived hints (GET only) so the architect can
                    # set real pagination / cursor / data-key / id_field.
                    "pagination_hint": ep.pagination_hint or {},
                    "record_hint": ep.record_hint or {},
                    # Required non-auth headers (e.g. Notion-Version) the API
                    # demands on every call; aggregated by the architect into
                    # spec.default_headers and emitted in _get_headers().
                    "header_hint": getattr(ep, "header_hint", None) or {},
                    # Write-body wire encoding (form|json|none) so the architect can
                    # set a connector-level write_content_type for form-only APIs
                    # (Twilio classic ignores JSON bodies → all creates 400).
                    "write_content_type": getattr(ep, "write_content_type", "none"),
                })
            # A large spec is ranked whole, then only its top resources'
            # endpoints are kept (select_spec_endpoints); `total` stays the
            # spec's real operation count.
            kept, resources_dropped = select_spec_endpoints(endpoint_dicts)
            ops_summary = {
                "names": [ep["operation_id"] for ep in kept],
                "total": len(names),
                "spec_url": result.spec_url,
                "endpoints": kept,
            }
            if resources_dropped:
                ops_summary["resources_dropped"] = resources_dropped
            contract.set_fact(Fact(
                dimension=Dimension.OPERATIONS,
                value=ops_summary["names"],
                confidence=0.95,
                source=FactSource.OPENAPI_SPEC,
                evidence=f"{len(names)} endpoints parsed from OpenAPI spec",
            ))
            contract.metadata["operations_summary"] = ops_summary

        # Per-type index of ALL parsed security schemes (not just the primary
        # one). The architect reconciles supported_auth_methods against this so a
        # secondary apiKey scheme keeps its exact header / query param even when
        # the primary scheme is OAuth2 (e.g. Pipedrive: oauth2 primary, but the
        # api_key scheme carries the credential in the `x-api-token` header).
        # OData v4 (Dataverse / Dynamics 365, SAP OData): lower the discovery
        # signal so the architect emits OData request headers and prefers the
        # client_credentials grant. Fix #3.
        contract.metadata["is_odata"] = bool(getattr(result, "is_odata", False))

        # The spec's documented GET response examples, for the save-time replay
        # (agents/example_replay.py). Row-shaped data: never put in an LLM prompt.
        response_examples = getattr(result, "response_examples", None)
        if response_examples:
            contract.metadata["openapi_response_examples"] = response_examples

        # Whether every call needs a credential: the architect makes the
        # credential field required only then, else declares it optional.
        contract.metadata["openapi_auth_required"] = every_operation_requires_auth(
            result.endpoints or []
        )

        if result.security_schemes:
            try:
                contract.metadata["openapi_auth_schemes"] = auth_schemes_by_type(
                    result.security_schemes
                )
            except Exception:  # never let an auth-index hiccup abort discovery
                pass

            # Capture the primary OAuth2 flow (grant type + authorize/token/
            # refresh URLs) so the architect can populate AuthConfig instead of
            # leaving it blank. auth_schemes_by_type above keeps only the
            # header/query wire details and drops the flow entirely. For OData,
            # prefer client_credentials when the scheme also declares authcode.
            try:
                _oauth_flow = oauth_flow_from_schemes(
                    result.security_schemes,
                    prefer_client_credentials=bool(getattr(result, "is_odata", False)),
                )
                if _oauth_flow is not None:
                    contract.metadata["oauth_flow"] = _oauth_flow
            except Exception:
                pass

            # d04 — composite (AND-required) multi-header auth: detect apiKey
            # HEADER schemes the spec requires TOGETHER on one call (e.g. Datadog's
            # DD-API-KEY + DD-APPLICATION-KEY) so the architect stamps ALL of them
            # rather than just the primary. The AND/OR grouping lives in the
            # per-operation security requirement blocks, so union them across the
            # spec's endpoints and let co_required_credential_headers separate a
            # true AND group from mere OR alternatives.
            try:
                _req_blocks = []
                for _ep in (result.endpoints or []):
                    for _blk in (_ep.security or []):
                        if isinstance(_blk, dict):
                            _req_blocks.append(_blk)
                _co_req = co_required_credential_headers(
                    result.security_schemes, _req_blocks
                )
                if _co_req:
                    contract.metadata["extra_required_credential_headers"] = _co_req
            except Exception:  # detection is best-effort; never abort discovery
                pass

        # Multi-scheme APIs (e.g. Pipedrive: oauth2 + apiKey + basic): expose
        # EVERY scheme as a selectable auth method so a user holding any one
        # credential (often just a personal API token) can connect — not only
        # the single capability-ranked "primary" scheme. The token-friendly
        # method leads and becomes the connector default (overriding the
        # OAuth2-first primary, which needs provider setup a token user skips).
        if result.security_schemes and len(result.security_schemes) >= 2:
            try:
                methods = build_supported_auth_methods(result.security_schemes)
            except Exception:
                methods = []
            if methods and not contract.metadata.get("supported_auth_methods"):
                contract.metadata["supported_auth_methods"] = methods
                existing_auth = contract.get(Dimension.AUTH_TYPE)
                if existing_auth is None or not existing_auth.is_present:
                    contract.set_fact(Fact(
                        dimension=Dimension.AUTH_TYPE,
                        value=methods[0]["method"],
                        confidence=0.95,
                        source=FactSource.OPENAPI_SPEC,
                        evidence=f"multi-scheme OpenAPI spec — default auth '{methods[0]['method']}'",
                    ))

        # F7 — spec declared NO securityScheme: recover a credential-header
        # signal from the operations themselves (an `in: header` Authorization /
        # X-API-Key param, or a header token named verbatim in the description)
        # BEFORE the spec-silence path defaults AUTH_TYPE to `none`. Positive
        # evidence only — a spec with no signal returns None and stays none, so a
        # genuinely public API is never made to demand a credential. Catches the
        # hand-written / Malli-generated (Metabase-class) specs that omit the
        # scheme block yet still read an auth header.
        auth_fact = contract.get(Dimension.AUTH_TYPE)
        if (auth_fact is None or not auth_fact.is_present) and not result.security_schemes:
            try:
                recovered = infer_auth_header_from_endpoints(result.endpoints, result.info)
            except Exception:  # never let auth recovery abort discovery
                recovered = None
            if recovered:
                _rec_type, _rec_header = recovered
                # Thread the recovered header through the SAME reconciliation the
                # architect runs for a real parsed scheme, so AuthConfig.header_name
                # is the discovered header (not the "Authorization" default) — e.g.
                # a recovered X-API-Key is sent as `X-API-Key: <token>`, not
                # `Authorization: <token>`.
                contract.metadata.setdefault("openapi_auth_schemes", {})[_rec_type] = {
                    "header_name": _rec_header,
                    "header_prefix": "",
                    "query_param": None,
                }
                contract.set_fact(Fact(
                    dimension=Dimension.AUTH_TYPE,
                    value=_rec_type,
                    confidence=0.7,
                    source=FactSource.OPENAPI_SPEC,
                    evidence=f"spec declared no securityScheme, but requires the '{_rec_header}' credential header",
                ))
                auth_fact = contract.get(Dimension.AUTH_TYPE)

        # AUTH_TYPE — pick primary scheme, map to canonical name.
        auth_fact = contract.get(Dimension.AUTH_TYPE)
        if (auth_fact is None or not auth_fact.is_present) and result.security_schemes:
            primary = _pick_primary_scheme(result.security_schemes)
            auth_value = _scheme_to_auth_type(primary) if primary else None
            if auth_value:
                ev = f"OpenAPI securityScheme '{primary.name}' ({primary.scheme_type.value})"
                if primary.api_key_in and primary.api_key_name:
                    ev += f" — in {primary.api_key_in} as {primary.api_key_name}"
                contract.set_fact(Fact(
                    dimension=Dimension.AUTH_TYPE,
                    value=auth_value,
                    confidence=0.95,
                    source=FactSource.OPENAPI_SPEC,
                    evidence=ev,
                ))

                # AUTH_HEADER — only meaningful when the API uses an HTTP
                # header to carry the token. For OAuth2/Bearer the architect
                # defaults to "Authorization"; for apiKey-in-header the spec
                # tells us the exact header name (e.g. Petstore's "api_key",
                # Shopify's "X-Shopify-Access-Token"). Surface what the spec
                # said so the UI can show "Auth header: X-API-Key" instead
                # of leaving the user to guess.
                header_name: Optional[str] = None
                if primary.scheme_type == AuthSchemeType.API_KEY and primary.api_key_in == "header":
                    header_name = primary.api_key_name
                elif primary.scheme_type in (
                    AuthSchemeType.HTTP_BEARER,
                    AuthSchemeType.HTTP_BASIC,
                    AuthSchemeType.OAUTH2,
                    AuthSchemeType.OPENID_CONNECT,
                ):
                    # All three carry the credential in `Authorization` by
                    # convention; OAuth2/OIDC use Bearer prefix; basic uses
                    # base64-encoded credentials. The architect already
                    # encodes the prefix at runtime.
                    header_name = "Authorization"
                if header_name and not contract.get(Dimension.AUTH_HEADER).is_present:
                    contract.set_fact(Fact(
                        dimension=Dimension.AUTH_HEADER,
                        value=header_name,
                        confidence=0.95,
                        source=FactSource.OPENAPI_SPEC,
                        evidence=f"OpenAPI securityScheme '{primary.name}' header name",
                    ))

    # Step 2: auth fallback when OpenAPI didn't fill AUTH_TYPE. Runs even when
    # there is no docs HTML — the spec-first path (build_contract_from_spec)
    # calls _rest_probe with html=None, and a spec that declares no
    # securityScheme (e.g. GitHub's apis.guru spec) would otherwise skip this
    # name-based inference entirely and drop to the weak api-key default, so
    # the architect never sends real auth (the D5 401 bug).
    auth_fact = contract.get(Dimension.AUTH_TYPE)
    if auth_fact is None or not auth_fact.is_present:
        # Match auth_rules connector_overrides on the BARE vendor name.
        # contract.api_name is frequently protocol-suffixed ("github-rest",
        # "linear-graphql", "stripe-api"), which misses the "github"/"stripe"
        # overrides and falls to the generic api_saas default. Strip the
        # protocol/version suffix(es) before lookup.
        base_name = re.sub(
            r'([-_](rest|graphql|api|v\d+))+$', '',
            (contract.api_name or '').strip().lower(),
        ) or (contract.api_name or '')
        try:
            inferred = infer_auth_type(
                connector_name=base_name,
                category="api_saas",  # safe default for the discovery phase
                documentation=html,
                doc_source="doc_parse",
            )
        except Exception as e:  # noqa: BLE001
            logger.debug("auth_inferrer failed: %s", e)
            inferred = None

        _commit_inferred_auth(contract, inferred, "")

        # The name missed (e.g. "t-github" built from GitHub's spec): the spec's
        # server host still names a curated vendor, whose override applies.
        auth_fact = contract.get(Dimension.AUTH_TYPE)
        base_fact = contract.get(Dimension.BASE_URL)
        if (auth_fact is None or not auth_fact.is_present) and base_fact and base_fact.is_present:
            host = urlparse(str(base_fact.value or "")).hostname or ""
            vendor = find_vendor_by_host(host)
            if vendor is not None and vendor.id != base_name:
                try:
                    inferred = infer_auth_type(
                        connector_name=vendor.id,
                        category="api_saas",
                        documentation=html,
                        doc_source="doc_parse",
                    )
                except Exception as e:  # noqa: BLE001
                    logger.debug("auth_inferrer (by host) failed: %s", e)
                    inferred = None
                _commit_inferred_auth(contract, inferred, f"server host {host} is vendor '{vendor.id}'; ")


def _commit_inferred_auth(contract: GenerationContract, inferred, why: str) -> None:
    """Commit an auth_inferrer result when it is a real scheme with a strong signal.
    Anything weaker leaves the dimension open so architect can re-decide."""
    if inferred and inferred.auth_type and inferred.auth_type != "none":
        if (inferred.confidence or 0) >= 0.6:
            ev = "; ".join(inferred.evidence)[:300] if inferred.evidence else "keyword classifier"
            contract.set_fact(Fact(
                dimension=Dimension.AUTH_TYPE,
                value=inferred.auth_type,
                confidence=min(0.9, float(inferred.confidence)),
                source=FactSource.DOC_PARSE,
                evidence=f"auth_inferrer: {why}{ev}",
            ))


def _operations_summary(result: IntrospectionResult) -> dict:
    """Compact summary used in contract.metadata + as the OPERATIONS value."""
    queries = [f.name for f in result.queries]
    mutations = [f.name for f in result.mutations]
    subscriptions = [f.name for f in result.subscriptions]
    return {
        "names": queries + mutations + subscriptions,
        "queries": queries,
        "mutations": mutations,
        "subscriptions": subscriptions,
        "total": len(queries) + len(mutations) + len(subscriptions),
        "custom_scalars": result.custom_scalars,
        "enums": list(result.enums.keys()),
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_URL_RE = re.compile(r"^https?://[^\s{}]+", re.IGNORECASE)


def _looks_like_valid_url(s: str) -> bool:
    if not isinstance(s, str):
        return False
    s = s.strip()
    if not _URL_RE.match(s):
        return False
    try:
        p = urlparse(s)
        return bool(p.scheme in ("http", "https") and p.netloc)
    except Exception:
        return False
