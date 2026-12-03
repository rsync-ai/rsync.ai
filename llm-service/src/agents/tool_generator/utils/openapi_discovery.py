"""
OpenAPI Multi-Stage Discovery

Provides multi-stage OpenAPI/Swagger spec discovery with:
- Stage A: Explicit metadata URLs
- Stage B: Well-known paths probing
- Stage C: Link mining from HTML docs
- Stage D: Sitemap/robots.txt scanning
- Security scheme extraction for auth inference

VERSION: 1.0.0
"""

import os
import re
import json
import copy
import logging
import asyncio
from typing import Dict, Any, Optional, List, Tuple
from dataclasses import dataclass, field
from urllib.parse import urlparse, urljoin
from enum import Enum

import yaml
import httpx

from .url_validator import validate_url, AllowlistTier, resolve_hostname_safe, is_private_ip
from .csdl_converter import looks_like_csdl, csdl_to_openapi
from .pinned_dns import pinned_async_client
from src.utils.spec_limits import (
    SpecRefusedError,
    check_spec_size,
    parse_spec,
    read_capped,
    refuse_yaml_fallback,
)

logger = logging.getLogger(__name__)


class DiscoveryStage(Enum):
    """Stages of OpenAPI discovery"""
    METADATA = "metadata"  # From connector metadata
    WELL_KNOWN = "well_known"  # Common paths like /openapi.json
    LINK_MINING = "link_mining"  # Extracted from HTML docs
    SITEMAP = "sitemap"  # From sitemap.xml
    NONE = "none"  # Not discovered


class AuthSchemeType(Enum):
    """OpenAPI security scheme types"""
    API_KEY = "apiKey"
    HTTP_BASIC = "http_basic"
    HTTP_BEARER = "http_bearer"
    OAUTH2 = "oauth2"
    OPENID_CONNECT = "openIdConnect"
    UNKNOWN = "unknown"


@dataclass
class SecurityScheme:
    """Parsed security scheme from OpenAPI spec"""
    name: str
    scheme_type: AuthSchemeType
    # For apiKey
    api_key_in: Optional[str] = None  # "header", "query", "cookie"
    api_key_name: Optional[str] = None  # Header/query param name
    # For HTTP
    http_scheme: Optional[str] = None  # "basic", "bearer", etc.
    bearer_format: Optional[str] = None
    # For OAuth2
    oauth2_flows: Dict[str, Any] = field(default_factory=dict)
    # For OpenID Connect
    openid_connect_url: Optional[str] = None
    # Verbatim `description` from the spec. Carries deprecation notices (a scheme
    # a vendor is phasing out often documents it in prose — "deprecated for
    # removal in …" — with no machine-readable flag), which de-prioritize the
    # scheme so it never becomes the connector default. See _scheme_is_deprecated.
    description: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "type": self.scheme_type.value,
            "api_key_in": self.api_key_in,
            "api_key_name": self.api_key_name,
            "http_scheme": self.http_scheme,
            "bearer_format": self.bearer_format,
            "oauth2_flows": self.oauth2_flows,
            "openid_connect_url": self.openid_connect_url,
            "description": self.description,
        }


@dataclass
class OpenAPIEndpoint:
    """Parsed endpoint from OpenAPI spec"""
    path: str
    method: str
    operation_id: Optional[str] = None
    summary: Optional[str] = None
    description: Optional[str] = None
    parameters: List[Dict[str, Any]] = field(default_factory=list)
    request_body: Optional[Dict[str, Any]] = None
    responses: Dict[str, Any] = field(default_factory=dict)
    security: List[Dict[str, List[str]]] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)
    # Compact, deterministic hints distilled from this operation's query
    # parameters + 2xx response schema (GET/list endpoints only). Carried
    # downstream so the architect can set real pagination_type / cursor_path /
    # response_data_key / id_field instead of hardcoding "none"/"id".
    # Shape: pagination_hint = {pagination_type, pagination_param, limit_param,
    #                           page_start, incremental_param};
    #        record_hint = {response_data_key, cursor_path, cursor_mode, id_field,
    #                       updated_field, record_is_object}.
    pagination_hint: Dict[str, Any] = field(default_factory=dict)
    record_hint: Dict[str, Any] = field(default_factory=dict)
    # Constant {header_name: value} for required `in: header` params with a fixed
    # value (e.g. {"Notion-Version": "2022-06-28"}). Auth headers excluded.
    header_hint: Dict[str, Any] = field(default_factory=dict)
    # Request-body wire encoding this write operation declares: "form" when the
    # requestBody's ONLY media type is application/x-www-form-urlencoded (Twilio
    # classic, Stripe — they IGNORE a JSON body → 400), "json" when it declares
    # a JSON body, "none" when it has no requestBody. Aggregated connector-wide by
    # the architect so the runtime form-encodes writes for form-only APIs.
    write_content_type: str = "none"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path,
            "method": self.method,
            "operation_id": self.operation_id,
            "summary": self.summary,
            "description": self.description,
            "parameters": self.parameters,
            "request_body": self.request_body,
            "responses": self.responses,
            "security": self.security,
            "tags": self.tags,
            "pagination_hint": self.pagination_hint,
            "record_hint": self.record_hint,
            "header_hint": self.header_hint,
            "write_content_type": self.write_content_type,
        }


def _endpoint_write_content_type(request_body: Any) -> str:
    """Classify a write operation's requestBody wire encoding: form|json|none.

    "form" ONLY when the requestBody declares application/x-www-form-urlencoded and
    NOT application/json — i.e. the API requires form encoding and ignores JSON
    (Twilio classic, Stripe). Any JSON (or JSON-family) media type → "json" (the
    safe default). No requestBody → "none".
    """
    if not isinstance(request_body, dict):
        return "none"
    content = request_body.get("content")
    if not isinstance(content, dict) or not content:
        return "none"
    keys = [str(k).lower() for k in content.keys()]
    has_form = any("x-www-form-urlencoded" in k for k in keys)
    has_json = any(k == "application/json" or k.endswith("+json") for k in keys)
    if has_form and not has_json:
        return "form"
    return "json"


@dataclass
class OpenAPIDiscoveryResult:
    """Result from OpenAPI discovery"""
    success: bool
    spec_url: Optional[str] = None
    spec_version: Optional[str] = None  # "openapi3", "swagger2"
    discovery_stage: DiscoveryStage = DiscoveryStage.NONE
    security_schemes: List[SecurityScheme] = field(default_factory=list)
    endpoints: List[OpenAPIEndpoint] = field(default_factory=list)
    base_url: Optional[str] = None
    # servers[0].url when it is relative ('/api/v3'): base_url stays None (F9),
    # and a caller that knows where the document is served from resolves it
    # (discoverer._spec_server_url).
    relative_server_url: Optional[str] = None
    info: Dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.0
    error: Optional[str] = None
    # True when the parsed contract describes an OData v4 service (Dataverse /
    # Dynamics 365, SAP OData, or any @odata.*-enveloped API). Lowered into
    # contract.metadata['is_odata'] so the architect emits OData request headers
    # and prefers client_credentials. See is_odata().
    is_odata: bool = False
    # {"GET /pets": <documented 2xx example body>}, trimmed — the save-time replay
    # runs the connector's record extraction against them (extract_response_examples).
    response_examples: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "success": self.success,
            "spec_url": self.spec_url,
            "spec_version": self.spec_version,
            "discovery_stage": self.discovery_stage.value,
            "security_schemes": [s.to_dict() for s in self.security_schemes],
            "endpoints_count": len(self.endpoints),
            "base_url": self.base_url,
            "info": self.info,
            "confidence": self.confidence,
            "error": self.error,
            "is_odata": self.is_odata,
        }


# Default well-known paths for OpenAPI specs
DEFAULT_WELL_KNOWN_PATHS = [
    "/openapi.json",
    "/openapi.yaml",
    "/swagger.json",
    "/swagger.yaml",
    "/api-docs",
    "/api-docs.json",
    "/v1/openapi.json",
    "/v2/openapi.json",
    "/v3/openapi.json",
    "/.well-known/openapi",
    "/api/openapi.json",
    "/$metadata",  # OData CSDL/EDMX — converted to OpenAPI on ingest (fix #4)
    "/docs/openapi.json",
    "/api/v1/openapi.json",
    "/api/v2/openapi.json",
]

# Patterns for link mining
LINK_PATTERNS = [
    r'openapi\.json',
    r'openapi\.yaml',
    r'swagger\.json',
    r'swagger\.yaml',
    r'api-spec',
    r'api\.json',
    r'api\.yaml',
]


def _load_discovery_config() -> Dict[str, Any]:
    """Load OpenAPI discovery configuration"""
    config = {
        "enabled": True,
        "well_known_paths": DEFAULT_WELL_KNOWN_PATHS,
        "link_patterns": LINK_PATTERNS,
        "extract_security_schemes": True,
        "security_scheme_confidence": 0.95,
    }
    
    try:
        config_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "config",
            "docs_fetch_rules.yaml"
        )
        if os.path.exists(config_path):
            with open(config_path, 'r') as f:
                yaml_config = yaml.safe_load(f) or {}
            openapi_config = yaml_config.get("openapi_discovery", {})
            if openapi_config:
                config.update(openapi_config)
    except Exception as e:
        logger.debug(f"Using default OpenAPI discovery config: {e}")
    
    return config


def _parse_spec_content(content: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """
    Parse OpenAPI/Swagger spec content (JSON or YAML).
    
    Returns:
        Tuple of (parsed_spec, format) where format is "json" or "yaml"
    """
    # Try JSON first
    try:
        return json.loads(content), "json"
    except json.JSONDecodeError as e:
        # A large spec is read as JSON or not at all: YAML of that size would
        # not fit in memory (spec_limits).
        refuse_yaml_fallback(content, e)
    
    # Try YAML
    try:
        return yaml.safe_load(content), "yaml"
    except yaml.YAMLError:
        pass
    
    return None, ""


def _detect_spec_version(spec: Dict[str, Any]) -> str:
    """Detect OpenAPI version from spec"""
    if "openapi" in spec:
        version = str(spec["openapi"])
        if version.startswith("3"):
            return "openapi3"
    if "swagger" in spec:
        version = str(spec["swagger"])
        if version.startswith("2"):
            return "swagger2"
    return "unknown"


def is_odata(spec: Dict[str, Any]) -> bool:
    """True when *spec* describes an OData v4 service (Microsoft Dataverse /
    Dynamics 365, SAP OData, or any @odata.*-enveloped API).

    Any one signal suffices:
      1. an explicit marker — ``x-odata`` / ``info.x-odata-version`` (stamped by
         the CSDL converter, so a converted $metadata spec self-identifies);
      2. a server / base URL whose path is an OData service root — ``/api/data/``
         (Dataverse) or an ``/odata`` segment;
      3. an ``@odata.``-namespaced control annotation declared as a property in a
         component/definition schema (the ``{value, @odata.nextLink, …}``
         envelope of a hand-authored OData spec).

    Scoped to the ``@odata.`` namespace ONLY — a JSON-LD payload whose
    ``@graph``/``@context`` keys are DATA (not OData metadata) is NOT OData,
    mirroring the record-shape discount in ``_infer_record_shape``.
    """
    if not isinstance(spec, dict):
        return False

    # 1. explicit marker
    if spec.get("x-odata"):
        return True
    info = spec.get("info")
    if isinstance(info, dict) and info.get("x-odata-version"):
        return True

    # 2. OData service-root URL (openapi3 servers[] or swagger2 basePath)
    urls: List[str] = []
    for s in spec.get("servers") or []:
        if isinstance(s, dict) and s.get("url"):
            urls.append(str(s["url"]))
    if spec.get("basePath"):
        urls.append(str(spec["basePath"]))
    for u in urls:
        low = u.lower()
        # Versioned Dataverse Web API root (/api/data/v9.2) or an /odata path
        # segment. Anchored deliberately: a bare "/api/data/" substring would
        # misclassify a non-OData REST API mounted under that path, flipping its
        # OAuth grant to client_credentials and injecting OData headers.
        if re.search(r"/api/data/v\d", low) or re.search(r"/odata(/|$)", low):
            return True

    # 3. an @odata.* control annotation declared in a schema
    schemas: Dict[str, Any] = {}
    comps = spec.get("components")
    if isinstance(comps, dict) and isinstance(comps.get("schemas"), dict):
        schemas = comps["schemas"]
    elif isinstance(spec.get("definitions"), dict):  # swagger2
        schemas = spec["definitions"]
    for sch in schemas.values():
        if isinstance(sch, dict) and isinstance(sch.get("properties"), dict):
            for k in sch["properties"]:
                if str(k).lower().startswith("@odata."):
                    return True
    return False


def _parse_security_scheme_v3(name: str, scheme: Dict[str, Any]) -> SecurityScheme:
    """Parse OpenAPI 3.x security scheme"""
    scheme_type = scheme.get("type", "").lower()
    
    if scheme_type == "apikey":
        return SecurityScheme(
            name=name,
            scheme_type=AuthSchemeType.API_KEY,
            api_key_in=scheme.get("in"),
            api_key_name=scheme.get("name"),
        )
    elif scheme_type == "http":
        http_scheme = scheme.get("scheme", "").lower()
        if http_scheme == "basic":
            return SecurityScheme(
                name=name,
                scheme_type=AuthSchemeType.HTTP_BASIC,
                http_scheme="basic",
            )
        elif http_scheme == "bearer":
            return SecurityScheme(
                name=name,
                scheme_type=AuthSchemeType.HTTP_BEARER,
                http_scheme="bearer",
                bearer_format=scheme.get("bearerFormat"),
            )
        else:
            return SecurityScheme(
                name=name,
                scheme_type=AuthSchemeType.UNKNOWN,
                http_scheme=http_scheme,
            )
    elif scheme_type == "oauth2":
        return SecurityScheme(
            name=name,
            scheme_type=AuthSchemeType.OAUTH2,
            oauth2_flows=scheme.get("flows", {}),
        )
    elif scheme_type == "openidconnect":
        return SecurityScheme(
            name=name,
            scheme_type=AuthSchemeType.OPENID_CONNECT,
            openid_connect_url=scheme.get("openIdConnectUrl"),
        )
    
    return SecurityScheme(name=name, scheme_type=AuthSchemeType.UNKNOWN)


def _parse_security_scheme_v2(name: str, scheme: Dict[str, Any]) -> SecurityScheme:
    """Parse Swagger 2.0 securityDefinitions"""
    scheme_type = scheme.get("type", "").lower()
    
    if scheme_type == "apikey":
        return SecurityScheme(
            name=name,
            scheme_type=AuthSchemeType.API_KEY,
            api_key_in=scheme.get("in"),
            api_key_name=scheme.get("name"),
        )
    elif scheme_type == "basic":
        return SecurityScheme(
            name=name,
            scheme_type=AuthSchemeType.HTTP_BASIC,
            http_scheme="basic",
        )
    elif scheme_type == "oauth2":
        # Swagger 2.0 has different flow structure
        flow = scheme.get("flow", "")
        flows = {}
        if flow == "implicit":
            flows["implicit"] = {
                "authorizationUrl": scheme.get("authorizationUrl"),
                "scopes": scheme.get("scopes", {}),
            }
        elif flow == "password":
            flows["password"] = {
                "tokenUrl": scheme.get("tokenUrl"),
                "scopes": scheme.get("scopes", {}),
            }
        elif flow == "application":
            flows["clientCredentials"] = {
                "tokenUrl": scheme.get("tokenUrl"),
                "scopes": scheme.get("scopes", {}),
            }
        elif flow == "accessCode":
            flows["authorizationCode"] = {
                "authorizationUrl": scheme.get("authorizationUrl"),
                "tokenUrl": scheme.get("tokenUrl"),
                "scopes": scheme.get("scopes", {}),
            }
        
        return SecurityScheme(
            name=name,
            scheme_type=AuthSchemeType.OAUTH2,
            oauth2_flows=flows,
        )
    
    return SecurityScheme(name=name, scheme_type=AuthSchemeType.UNKNOWN)


def parse_security_schemes(spec: Dict[str, Any], version: str) -> List[SecurityScheme]:
    """
    Extract security schemes from OpenAPI/Swagger spec.
    
    Args:
        spec: Parsed OpenAPI/Swagger spec
        version: "openapi3" or "swagger2"
        
    Returns:
        List of SecurityScheme objects
    """
    schemes = []
    
    if version == "openapi3":
        # OpenAPI 3.x: components.securitySchemes
        security_schemes = spec.get("components", {}).get("securitySchemes", {})
        for name, scheme in security_schemes.items():
            parsed = _parse_security_scheme_v3(name, scheme)
            # Attach the spec's prose description once here (rather than in every
            # branch of the per-version parsers) so deprecation notices survive
            # into scheme prioritization.
            if isinstance(scheme, dict) and scheme.get("description"):
                parsed.description = str(scheme["description"])
            schemes.append(parsed)
    elif version == "swagger2":
        # Swagger 2.0: securityDefinitions
        security_defs = spec.get("securityDefinitions", {})
        for name, scheme in security_defs.items():
            parsed = _parse_security_scheme_v2(name, scheme)
            if isinstance(scheme, dict) and scheme.get("description"):
                parsed.description = str(scheme["description"])
            schemes.append(parsed)

    return schemes


# ---------------------------------------------------------------------------
# F7 — positive auth-signal recovery for specs that declare NO securityScheme
#
# The generator treats a parsed spec with zero securitySchemes as a POSITIVE
# no-auth signal (auth_type=none) — correct for genuinely public APIs, but wrong
# for the large class of specs that require a credential yet express it OUTSIDE
# `components.securitySchemes`: hand-written specs, and framework-generated ones
# (Malli/reitit — Metabase's generator; some Django/DRF setups) that omit the
# scheme block but still document the header. Recovering that signal — ONLY when
# present — lets those connectors authenticate without ever demanding a credential
# from a truly public API (no signal → return None → caller keeps auth_type=none).
# ---------------------------------------------------------------------------

# Ordered (match-substring, auth_type, canonical-header) triples. A specific
# api_key header beats the generic Authorization header (bearer is already the
# safe default, so an explicit X-API-Key is the more informative signal). Only
# these credential-ish names match — content-type/accept/version-pin headers are
# absent from the allowlist and so never mis-fire as auth.
_RECOVERABLE_AUTH_HEADERS: Tuple[Tuple[str, str, str], ...] = (
    ("x-api-key", "api_key", "X-API-Key"),
    ("x-apikey", "api_key", "X-API-Key"),
    ("apikey", "api_key", "X-API-Key"),
    ("api-key", "api_key", "X-API-Key"),
    ("x-api-token", "api_key", "X-API-Token"),
    ("x-auth-token", "api_key", "X-Auth-Token"),
    ("x-access-token", "api_key", "X-Access-Token"),
    ("x-session-token", "api_key", "X-Session-Token"),
    ("private-token", "api_key", "Private-Token"),
    ("x-token", "api_key", "X-Token"),
    ("authorization", "bearer", "Authorization"),
)


def infer_auth_header_from_endpoints(
    endpoints: List[OpenAPIEndpoint],
    info: Optional[Dict[str, Any]] = None,
) -> Optional[Tuple[str, str]]:
    """Recover an auth (auth_type, header_name) from a spec that declared no
    securityScheme, using only POSITIVE evidence in the spec itself.

    Two signal sources, header-parameter first (strongest), prose second:

      1. An ``in: header`` parameter on any operation whose name matches a known
         credential-header (``X-API-Key``, ``Authorization``, ``Private-Token``,
         …). The spec literally declares the header the API reads.
      2. A known credential-header token appearing verbatim in ``info.description``
         or an operation description/summary (e.g. "authenticate with the
         ``X-API-Key`` header"). Requiring the exact header name keeps this from
         firing on incidental auth prose.

    Returns ``(auth_type, header_name)`` on a confident hit, else ``None`` — the
    caller then leaves ``auth_type=none`` so a genuinely public API is never made
    to demand a credential. Never raises.
    """
    try:
        # 1. Declared header parameters — iterate the vocabulary in priority
        #    order so a specific api_key header outranks a generic Authorization.
        param_names: set = set()
        for ep in endpoints or []:
            for p in getattr(ep, "parameters", None) or []:
                if isinstance(p, dict) and str(p.get("in", "")).lower() == "header":
                    nm = str(p.get("name", "")).strip().lower()
                    if nm:
                        param_names.add(nm)
        for token, auth_type, header in _RECOVERABLE_AUTH_HEADERS:
            if token in param_names:
                return auth_type, header

        # 2. Prose — require the EXACT header token to appear in the API/op text.
        blobs: List[str] = []
        if isinstance(info, dict) and info.get("description"):
            blobs.append(str(info["description"]))
        for ep in endpoints or []:
            for attr in ("description", "summary"):
                v = getattr(ep, attr, None)
                if v:
                    blobs.append(str(v))
        text = " ".join(blobs).lower()
        if text:
            for token, auth_type, header in _RECOVERABLE_AUTH_HEADERS:
                # Skip the bare "authorization" prose match — the word appears in
                # unrelated text far too often to be a reliable header signal;
                # a declared Authorization *parameter* (branch 1) still counts.
                if token == "authorization":
                    continue
                if token in text:
                    return auth_type, header
    except Exception:  # inference is best-effort; never abort discovery
        return None
    return None


# ---------------------------------------------------------------------------
# Deterministic pagination / record-shape inference (Track 2, gold quality)
#
# These helpers read the spec's query parameters + 2xx response schema to
# distill *compact* hints (a few strings each) so the architect can set real
# pagination + cursor + data-key + id_field instead of hardcoding "none"/"id".
# Everything is conservative: unknown → empty, never a wrong guess that breaks
# a working connector.
# ---------------------------------------------------------------------------

# Query param-name vocabularies (lowercased), priority cursor > page > offset.
_CURSOR_PARAMS = (
    "cursor", "after", "starting_after", "page_token", "pagetoken",
    "next_cursor", "nextcursor", "page_cursor", "continuation_token",
    "start_cursor", "marker", "page_marker", "stream_position",
)
_PAGE_PARAMS = ("page", "page_number", "pagenumber", "pagenum")
_OFFSET_PARAMS = ("offset", "skip", "start", "start_index", "startindex", "startat", "start_at")
_LIMIT_PARAMS = (
    "limit", "per_page", "perpage", "page_size", "pagesize",
    "count", "max_results", "maxresults", "top", "size", "page_limit",
)
# A query filter on modification time, the half of incremental sync the request
# needs. Only update-time names: a `created_since` filter never returns an edit.
_INCREMENTAL_PARAMS = (
    "updated_since", "updated_after", "modified_since", "modified_after",
    "updated_at_min", "last_modified_since", "since",
)
# The same filter named any other way: an update-time stem, then a lower-bound
# operator last — ClickUp `date_updated_gt`, `updatedAfter`, `updated_at[gte]`,
# `filter[modified][from]`. Matched on the name lowercased with separators and
# brackets dropped. Never `_lt`/`_before` (an upper bound), never a created /
# due / done time (no update stem).
_INCREMENTAL_PARAM_RE = re.compile(
    r"[a-z]*(?:updated|modified|changed)(?:at|on|date|time)?(?:gte|gt|after|since|from|min)"
)
# The record's modification time, the half the watermark needs.
_UPDATED_FIELDS = (
    "updated_at", "updatedat", "modified_at", "modifiedat", "last_modified",
    "lastmodified", "last_modified_at", "lastmodifiedat", "date_updated",
    "date_modified", "updated", "modified",
)

# Response wrapper keys whose array value holds the records.
_DATA_KEYS = (
    "data", "results", "items", "records", "values", "rows",
    "objects", "list", "entries", "elements", "content",
)

# Response-object keys that mark a real *collection page* (pagination metadata).
# Their presence is what distinguishes a paginated list wrapper (Jira /search:
# {issues:[...], startAt, maxResults, total}) from a single ENTITY that merely
# contains an array field (Jira /myself: a user object with a nested
# applicationRoles.items; /serverInfo: an object with a sibling healthChecks
# array). Without a known data-key AND without any of these signals, the object
# IS the record — see `_infer_record_shape`.
_PAGING_META_FIELDS = frozenset({
    "startat", "start_at", "offset", "page", "page_number", "pagenumber",
    "cursor", "next_cursor", "nextcursor", "nextpagetoken", "next_page",
    "has_more", "hasmore", "total", "total_count", "totalcount",
    "islast", "is_last", "maxresults", "max_results",
    "per_page", "perpage", "pagesize", "page_size",
})

# A single-key (or near-single-key) object dominated by its array is a genuine
# collection *wrapper* (Spotify /me/following: {"artists": {"items": [...]}});
# a many-field object without paging metadata is an entity.
_THIN_WRAPPER_MAX_PROPS = 3


def _has_paging_meta(props: Dict[str, Any]) -> bool:
    """True when a response object carries recognizable pagination metadata —
    the signal that a top-level or incidental array is a real collection page,
    not a field on a single entity."""
    try:
        return any((k or "").lower() in _PAGING_META_FIELDS for k in props)
    except Exception:  # noqa: BLE001 — defensive; malformed props never crash inference
        return False
# Next-cursor field names (top-level or inside a meta/paging container).
_CURSOR_FIELD_NAMES = (
    "next_cursor", "nextcursor", "next", "cursor", "next_page_token",
    "nextpagetoken", "after", "next_page", "continuation_token",
    "start_cursor", "next_marker", "end_cursor",
    # Full next-page URL fields (Twilio meta.next_page_uri, generic next_page_url).
    # The runtime cursor loop follows absolute-URL cursors via _override_url.
    "next_page_uri", "next_page_url",
)
# Inside a recognized paging container we accept a broader set of field names
# (e.g. Asana's next_page.offset, Box's marker) that would be too ambiguous to
# trust at the top level of a response object.
_CONTAINER_CURSOR_FIELDS = _CURSOR_FIELD_NAMES + (
    "offset", "marker", "token", "page_token", "cursor_mark",
)
_CURSOR_CONTAINER_KEYS = (
    "meta", "_metadata", "metadata", "pagination", "paging", "links",
    "page_info", "pageinfo", "response_metadata", "cursors", "_links",
    "next_page", "page",
)


def _resolve_ref(spec: Dict[str, Any], node: Any, _seen: Optional[set] = None) -> Dict[str, Any]:
    """Follow a local ``$ref`` (``#/components/schemas/X`` or swagger2
    ``#/definitions/X``) to its target dict. Cycle-guarded; returns {} when
    unresolvable. Non-dict / non-ref nodes pass through (dicts) or become {}."""
    if not isinstance(node, dict):
        return {}
    ref = node.get("$ref")
    if not ref or not isinstance(ref, str) or not ref.startswith("#/"):
        return node
    if _seen is None:
        _seen = set()
    if ref in _seen:
        return {}
    _seen.add(ref)
    target: Any = spec
    for part in ref[2:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(target, dict) and part in target:
            target = target[part]
        else:
            return {}
    if isinstance(target, dict) and "$ref" in target:
        return _resolve_ref(spec, target, _seen)
    return target if isinstance(target, dict) else {}


def _flatten_schema(spec: Dict[str, Any], node: Any, _seen: Optional[set] = None) -> Dict[str, Any]:
    """Resolve a ``$ref`` *and* merge ``allOf`` composition into one schema with
    the union of all sub-schema ``properties`` (and a concrete ``type``/``items``).

    Real-world specs (Asana, Box, Stripe, …) express records as
    ``allOf: [{$ref: Base}, {properties: {...}}]``; a plain ``$ref`` walk returns
    the ``allOf`` node with no top-level ``properties``, so the record's fields
    (and its primary key) are invisible. This flattens that one level deep,
    recursively, so id-field / data-key / cursor inference sees the real shape.
    Cycle-guarded via the shared ``_seen`` set; never raises."""
    if _seen is None:
        _seen = set()
    s = _resolve_ref(spec, node, _seen)
    if not isinstance(s, dict):
        return {}
    composed = s.get("allOf")
    if not isinstance(composed, list):
        return s
    merged: Dict[str, Any] = {"type": "object", "properties": {}}
    for sub in composed:
        fsub = _flatten_schema(spec, sub, _seen)
        if not isinstance(fsub, dict):
            continue
        props = fsub.get("properties")
        if isinstance(props, dict):
            merged["properties"].update(props)
        if "items" in fsub and "items" not in merged:
            merged["items"] = fsub["items"]
        if fsub.get("type") and fsub["type"] != "object":
            merged["type"] = fsub["type"]
    # Direct keys on the allOf node itself win over the composed members.
    if isinstance(s.get("properties"), dict):
        merged["properties"].update(s["properties"])
    if "items" in s:
        merged["items"] = s["items"]
    if s.get("type") and s["type"] != "object":
        merged["type"] = s["type"]
    return merged


# Auth headers — the auth dispatcher owns these; never re-emit as a constant.
_AUTH_HEADER_NAMES = {
    "authorization", "x-api-key", "api-key", "apikey", "x-auth-token",
    "x-access-token", "x-api-token",
}

# Standard transport/negotiation headers the connector already sets or that are
# per-call — never treat these as connector-level constants/config.
_STANDARD_HEADER_NAMES = {
    "accept", "content-type", "accept-encoding", "accept-language",
    "accept-charset", "user-agent", "if-none-match", "if-modified-since",
    "if-match", "if-unmodified-since", "if-range", "cache-control",
    "content-length", "host", "connection",
    # Conditional / idempotency / tracing headers — per-call, never a
    # connection-level constant or config field.
    "idempotency-key", "prefer", "range", "etag", "x-request-id",
    "x-correlation-id", "x-requestid", "x-amzn-trace-id", "traceparent",
}

# Substrings/patterns that mark a spec "value" as a PLACEHOLDER, not a real
# constant (e.g. Notion's example value "{{NOTION_VERSION}}", "<your-token>",
# "${API_KEY}", "YOUR_VERSION"). These must NOT be sent verbatim — the header
# is instead surfaced as a config field for the user to fill.
_PLACEHOLDER_CHARS = ("{", "}", "<", ">", "$")
_PLACEHOLDER_WORDS = ("your_", "your-", "yourvalue", "changeme", "placeholder",
                      "todo", "xxxx", "example_", "insert_", "replace")


def _is_placeholder_value(val: str) -> bool:
    """True if a spec-declared value is a template placeholder, not a usable
    constant (so we don't send a literal '{{NOTION_VERSION}}' as a header)."""
    s = (val or "").strip()
    if not s:
        return True
    if any(c in s for c in _PLACEHOLDER_CHARS):
        return True
    low = s.lower()
    return any(w in low for w in _PLACEHOLDER_WORDS)


def _infer_required_headers(spec: Dict[str, Any], parameters: Any) -> Dict[str, str]:
    """Map {header_name: value_or_empty} for non-auth, non-standard ``in: header``
    params of this operation.

    Captures headers an API demands on every call — e.g. Notion's
    ``Notion-Version`` — which the live API 400s without. The value is a
    determinable constant (schema const / default / single-enum) when the spec gives
    one (e.g. an API-version pin), else ``""`` (empty) to mark the header as
    NEEDED-but-valueless. The architect aggregates across operations: a header
    that is required OR appears on many endpoints is kept — as a constant
    ``default_header`` when valued, or surfaced as a CONFIG FIELD the user fills
    when valueless. Auth headers are skipped (the auth dispatcher emits those).
    """
    out: Dict[str, str] = {}
    if not isinstance(parameters, list):
        return out
    for p in parameters:
        p = _resolve_ref(spec, p)
        if not isinstance(p, dict):
            continue
        if (p.get("in") or "").lower() != "header":
            continue
        name = (p.get("name") or "").strip()
        low = name.lower()
        if not name or low in _AUTH_HEADER_NAMES or low in _STANDARD_HEADER_NAMES:
            continue
        sch = p.get("schema") if isinstance(p.get("schema"), dict) else {}
        enum = sch.get("enum") if isinstance(sch.get("enum"), list) else None
        p_enum = p.get("enum") if isinstance(p.get("enum"), list) else None
        # First determinable constant wins: schema const, schema default, or a
        # single-valued enum (the value is forced). NEVER an OpenAPI 'example' —
        # examples are illustrative, not normative, so a stale/bogus sample must
        # not be baked as a header sent on every request (d03_constant_headers).
        val = None
        for cand in (sch.get("const"), sch.get("default")):
            if cand is not None:
                val = cand
                break
        if val is None and enum and len(enum) == 1:
            val = enum[0]
        if val is None and p_enum and len(p_enum) == 1:
            val = p_enum[0]
        # Required headers with a multi-valued enum: pin the first as a sensible
        # default (better than 400'ing); still overridable via config.
        if val is None and p.get("required") and enum:
            val = enum[0]
        # Reject template placeholders (e.g. "{{NOTION_VERSION}}") — treat as
        # valueless so the header is surfaced as a config field, never sent raw.
        val_str = "" if val is None else str(val)
        if _is_placeholder_value(val_str):
            val_str = ""
        out[name] = val_str
    return out


# Prose that makes a page param zero-based ("Page to fetch (starts at 0).").
_ZERO_BASED_RE = re.compile(
    r"\b(?:start(?:s|ing)?|begin(?:s|ning)?)\s+(?:at|from|with)\s+(?:0|zero)\b"
    r"|\b(?:0|zero)[- ](?:based|indexed)\b",
    re.IGNORECASE,
)
# Prose / formats that make a `start`-like param a point in TIME (a keyset value
# such as ClickUp's comment `start`), not a row offset.
_TIME_VALUE_RE = re.compile(
    r"\b(?:unix|epoch|timestamp|milliseconds|datetime|date-time|iso[ -]?8601)\b",
    re.IGNORECASE,
)
_TIME_FORMATS = frozenset({"date", "date-time", "unix-time", "timestamp"})


def _int_or_none(v: Any) -> Optional[int]:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _page_start_of(param: Dict[str, Any], schema: Dict[str, Any]) -> int:
    """Number of the first page: the spec's ``default``, then its prose
    ("starts at 0", "zero-based"), then ``minimum``, then an example of 0.
    1 when the spec says nothing (the common convention)."""
    default = _int_or_none(schema.get("default", param.get("default")))
    if default in (0, 1):
        return default
    desc = " ".join(
        str(x) for x in (param.get("description"), schema.get("description")) if x
    )
    if _ZERO_BASED_RE.search(desc):
        return 0
    minimum = _int_or_none(schema.get("minimum", param.get("minimum")))
    if minimum in (0, 1):
        return minimum
    examples = list(schema.get("examples") or []) if isinstance(schema.get("examples"), list) else []
    for ex in (schema.get("example"), param.get("example"), *examples):
        if _int_or_none(ex) == 0:
            return 0  # nobody documents page 0 on a 1-based API
    return 1


def _is_time_value(param: Dict[str, Any], schema: Dict[str, Any]) -> bool:
    fmt = str(schema.get("format") or param.get("format") or "").lower()
    if fmt in _TIME_FORMATS:
        return True
    desc = " ".join(
        str(x) for x in (param.get("description"), schema.get("description")) if x
    )
    return bool(_TIME_VALUE_RE.search(desc))


# A record id named in a param's description ("A repository ID. Only return
# repositories with an ID greater than this ID.").
_ID_VALUE_RE = re.compile(r"\b(?:id|ids|identifier|identifiers)\b", re.IGNORECASE)


def _is_id_lower_bound(param: Dict[str, Any], schema: Dict[str, Any], ptype: str) -> bool:
    """A numeric lower bound that its spec describes as a record id: a keyset
    position (GitHub `/repositories?since=`), not a modification time, so an
    updated_at watermark sent there matches nothing. A plain number with no
    description stays a candidate (ClickUp documents its ms times; many don't)."""
    if ptype not in ("integer", "number") or _is_time_value(param, schema):
        return False
    desc = " ".join(
        str(x) for x in (param.get("description"), schema.get("description")) if x
    )
    return bool(_ID_VALUE_RE.search(desc))


def _infer_pagination(spec: Dict[str, Any], parameters: Any) -> Dict[str, Any]:
    """Distill {pagination_type, pagination_param, limit_param, page_start} from
    the operation's query parameters. Empty dict when nothing recognizable.
    ``limit_param`` is present only when the spec DECLARES a page-size param;
    ``page_start`` (0 or 1) only for page pagination."""
    if not isinstance(parameters, list):
        return {}
    low: Dict[str, str] = {}
    ptype_of: Dict[str, str] = {}
    param_of: Dict[str, Dict[str, Any]] = {}
    schema_of: Dict[str, Dict[str, Any]] = {}
    for p in parameters:
        p = _resolve_ref(spec, p)
        if (p.get("in") or "").lower() == "query":
            nm = (p.get("name") or "").strip()
            if nm:
                low[nm.lower()] = nm
                param_of[nm.lower()] = p
                sch = p.get("schema")
                if isinstance(sch, dict):
                    sch = _resolve_ref(spec, sch)
                    schema_of[nm.lower()] = sch
                    ptype_of[nm.lower()] = (sch.get("type") or "").lower()
                else:  # swagger2 inline type
                    schema_of[nm.lower()] = {}
                    ptype_of[nm.lower()] = (p.get("type") or "").lower()
    if not low:
        return {}
    out: Dict[str, Any] = {}
    for name in _CURSOR_PARAMS:
        if name in low:
            out["pagination_type"], out["pagination_param"] = "cursor", low[name]
            break
    if "pagination_type" not in out:
        for name in _PAGE_PARAMS:
            if name in low:
                out["pagination_type"], out["pagination_param"] = "page", low[name]
                out["page_start"] = _page_start_of(param_of[name], schema_of[name])
                break
    if "pagination_type" not in out:
        for name in _OFFSET_PARAMS:
            if name in low:
                # A `start` that is a point in TIME (ClickUp comments: Unix ms,
                # paired with start_id) is a keyset value — counting it up as a
                # row offset sends garbage timestamps. Not offset pagination.
                if _is_time_value(param_of[name], schema_of[name]):
                    continue
                # A string-typed offset/start is an opaque continuation token
                # (e.g. Asana's next_page.offset), not numeric arithmetic —
                # incrementing it as an integer is rejected by the API. Classify
                # it as a cursor so the response-cursor path drives paging.
                kind = "cursor" if ptype_of.get(name) == "string" else "offset"
                out["pagination_type"], out["pagination_param"] = kind, low[name]
                break
    for name in _LIMIT_PARAMS:
        if name in low:
            out["limit_param"] = low[name]
            break
    def _is_id(name: str) -> bool:
        return _is_id_lower_bound(param_of[name], schema_of[name], ptype_of.get(name, ""))

    for name in _INCREMENTAL_PARAMS:
        if name in low and not _is_id(name):
            out["incremental_param"] = low[name]
            break
    else:
        for name in low:
            if _INCREMENTAL_PARAM_RE.fullmatch(re.sub(r"[^a-z0-9]", "", name)) and not _is_id(name):
                out["incremental_param"] = low[name]
                break
    return out


def _infer_id_field(spec: Dict[str, Any], item_schema: Any) -> str:
    """Pick a primary-key field from a record schema: ``id`` > ``*_id`` >
    an ``x-primary-key`` property > "". Conservative — never invents."""
    item = _flatten_schema(spec, item_schema)
    props = item.get("properties") if isinstance(item, dict) else None
    if not isinstance(props, dict):
        return ""
    low = {k.lower(): k for k in props}
    if "id" in low:
        return low["id"]
    for k, v in props.items():
        if isinstance(v, dict) and v.get("x-primary-key"):
            return k
    for k in props:
        if k.lower().endswith("_id") or k.lower().endswith("id"):
            return k
    return ""


def _infer_updated_field(spec: Dict[str, Any], item_schema: Any) -> str:
    """The record field holding its last-modified time, or "" — never invents."""
    item = _flatten_schema(spec, item_schema)
    props = item.get("properties") if isinstance(item, dict) else None
    if not isinstance(props, dict):
        return ""
    low = {k.lower(): k for k in props}
    return next((low[n] for n in _UPDATED_FIELDS if n in low), "")


def _success_response(spec: Dict[str, Any], responses: Any) -> Dict[str, Any]:
    """The 2xx Response Object (``200``, ``201``, ``2XX``, ``default``, then any
    ``2…``), following $ref. {} when absent."""
    if not isinstance(responses, dict):
        return {}
    resp = None
    for key in ("200", "201", "2XX", "2xx", "default"):
        if key in responses:
            resp = responses[key]
            break
    if resp is None:
        for k, v in responses.items():
            if str(k).startswith("2"):
                resp = v
                break
    return _resolve_ref(spec, resp)


def _success_response_schema(spec: Dict[str, Any], responses: Any) -> Dict[str, Any]:
    """Resolve the 2xx response body schema (openapi3 content.<json>.schema or
    swagger2 schema), following $ref. {} when absent."""
    resp = _success_response(spec, responses)
    if not resp:
        return {}
    schema = None
    content = resp.get("content")
    if isinstance(content, dict):
        for mime, media in content.items():
            if "json" in mime.lower() and isinstance(media, dict) and media.get("schema"):
                schema = media["schema"]
                break
        if schema is None:
            for media in content.values():
                if isinstance(media, dict) and media.get("schema"):
                    schema = media["schema"]
                    break
    if schema is None:
        schema = resp.get("schema")  # swagger2
    if schema is None:
        return {}
    return _resolve_ref(spec, schema)


def _find_cursor_path(spec: Dict[str, Any], props: Dict[str, Any]) -> str:
    """Dot-path to a next-cursor field in the response object (top-level or
    one level inside a meta/paging/links container). "" when none."""
    # Top level: only the strict cursor-field names, and only when the value is
    # a scalar — a name like "next_page" that resolves to an object is really a
    # container (e.g. Asana's next_page.offset), handled in the next pass.
    for k in props:
        if k.lower() in _CURSOR_FIELD_NAMES:
            if not isinstance(_flatten_schema(spec, props[k]).get("properties"), dict):
                return k
    # One level inside a recognized paging container, accept the broader set
    # (offset/marker/token) — e.g. next_page.offset (Asana), cursors.after
    # (Spotify), _metadata.next (SendGrid).
    for k in props:
        if k.lower() in _CURSOR_CONTAINER_KEYS:
            sub = _flatten_schema(spec, props[k])
            subprops = sub.get("properties") if isinstance(sub, dict) else None
            if isinstance(subprops, dict):
                for sk in subprops:
                    if sk.lower() in _CONTAINER_CURSOR_FIELDS:
                        return f"{k}.{sk}"
    return ""


def _is_object_schema(spec: Dict[str, Any], schema: Any) -> bool:
    flat = _flatten_schema(spec, schema)
    return isinstance(flat, dict) and (
        flat.get("type") == "object" or isinstance(flat.get("properties"), dict)
    )


_SCALAR_TYPES = frozenset({"string", "integer", "number", "boolean", "null"})


def _is_scalar_schema(spec: Dict[str, Any], schema: Any) -> bool:
    """A string / number / boolean value: never a record, never a row."""
    flat = _flatten_schema(spec, schema)
    if not isinstance(flat, dict) or isinstance(flat.get("properties"), dict):
        return False
    t = flat.get("type")
    types = set(t) if isinstance(t, list) else {t}
    return bool(types) and types <= _SCALAR_TYPES


def _is_positional_row(spec: Dict[str, Any], schema: Any) -> bool:
    """A row sent as an array of values (``[ts, open, high, ...]``)."""
    flat = _flatten_schema(spec, schema)
    return (
        isinstance(flat, dict) and not isinstance(flat.get("properties"), dict)
        and (flat.get("type") == "array" or "prefixItems" in flat or "items" in flat)
    )


def _column_name(title: Any) -> str:
    """``Open Interest`` / ``openInterest`` → ``open_interest``; "" when blank."""
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", str(title or ""))
    return re.sub(r"[^0-9a-zA-Z]+", "_", s).strip("_").lower()


def _record_columns(spec: Dict[str, Any], row_schema: Any) -> Tuple[List[str], str]:
    """Column names for a positional row, and the first one holding a date.

    OpenAPI 3.1 names each position with a ``prefixItems`` title; a position
    without one, or a 3.0 row of fixed length (``minItems``/``maxItems``), is
    ``field_<n>``. ([], "") when the row's length is not stated."""
    flat = _flatten_schema(spec, row_schema)
    prefix = flat.get("prefixItems")
    cols: List[str] = []
    updated = ""
    if isinstance(prefix, list) and prefix:
        for i, item in enumerate(prefix, start=1):
            item = _flatten_schema(spec, item)
            name = _column_name(item.get("title")) or f"field_{i}"
            if name in cols:
                name = f"{name}_{i}"
            cols.append(name)
            if not updated and str(item.get("format") or "").lower() in ("date", "date-time"):
                updated = name
        return cols, updated
    n = _int_or_none(flat.get("maxItems")) or _int_or_none(flat.get("minItems"))
    if n and n <= 100:
        cols = [f"field_{i}" for i in range(1, n + 1)]
    return cols, updated


def _declared_primary_keys(spec: Dict[str, Any], item_schema: Any) -> List[str]:
    """A record schema's own composite key, ``x-primary-key: [a, b]``."""
    flat = _flatten_schema(spec, item_schema)
    pk = flat.get("x-primary-key") if isinstance(flat, dict) else None
    if isinstance(pk, list) and pk and all(isinstance(k, str) and k for k in pk):
        return list(pk)
    return []


def _record_fields(spec: Dict[str, Any], item_schema: Any, out: Dict[str, Any]) -> None:
    """id_field / updated_field of a record, plus the column names of a
    positional row and a declared composite key, into ``out``."""
    if _is_positional_row(spec, item_schema):
        cols, upd = _record_columns(spec, item_schema)
        if cols:
            out["record_columns"] = cols
            if upd:
                out["updated_field"] = upd
    else:
        idf = _infer_id_field(spec, item_schema)
        if idf:
            out["id_field"] = idf
        upd = _infer_updated_field(spec, item_schema)
        if upd:
            out["updated_field"] = upd
    pks = _declared_primary_keys(spec, item_schema)
    if pks:
        out["primary_keys"] = pks


def _infer_record_shape(spec: Dict[str, Any], responses: Any) -> Dict[str, Any]:
    """Distill {response_data_key, cursor_path, cursor_mode, id_field} from the
    2xx response schema. Handles top-level arrays and object wrappers.

    ``records_array`` says whether the 2xx is a list of records: True for an
    array of objects (bare or under a data key), False for a scalar, a map, an
    array of scalars or a single entity (GitHub /zen, /emojis, /versions,
    /meta), absent when the schema does not say. The resource cut ranks by it."""
    schema = _flatten_schema(spec, _success_response_schema(spec, responses))
    if not isinstance(schema, dict) or not schema:
        return {}
    out: Dict[str, Any] = _infer_record_shape_of(spec, schema)
    if out.get("record_columns") and "record_is_object" not in out:
        out["records_array"] = True  # positional rows, named from the schema
    elif out.get("response_data_key") is not None and "record_is_object" not in out:
        items = schema.get("items") or {}
        if out["response_data_key"]:
            node: Any = schema
            for part in out["response_data_key"].split("."):
                node = (_flatten_schema(spec, node).get("properties") or {}).get(part) or {}
            items = _flatten_schema(spec, node).get("items") or {}
        out["records_array"] = _is_object_schema(spec, items)
    elif out.get("record_is_object") and out.get("response_data_key") != "":
        out["records_array"] = False  # a single entity, bare or under a data key
    elif "response_data_key" not in out and not out.get("cursor_path") and (
        schema.get("type") in ("string", "integer", "number", "boolean")
        or (not isinstance(schema.get("properties"), dict)
            and not any(k in schema for k in ("oneOf", "anyOf", "allOf")))
    ):
        out["records_array"] = False  # a scalar or a map
    return out


def _infer_record_shape_of(spec: Dict[str, Any], schema: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}

    # Case 1: response is a bare array → records at the top level.
    if schema.get("type") == "array" or "items" in schema:
        out["response_data_key"] = ""
        _items = schema.get("items") or {}
        _record_fields(spec, _items, out)
        # Degenerate/opaque array: the spec types the 2xx as an array but the item
        # schema carries no shape at all (no type/properties/$ref/composition —
        # e.g. NASA APOD's items:{"x-thing":"ok"}). Such "array" typing is
        # untrustworthy — the endpoint may actually return a SINGLE object (NASA
        # /apod returns one apod object, not a list) which would otherwise yield 0
        # rows silently. Flag record_is_object so the runtime wraps a bare-object
        # 2xx as one row; if the API really returns an array, the array still wins
        # (record_is_object is the last-resort wrap in _extract_records).
        _items_flat = _flatten_schema(spec, _items)
        if not (isinstance(_items_flat, dict) and any(
            k in _items_flat
            for k in ("type", "properties", "items", "prefixItems", "$ref", "oneOf", "anyOf", "allOf")
        )):
            out["record_is_object"] = True
        return out

    props = schema.get("properties")
    if not isinstance(props, dict):
        return out

    data_key = ""          # dot-path to the records array
    items_schema: Dict[str, Any] = {}
    cursor_path = _find_cursor_path(spec, props)

    # A top-level object is only treated as a COLLECTION when it carries a
    # collection signal: a next-cursor path, recognizable paging metadata, or a
    # thin wrapper (few keys, dominated by the array). Without any signal the
    # object is a single ENTITY (Jira /myself, /serverInfo) whose object IS the
    # record — taking an incidental sibling array (healthChecks) or diving into a
    # nested sub-array (applicationRoles.items) emits 0 rows / wrong records. A
    # KNOWN data-key (data/results/… — the standard collection contract) is
    # always trusted below, independent of this signal.
    # OData v4 control annotations ("@odata.context", "@odata.count",
    # "@odata.nextLink", "@odata.etag", …) are envelope METADATA, not payload
    # fields. Counting them inflates the wrapper size and defeats the thin-wrapper
    # collection signal: a Dataverse list page
    # {"@odata.context", "@odata.count", "@odata.nextLink", "value":[...]} has 4
    # keys but only ONE real field ("value"), so without discounting the
    # annotations `value` is never recognized as the records array
    # (response_data_key="" → wrong id_field, extraction left to a runtime rescue).
    # Scoped to the "@odata." namespace ONLY — NOT all "@"-prefixed keys — so
    # JSON-LD payloads, where "@graph"/"@list" ARE the records container (not
    # metadata), keep their record-key + id_field inference intact.
    _real_props = [k for k in props if not str(k).lower().startswith("@odata.")]
    has_collection_signal = (
        bool(cursor_path)
        or _has_paging_meta(props)
        or len(_real_props) <= _THIN_WRAPPER_MAX_PROPS
    )

    # Case 2: top-level array property — a known data-key first, then any array.
    for name in _DATA_KEYS:
        for k in props:
            if k.lower() == name:
                pv = _flatten_schema(spec, props[k])
                if pv.get("type") == "array" or "items" in pv:
                    data_key, items_schema = k, pv.get("items") or {}
                    break
        if data_key:
            break
    if not data_key and has_collection_signal:
        for k, v in props.items():
            if str(k).lower().startswith("@odata."):
                continue  # an @odata.* control annotation is never the records array
            pv = _flatten_schema(spec, v)
            if pv.get("type") == "array" or "items" in pv:
                data_key, items_schema = k, pv.get("items") or {}
                break

    # Case 2b: single nested wrapper — records (and often the cursor) live one
    # level down under a domain key, e.g. {"artists": {"items": [...],
    # "cursors": {"after": ...}}} (Spotify). Descend into object properties.
    if not data_key and has_collection_signal:
        for k, v in props.items():
            subprops = _flatten_schema(spec, v).get("properties")
            if not isinstance(subprops, dict):
                continue
            for name in _DATA_KEYS:
                hit = next((sk for sk in subprops if sk.lower() == name), "")
                if not hit:
                    continue
                pv = _flatten_schema(spec, subprops[hit])
                if pv.get("type") == "array" or "items" in pv:
                    data_key, items_schema = f"{k}.{hit}", pv.get("items") or {}
                    if not cursor_path:
                        inner = _find_cursor_path(spec, subprops)
                        if inner:
                            cursor_path = f"{k}.{inner}"
                    break
            if data_key:
                break

    # Case 2c: the only list of rows one level down, under a name that is not
    # a known data key ({"status": ..., "data": {"candles": [[...], ...]}}).
    # Only when it is the ONE such list in the wrapper: two candidates are
    # ambiguous, and an array of strings is a field, never the rows.
    if not data_key and has_collection_signal:
        found = []
        for k, v in props.items():
            subprops = _flatten_schema(spec, v).get("properties")
            if not isinstance(subprops, dict):
                continue
            for sk, sv in subprops.items():
                pv = _flatten_schema(spec, sv)
                if (pv.get("type") == "array" or "items" in pv) and not _is_scalar_schema(
                        spec, pv.get("items") or {}):
                    found.append((f"{k}.{sk}", pv.get("items") or {}))
        if len(found) == 1:
            data_key, items_schema = found[0]

    if data_key:
        out["response_data_key"] = data_key
        _record_fields(spec, items_schema, out)
    if cursor_path:
        out["cursor_path"] = cursor_path
        out["cursor_mode"] = "response"

    # One object under a data key ({"status": "success", "data": {...}}): that
    # object is the record, not the envelope around it. Only for a thin
    # envelope with no id of its own, whose object holds no list of records.
    if not data_key and not cursor_path and len(_real_props) <= _THIN_WRAPPER_MAX_PROPS and not any(
            str(k).lower() == "id" for k in props):
        for name in _DATA_KEYS:
            k = next((k for k in props if str(k).lower() == name), "")
            inner = _flatten_schema(spec, props[k]) if k else {}
            inner_props = inner.get("properties")
            if isinstance(inner_props, dict) and inner_props and not _contains_records_array(
                    spec, inner_props):
                out["response_data_key"] = k
                out["record_is_object"] = True
                _record_fields(spec, inner, out)
                return out

    # Single-entity read: no records array was found AND the 2xx schema carries
    # no array reachable at the top level or one object-level down, so there is
    # genuinely no collection here — the whole response object IS the record
    # (Twilio /Balance.json, Jira /myself, /serverInfo). Left unflagged,
    # _extract_records finds no list and yields 0 rows (the F5 defect). Flag it
    # so the runtime wraps the object as a one-row list. The gate is deliberate:
    # a real (if unparsed) collection always has an array somewhere OR a
    # next-cursor field, so requiring neither means this can never mis-wrap a
    # collection's/paging envelope as a single record.
    if not data_key and not cursor_path and props and not _contains_records_array(spec, props):
        out["record_is_object"] = True
    return out


def _contains_records_array(spec: Dict[str, Any], props: Dict[str, Any]) -> bool:
    """True when a records array is reachable ANYWHERE beneath ``props`` — at any
    object-nesting depth. Used to WITHHOLD the single-entity (``record_is_object``)
    signal from any shape that could still carry a collection ``_infer_record_shape``
    merely failed to name: ``{"payload": {"widgets": [...]}}`` and arbitrarily
    deeper wrappers like ``{"a": {"b": {"items": [...]}}}`` alike. The runtime's
    ``_extract_records`` only names collections at the top level, so a deep array
    goes unparsed; flagging such a shape single-entity would wrap the whole
    envelope as one bogus record and BURY the real N records — the exact corruption
    F5 must never cause. Withholding here is the safe direction (the response stays
    0-rows/auto-detect), so we scan to full depth rather than one level. Cycle- and
    depth-guarded; never raises on a malformed schema."""
    def _walk(node_props: Any, seen: set, depth: int) -> bool:
        if depth > 12 or not isinstance(node_props, dict):
            return False
        for v in node_props.values():
            pv = _flatten_schema(spec, v)
            if not isinstance(pv, dict):
                continue
            if pv.get("type") == "array" or "items" in pv:
                if _is_scalar_schema(spec, pv.get("items") or {}):
                    continue  # exchanges: [string] is a field, not a collection
                return True
            sub = pv.get("properties")
            if isinstance(sub, dict):
                key = id(sub)
                if key in seen:
                    continue
                seen.add(key)
                if _walk(sub, seen, depth + 1):
                    return True
        return False

    return _walk(props, set(), 0)


def _is_top_level_collection(rec: Dict[str, Any]) -> bool:
    """True when a record-shape hint describes a *top-level* collection response:
    a bare array of records (empty ``response_data_key`` + an inferred
    ``id_field``) or a known top-level data-key wrapper (``data``/``items``/
    ``entries``/…).

    Excludes nested/dotted data-keys on purpose. Used only to rescue a GET whose
    path ends in a ``{param}`` from the fetch-by-id heuristic — and on such a
    path a *nested* array is almost always an embedded sub-collection of a single
    fetched record (e.g. Box ``folder.item_collection.entries``), not a real
    top-level collection. The genuine ``{param}``-tail collections we want
    (Spotify ``/me/top/{type}`` → ``{items:[...]}``, GitLab
    ``/projects/search/{query}`` → bare array) are all top-level.
    """
    if not isinstance(rec, dict):
        return False
    dk = rec.get("response_data_key")
    if dk == "" and rec.get("id_field"):
        return True
    return isinstance(dk, str) and bool(dk) and "." not in dk and dk.lower() in _DATA_KEYS


_PATH_PARAM_RE = re.compile(r"\{([^/{}]+)\}")
_DATE_START_TOKENS = frozenset({"from", "start", "since", "begin", "after"})
_DATE_END_TOKENS = frozenset({"to", "end", "until", "till", "before"})


def _infer_date_range(spec: Dict[str, Any], path: str, parameters: Any) -> Dict[str, str]:
    """``{"start", "end", "format"}`` when a path takes exactly two date path
    params (``.../{to_date}/{from_date}``): a window of time to read, not an
    item id. The names say which end is which (from/start/since vs
    to/end/until); otherwise the first in the path is the start. {} else."""
    by_name: Dict[str, Dict[str, Any]] = {}
    for p in parameters or []:
        p = _resolve_ref(spec, p)
        if isinstance(p, dict) and p.get("in") == "path" and p.get("name"):
            by_name.setdefault(p["name"], p)
    dates: List[Tuple[str, str]] = []
    for name in _PATH_PARAM_RE.findall(path or ""):
        p = by_name.get(name) or {}
        fmt = str(_flatten_schema(spec, p.get("schema") or {}).get("format") or p.get("format") or "").lower()
        if fmt in ("date", "date-time") and name not in [d for d, _ in dates]:
            dates.append((name, fmt))
    if len(dates) != 2:
        return {}

    def _side(name: str) -> str:
        tokens = {t.lower() for t in re.split(r"[_\-]|(?<=[a-z0-9])(?=[A-Z])", name) if t}
        if tokens & _DATE_START_TOKENS:
            return "start"
        if tokens & _DATE_END_TOKENS:
            return "end"
        return ""

    (a, fa), (b, fb) = dates
    if (_side(a), _side(b)) in (("end", "start"), ("end", ""), ("", "start")):
        (a, fa), (b, fb) = (b, fb), (a, fa)
    return {"start": a, "end": b, "format": "date-time" if "date-time" in (fa, fb) else "date"}


def parse_endpoints(spec: Dict[str, Any], version: str) -> List[OpenAPIEndpoint]:
    """
    Extract endpoints from OpenAPI/Swagger spec.

    Args:
        spec: Parsed OpenAPI/Swagger spec
        version: "openapi3" or "swagger2"

    Returns:
        List of OpenAPIEndpoint objects
    """
    endpoints = []
    paths = spec.get("paths", {})

    for path, path_item in paths.items():
        if not isinstance(path_item, dict):
            continue

        # F11 — canonicalise colon path params (':id', 'card__:id') to brace
        # form up-front, so is_param_tail detection, path-param derivation, and
        # the runtime URL builder all see '{id}' uniformly.
        path = normalize_path_params(path)

        # Path-level parameters are shared by every operation on the path.
        shared_params = path_item.get("parameters", []) or []

        for method in ["get", "post", "put", "patch", "delete", "options", "head"]:
            if method not in path_item:
                continue

            operation = path_item[method]
            if not isinstance(operation, dict):
                continue

            op_params = (operation.get("parameters", []) or []) + list(shared_params)

            # Pagination/record hints only matter for *collection* reads:
            # a GET whose path does NOT end in a path parameter ("/pets", not
            # "/pets/{id}"). Skipping item-by-id GETs avoids mistaking an
            # embedded array on a single resource (e.g. Pet.photoUrls) for a
            # record wrapper. Best-effort — a malformed schema never breaks parsing.
            pagination_hint: Dict[str, Any] = {}
            record_hint: Dict[str, Any] = {}
            is_param_tail = path.rstrip("/").endswith("}")
            if method == "get":
                try:
                    # Two date path params are the window to read, so a path
                    # ending in one (.../{to_date}/{from_date}) is a collection.
                    date_range = _infer_date_range(spec, path, op_params)
                    if date_range and path.rstrip("/").rsplit("/", 1)[-1].strip("{}") in (
                            date_range["start"], date_range["end"]):
                        is_param_tail = False
                    if not is_param_tail:
                        # Plain collection GET ("/pets", not "/pets/{id}").
                        pagination_hint = _infer_pagination(spec, op_params)
                        record_hint = _infer_record_shape(spec, operation.get("responses", {}))
                        if date_range:
                            pagination_hint["date_range"] = date_range
                    else:
                        # A GET whose path ends in a path parameter is usually a
                        # fetch-by-id, but some real collections sit on a {param}
                        # tail where the param is a search term / type / category,
                        # not an item id — e.g. Spotify /me/top/{type}, GitLab
                        # /projects/search/{query}. Rescue those ONLY with a
                        # two-factor signal: a real pagination param AND a
                        # *top-level* collection response. This excludes
                        # fetch-by-id GETs that merely carry loose limit/offset
                        # (Asana /stories/{gid}) or expose an embedded array on a
                        # single record (Pet.photoUrls, Box folder.item_collection).
                        pag = _infer_pagination(spec, op_params)
                        rec = _infer_record_shape(spec, operation.get("responses", {}))
                        if pag.get("pagination_type") and _is_top_level_collection(rec):
                            pagination_hint, record_hint = pag, rec
                except Exception:  # pragma: no cover — defensive
                    pagination_hint, record_hint = {}, {}

            # Required non-auth header params (e.g. Notion-Version) — for EVERY
            # method, from the merged op+shared params. Own try/except so a
            # malformed header schema never breaks endpoint parsing.
            header_hint: Dict[str, str] = {}
            try:
                header_hint = _infer_required_headers(spec, op_params)
            except Exception:  # pragma: no cover — defensive
                header_hint = {}

            # An operation without its own `security` inherits the document's
            # top-level list (OpenAPI 3 and Swagger 2); its own `security: []`
            # opts it out. Reading only the operation's list dropped Upstox's
            # document-wide bearer requirement.
            op_security = (operation.get("security") if "security" in operation
                           else spec.get("security"))
            security = op_security if isinstance(op_security, list) else []

            endpoint = OpenAPIEndpoint(
                path=path,
                method=method.upper(),
                operation_id=operation.get("operationId"),
                summary=operation.get("summary"),
                description=operation.get("description"),
                parameters=operation.get("parameters", []),
                request_body=operation.get("requestBody"),
                responses=operation.get("responses", {}),
                security=security,
                tags=operation.get("tags", []),
                pagination_hint=pagination_hint,
                record_hint=record_hint,
                header_hint=header_hint,
                write_content_type=_endpoint_write_content_type(operation.get("requestBody")),
            )
            endpoints.append(endpoint)

    return endpoints


_ABSOLUTE_HTTP_URL_RE = re.compile(r"^https?://[^/\s{}]+", re.IGNORECASE)
_SERVER_VAR_RE = re.compile(r"\{([^/{}]+)\}")


def _substitute_server_variables(url: str, server: Dict[str, Any]) -> str:
    """Resolve OpenAPI Server-Variable templates ('{protocol}://{hostpath}')
    against each variable's declared ``default``. Unknown variables are left
    as-is (so the result stays non-absolute → refused by the caller)."""
    variables = server.get("variables") or {}
    if not variables or "{" not in url:
        return url

    def _repl(m: "re.Match[str]") -> str:
        var = variables.get(m.group(1)) or {}
        default = var.get("default")
        return str(default) if default not in (None, "") else m.group(0)

    return _SERVER_VAR_RE.sub(_repl, url)


def parse_base_url(spec: Dict[str, Any], version: str) -> Optional[str]:
    """Extract an ABSOLUTE base URL from the spec.

    F9 — a self-hostable OSS spec routinely omits its host: it declares a
    templated ``{protocol}://{hostpath}`` (sonarr), a relative ``/api`` (immich,
    authentik), or no ``servers``/``host`` at all (mealie, gitea, grafana). The
    old code returned those verbatim, so the generated connector baked an invalid
    or hostless base_url and every request failed (``MissingSchema`` /
    connection-refused). We now (1) substitute server-variable defaults, then
    (2) return the URL ONLY when it is absolute (scheme + host). A non-absolute
    result yields ``None`` → the caller refuses with ``missing: base_url`` (the
    correct behaviour — the user supplies their instance host, which becomes the
    base_url and its editable config-field default; see F8)."""
    if version == "openapi3":
        servers = spec.get("servers", [])
        if servers and isinstance(servers[0], dict):
            url = servers[0].get("url") or ""
            url = _substitute_server_variables(url, servers[0])
            if _ABSOLUTE_HTTP_URL_RE.match(url):
                return url
    elif version == "swagger2":
        host = spec.get("host", "")
        basePath = spec.get("basePath", "")
        schemes = spec.get("schemes", ["https"])
        if host:
            scheme = schemes[0] if schemes else "https"
            url = f"{scheme}://{host}{basePath}"
            if _ABSOLUTE_HTTP_URL_RE.match(url):
                return url
    return None


def parse_relative_server_url(spec: Dict[str, Any], version: str) -> Optional[str]:
    """``servers[0].url`` when it is a relative reference ('/api/v3', 'v1').

    OpenAPI 3 resolves a relative server URL against the location the document
    is served from. The spec alone has no location, so ``parse_base_url`` refuses
    it (F9); this returns it for a caller that knows the location. A templated
    URL left unresolved, or one with a scheme, is not relative and gives None."""
    if version != "openapi3":
        return None
    servers = spec.get("servers", [])
    if not servers or not isinstance(servers[0], dict):
        return None
    url = _substitute_server_variables(str(servers[0].get("url") or ""), servers[0]).strip()
    if not url or "{" in url or "://" in url or url.startswith("//"):
        return None
    return url


_COLON_PARAM_RE = re.compile(r"(^|[/_]):([A-Za-z_][A-Za-z0-9_]*)")


def normalize_path_params(path: str) -> str:
    """F11 — canonicalise Rails/Compojure/reitit/Sinatra colon path params to
    the OpenAPI brace form.

    ``/api/card/:id`` → ``/api/card/{id}`` and Metabase's virtual-table route
    ``/api/table/card__:id/fks`` → ``/api/table/card__{id}/fks``. The runtime URL
    builder and the fail-loud missing-param guard both key on ``{`` — a literal
    ``:id`` skips both and ships on the wire, 404-ing silently. Normalising here
    (at discovery) means path-param derivation, config fields, and substitution
    all see the brace form uniformly. Only a colon at a segment/word boundary
    (after ``/`` or ``_`` or start) is a param, so ``://`` and matrix values are
    untouched."""
    if not path or ":" not in path:
        return path
    return _COLON_PARAM_RE.sub(lambda m: f"{m.group(1)}{{{m.group(2)}}}", path)


# HTTP methods that name an Operation Object inside a Path Item.
_OPENAPI_HTTP_METHODS = frozenset(
    ("get", "put", "post", "delete", "options", "head", "patch", "trace")
)
# The two OpenAPI keywords that carry illustrative sample payloads.
_EXAMPLE_KEYS = ("example", "examples")


def _strip_example_keys(obj: Any) -> None:
    """Drop ``example``/``examples`` keys directly on a mapping, in place."""
    if isinstance(obj, dict):
        for k in _EXAMPLE_KEYS:
            obj.pop(k, None)


def _strip_media_examples(container: Any) -> None:
    """Strip example payloads from a Media-Type container (``{content: {...}}``)
    and from the container itself, in place. Never touches ``schema``."""
    if not isinstance(container, dict):
        return
    _strip_example_keys(container)  # parameter/header-level example(s)
    content = container.get("content")
    if isinstance(content, dict):
        for media_type in content.values():
            _strip_example_keys(media_type)  # media-type example(s); schema kept


def slim_openapi_spec(spec: Dict[str, Any]) -> Dict[str, Any]:
    """Return a copy of ``spec`` with example *payloads* removed.

    Real-world specs (Stripe, GitHub, …) can be multiple MB, dominated by
    illustrative ``example``/``examples`` blocks. The deterministic parser here
    NEVER reads them — record shape and pagination are inferred from ``schema``
    only (see ``_infer_record_shape``/``_infer_pagination``; lines below note
    that examples are "illustrative, not normative"). Removing them is therefore
    lossless for generation while cutting request/parse footprint. The GET
    response examples the save-time replay checks against are taken first, by
    ``extract_response_examples`` in ``parse_openapi_spec``.

    Scope is deliberately narrow to stay lossless: we strip ``example``/
    ``examples`` ONLY at Media-Type, Parameter, and Header positions (inside
    ``requestBody``/``responses``/``parameters``) plus the ``components.examples``
    section. We NEVER descend into ``schema`` objects — a JSON-Schema
    ``properties`` map may legitimately contain a property literally named
    ``example``, which is real contract data, not a sample. Endpoints, methods,
    parameters, security, servers and all schemas are preserved verbatim.

    Idempotent. Returns ``spec`` unchanged (not copied) when it is not a dict.
    """
    if not isinstance(spec, dict):
        return spec
    slimmed = copy.deepcopy(spec)

    paths = slimmed.get("paths")
    if isinstance(paths, dict):
        for path_item in paths.values():
            if not isinstance(path_item, dict):
                continue
            # Path-level shared parameters.
            for param in path_item.get("parameters", []) or []:
                _strip_media_examples(param)
            for method, operation in path_item.items():
                # YAML path-item keys can be non-strings (``on:`` -> True,
                # ``200:`` -> int); the parser tolerates them, so must we.
                if not isinstance(method, str) or method.lower() not in _OPENAPI_HTTP_METHODS:
                    continue
                if not isinstance(operation, dict):
                    continue
                for param in operation.get("parameters", []) or []:
                    _strip_media_examples(param)
                _strip_media_examples(operation.get("requestBody"))
                responses = operation.get("responses")
                if isinstance(responses, dict):
                    for response in responses.values():
                        if not isinstance(response, dict):
                            continue
                        _strip_media_examples(response)
                        headers = response.get("headers")
                        if isinstance(headers, dict):
                            for header in headers.values():
                                _strip_media_examples(header)

    # OpenAPI 3.x reusable example objects — never referenced by the parser.
    components = slimmed.get("components")
    if isinstance(components, dict):
        components.pop("examples", None)

    return slimmed


# Response examples kept for the save-time replay (generator-trust P3c,
# agents/example_replay.py), which runs the generated connector's own record
# extraction against each GET's documented 2xx example. Taken before
# slim_openapi_spec drops them, and bounded so a multi-MB spec adds little to the
# session: a list keeps its first items, a long string is cut, an entry over its
# cap is dropped, and the whole stays under the total cap. Never put in an LLM
# prompt — an example is row-shaped data.
_EXAMPLE_LIST_ITEMS = 3
_EXAMPLE_STR_CHARS = 256
_EXAMPLE_MAX_DEPTH = 12
_EXAMPLE_ENTRY_MAX_BYTES = 16 * 1024
_EXAMPLE_TOTAL_MAX_BYTES = 256 * 1024
_NO_EXAMPLE = object()


def response_example_key(method: str, path: str) -> str:
    """``"GET /pets"`` — the key an example is kept under, in the form a
    generated resource's ``endpoint`` takes (brace params, no trailing slash)."""
    return f"{method.upper()} {normalize_path_params(path or '').rstrip('/') or '/'}"


def _trim_example(value: Any, depth: int = 0) -> Any:
    """``value`` with every list cut to its first items and every long string
    cut short; anything YAML parsed that JSON can't hold (a date) as text."""
    if depth > _EXAMPLE_MAX_DEPTH:
        return None
    if isinstance(value, dict):
        return {str(k): _trim_example(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_trim_example(v, depth + 1) for v in value[:_EXAMPLE_LIST_ITEMS]]
    if isinstance(value, str):
        return value[:_EXAMPLE_STR_CHARS]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)


def _media_example(spec: Dict[str, Any], media: Any) -> Any:
    """The whole-body example a Media-Type object documents: ``example``, else
    the first ``examples`` entry with a ``value`` (``$ref`` to
    ``components.examples`` followed), else its schema's own ``example`` (or
    3.1 ``examples[0]``). _NO_EXAMPLE when none."""
    if not isinstance(media, dict):
        return _NO_EXAMPLE
    if "example" in media:
        return media["example"]
    examples = media.get("examples")
    if isinstance(examples, dict):
        for ex in examples.values():
            ex = _resolve_ref(spec, ex)
            if "value" in ex:
                return ex["value"]
    schema = _resolve_ref(spec, media.get("schema"))
    if "example" in schema:
        return schema["example"]
    schema_examples = schema.get("examples")
    if isinstance(schema_examples, list) and schema_examples:
        return schema_examples[0]
    return _NO_EXAMPLE


def _response_example(spec: Dict[str, Any], responses: Any) -> Any:
    """The documented example body of an operation's 2xx response (JSON media
    types only), or _NO_EXAMPLE."""
    resp = _success_response(spec, responses)
    if not resp:
        return _NO_EXAMPLE
    content = resp.get("content")
    if isinstance(content, dict):  # openapi3
        for mime, media in content.items():
            if "json" in str(mime).lower() or str(mime) == "*/*":
                value = _media_example(spec, media)
                if value is not _NO_EXAMPLE:
                    return value
        return _NO_EXAMPLE
    examples = resp.get("examples")  # swagger2: {mime: body}
    if isinstance(examples, dict):
        for mime, value in examples.items():
            if "json" in str(mime).lower():
                return value
    return _media_example(spec, {"schema": resp.get("schema")})


def extract_response_examples(spec: Dict[str, Any]) -> Dict[str, Any]:
    """``{"GET /pets": <example body>}`` for every GET whose 2xx response
    documents a JSON object or array example (a JSON-encoded string is decoded),
    trimmed and size-bounded (see the caps above). Collection paths go first,
    then ``{param}``-tail ones, so the total cap drops fetch-by-id examples
    before list ones. Never raises: a malformed example is skipped."""
    out: Dict[str, Any] = {}
    paths = spec.get("paths") if isinstance(spec, dict) else None
    if not isinstance(paths, dict):
        return out
    gets = [
        (path, item["get"]) for path, item in paths.items()
        if isinstance(path, str) and isinstance(item, dict) and isinstance(item.get("get"), dict)
    ]
    gets.sort(key=lambda pg: pg[0].rstrip("/").endswith("}"))
    total = 0
    for path, op in gets:
        key = response_example_key("GET", path)
        if key in out:
            continue
        try:
            value = _response_example(spec, op.get("responses"))
            if isinstance(value, str) and value.lstrip()[:1] in ("{", "["):
                value = json.loads(value)
            if not isinstance(value, (dict, list)):
                continue
            value = _trim_example(value)
            size = len(json.dumps(value))
        except Exception:
            continue
        if size > _EXAMPLE_ENTRY_MAX_BYTES or total + size > _EXAMPLE_TOTAL_MAX_BYTES:
            continue
        out[key] = value
        total += size
    return out


def parse_openapi_spec(content: str) -> OpenAPIDiscoveryResult:
    """
    Parse OpenAPI/Swagger spec content.

    Args:
        content: JSON or YAML spec content

    Returns:
        OpenAPIDiscoveryResult with parsed data
    """
    # OData $metadata is CSDL/EDMX XML, not OpenAPI. Convert it up front so every
    # ingestion route (inline paste, direct URL, well-known discovery, generation
    # augmentation) — all of which converge here — lowers a normal OpenAPI dict
    # downstream. Microsoft/SAP publish only $metadata, not OpenAPI. Fix #4.
    if looks_like_csdl(content):
        spec = csdl_to_openapi(content)
        if not spec:
            return OpenAPIDiscoveryResult(
                success=False,
                error="Failed to parse OData $metadata (CSDL/EDMX) document",
            )
        format_type = "json"
    else:
        spec, format_type = _parse_spec_content(content)

    if not spec:
        return OpenAPIDiscoveryResult(
            success=False,
            error="Failed to parse spec content as JSON or YAML"
        )

    version = _detect_spec_version(spec)
    if version == "unknown":
        return OpenAPIDiscoveryResult(
            success=False,
            error="Unknown spec format (not OpenAPI 3.x or Swagger 2.0)"
        )

    # Drop illustrative example payloads before extraction. Lossless (the
    # parser reads schemas only, never examples) and keeps large real-world
    # specs light. Covers all three spec sources — inline, URL, and
    # docs-discovered all converge here. The GET response examples are kept
    # first, bounded, for the save-time replay.
    response_examples = extract_response_examples(spec)
    spec = slim_openapi_spec(spec)

    _is_odata = is_odata(spec)

    config = _load_discovery_config()
    
    security_schemes = []
    if config.get("extract_security_schemes", True):
        security_schemes = parse_security_schemes(spec, version)
    
    endpoints = parse_endpoints(spec, version)
    base_url = parse_base_url(spec, version)
    
    info = spec.get("info", {})
    
    return OpenAPIDiscoveryResult(
        success=True,
        spec_version=version,
        security_schemes=security_schemes,
        endpoints=endpoints,
        base_url=base_url,
        relative_server_url=None if base_url else parse_relative_server_url(spec, version),
        info={
            "title": info.get("title"),
            "version": info.get("version"),
            "description": info.get("description"),
            # ReDoc/Redocly `info.x-logo.url` — the vendor's own declared logo.
            # Captured here so the logo downloader can fetch it directly instead
            # of guessing a brand slug from the connector id.
            "x_logo": (info.get("x-logo") or {}).get("url")
            if isinstance(info.get("x-logo"), dict) else None,
        },
        confidence=config.get("security_scheme_confidence", 0.95),
        is_odata=_is_odata,
        response_examples=response_examples,
    )


class OpenAPIDiscoverer:
    """
    Multi-stage OpenAPI spec discoverer.
    
    Stages:
    A. Check explicit metadata URLs
    B. Probe well-known paths
    C. Mine links from HTML docs
    D. Scan sitemap/robots.txt
    """
    
    def __init__(
        self,
        timeout: int = 10,
        max_retries: int = 2,
    ):
        self.timeout = timeout
        self.max_retries = max_retries
        self._http_client: Optional[httpx.AsyncClient] = None
        self._config = _load_discovery_config()
    
    async def _get_client(self) -> httpx.AsyncClient:
        """Get or create HTTP client"""
        if self._http_client is None:
            # pinned_async_client pins DNS to a single validated global IP so
            # check-and-connect are ATOMIC (closes the DNS-rebinding TOCTOU: a
            # plain client re-resolves at connect time, letting a rebinding
            # resolver answer the _hop_is_safe check public and the socket
            # private). The per-hop _hop_is_safe/allowlist checks below stay as a
            # cheap early-out; the transport pin is the actual boundary.
            self._http_client = pinned_async_client(
                httpx,
                timeout=self.timeout,
                # follow_redirects=False + manual per-hop SSRF revalidation:
                # validate_url() only gates the INITIAL host, so httpx auto-
                # following a 30x to http://169.254.169.254/ (cloud IMDS) or an
                # RFC1918 host would bypass the check. See _fetch_url().
                follow_redirects=False,
                headers={
                    "Accept": "application/json, application/yaml, application/x-yaml, */*",
                    "User-Agent": "RsyncAI-OpenAPIDiscovery/1.0",
                }
            )
        return self._http_client
    
    async def close(self):
        """Close HTTP client"""
        if self._http_client:
            await self._http_client.aclose()
            self._http_client = None
    
    @staticmethod
    def _hop_is_safe(target_url: str) -> bool:
        """Re-run SSRF host safety on a redirect target before following it.

        The client has follow_redirects=False so this runs on every hop. We
        reject IP-literal private hosts and hostnames that resolve to a
        private / loopback / link-local IP (blocks cloud IMDS 169.254.169.254).
        """
        try:
            hostname = urlparse(target_url).hostname or ""
        except Exception:
            return False
        if not hostname:
            return False
        # IP-literal private host (e.g. http://169.254.169.254/)
        if is_private_ip(hostname):
            return False
        # Hostname that resolves to a private IP
        _ip, err = resolve_hostname_safe(hostname)
        if err is not None:
            return False
        return True

    async def _fetch_url(self, url: str) -> Optional[str]:
        """Fetch content from URL with retries.

        Redirects are followed MANUALLY (client has follow_redirects=False) so
        that each hop's host is re-validated against SSRF — an auto-followed
        30x to an internal / cloud-metadata address would bypass the caller's
        validate_url() gate. Bounded to _MAX_REDIRECTS hops.

        A body over the spec size limit raises SpecTooLargeError (not retried):
        returning None would let discovery move on and generate from the docs
        without saying why the spec it found was not used.
        """
        client = await self._get_client()
        _MAX_REDIRECTS = 5

        for attempt in range(self.max_retries + 1):
            try:
                current = url
                for _ in range(_MAX_REDIRECTS + 1):
                    async with client.stream("GET", current) as response:
                        if response.is_redirect:
                            location = response.headers.get("location")
                            if not location:
                                break
                            next_url = urljoin(current, location)
                            if not self._hop_is_safe(next_url):
                                logger.warning(
                                    f"SSRF guard blocked redirect target during discovery fetch: {next_url}"
                                )
                                return None
                            current = next_url
                            continue
                        if response.status_code == 200:
                            text = await read_capped(response, source_url=url)
                            check_spec_size(text, source_url=url)
                            return text
                        elif response.status_code in (404, 403, 401):
                            return None  # Don't retry these
                        break
                else:
                    logger.warning(f"Redirect budget exhausted for discovery fetch: {url}")
                    return None
            except SpecRefusedError:
                raise
            except Exception as e:
                if attempt == self.max_retries:
                    logger.debug(f"Failed to fetch {url}: {e}")

        return None
    
    async def discover(
        self,
        service_name: str,
        base_url: Optional[str] = None,
        metadata_spec_url: Optional[str] = None,
        html_content: Optional[str] = None,
    ) -> OpenAPIDiscoveryResult:
        """
        Discover OpenAPI spec using multi-stage approach.
        
        Args:
            service_name: Service name for URL generation
            base_url: Base API URL if known
            metadata_spec_url: Explicit spec URL from metadata
            html_content: HTML docs content for link mining
            
        Returns:
            OpenAPIDiscoveryResult
        """
        # Stage A: Explicit metadata URL
        if metadata_spec_url:
            validation = validate_url(metadata_spec_url, service_name, skip_dns_check=False)
            if validation.valid:
                content = await self._fetch_url(metadata_spec_url)
                if content:
                    result = await parse_spec(
                        content, parse_openapi_spec, source_url=metadata_spec_url
                    )
                    if result.success:
                        result.spec_url = metadata_spec_url
                        result.discovery_stage = DiscoveryStage.METADATA
                        logger.info(f"OpenAPI discovered via metadata: {metadata_spec_url}")
                        return result
        
        # Stage B: Well-known paths
        well_known_paths = self._config.get("well_known_paths", DEFAULT_WELL_KNOWN_PATHS)
        
        if base_url:
            for path in well_known_paths:
                spec_url = urljoin(base_url.rstrip("/") + "/", path.lstrip("/"))
                validation = validate_url(spec_url, service_name, skip_dns_check=False)
                if not validation.valid:
                    continue
                
                content = await self._fetch_url(spec_url)
                if content:
                    result = await parse_spec(content, parse_openapi_spec, source_url=spec_url)
                    if result.success:
                        result.spec_url = spec_url
                        result.discovery_stage = DiscoveryStage.WELL_KNOWN
                        logger.info(f"OpenAPI discovered via well-known path: {spec_url}")
                        return result
        
        # Stage C: Link mining from HTML
        if html_content:
            spec_urls = self._mine_links_from_html(html_content, base_url)
            for spec_url in spec_urls[:5]:  # Limit to 5 candidates
                validation = validate_url(spec_url, service_name, skip_dns_check=False)
                if not validation.valid:
                    continue
                
                content = await self._fetch_url(spec_url)
                if content:
                    result = await parse_spec(content, parse_openapi_spec, source_url=spec_url)
                    if result.success:
                        result.spec_url = spec_url
                        result.discovery_stage = DiscoveryStage.LINK_MINING
                        logger.info(f"OpenAPI discovered via link mining: {spec_url}")
                        return result
        
        # Stage D: Sitemap scanning (less common, skip for now)
        # Could add sitemap.xml parsing here if needed
        
        return OpenAPIDiscoveryResult(
            success=False,
            discovery_stage=DiscoveryStage.NONE,
            error="No OpenAPI spec discovered"
        )
    
    def _mine_links_from_html(
        self,
        html_content: str,
        base_url: Optional[str] = None
    ) -> List[str]:
        """Extract potential OpenAPI URLs from HTML content"""
        urls = []
        link_patterns = self._config.get("link_patterns", LINK_PATTERNS)
        
        # Find all href and src attributes
        href_pattern = r'(?:href|src)=["\']([^"\']+)["\']'
        matches = re.findall(href_pattern, html_content, re.IGNORECASE)
        
        for match in matches:
            # Check if URL matches any OpenAPI pattern
            for pattern in link_patterns:
                if re.search(pattern, match, re.IGNORECASE):
                    # Resolve relative URLs
                    if base_url and not match.startswith(('http://', 'https://')):
                        full_url = urljoin(base_url, match)
                    else:
                        full_url = match
                    
                    if full_url.startswith(('http://', 'https://')) and full_url not in urls:
                        urls.append(full_url)
        
        return urls


def security_scheme_to_auth_type(scheme: SecurityScheme) -> Dict[str, Any]:
    """
    Convert OpenAPI security scheme to auth inference format.
    
    Args:
        scheme: SecurityScheme from OpenAPI spec
        
    Returns:
        Dict compatible with auth_inferrer format
    """
    if scheme.scheme_type == AuthSchemeType.API_KEY:
        header_name = scheme.api_key_name or "X-API-Key"
        if scheme.api_key_in == "header":
            return {
                "type": "api_key",
                "header_name": header_name,
                "header_prefix": "",
                "confidence": 0.95,
                "source": "openapi_spec",
            }
        elif scheme.api_key_in == "query":
            return {
                "type": "api_key_query",
                "query_param": header_name,
                "confidence": 0.95,
                "source": "openapi_spec",
            }
    
    elif scheme.scheme_type == AuthSchemeType.HTTP_BASIC:
        return {
            "type": "basic",
            "confidence": 0.95,
            "source": "openapi_spec",
        }
    
    elif scheme.scheme_type == AuthSchemeType.HTTP_BEARER:
        return {
            "type": "bearer",
            "header_name": "Authorization",
            "header_prefix": "Bearer",
            "bearer_format": scheme.bearer_format,
            "confidence": 0.95,
            "source": "openapi_spec",
        }
    
    elif scheme.scheme_type == AuthSchemeType.OAUTH2:
        flows = scheme.oauth2_flows
        flow_info = {}
        
        if "authorizationCode" in flows:
            flow = flows["authorizationCode"]
            flow_info = {
                "flow_type": "authorization_code",
                "auth_url": flow.get("authorizationUrl"),
                "token_url": flow.get("tokenUrl"),
                "scopes": list(flow.get("scopes", {}).keys()),
            }
        elif "clientCredentials" in flows:
            flow = flows["clientCredentials"]
            flow_info = {
                "flow_type": "client_credentials",
                "token_url": flow.get("tokenUrl"),
                "scopes": list(flow.get("scopes", {}).keys()),
            }
        elif "implicit" in flows:
            flow = flows["implicit"]
            flow_info = {
                "flow_type": "implicit",
                "auth_url": flow.get("authorizationUrl"),
                "scopes": list(flow.get("scopes", {}).keys()),
            }
        
        return {
            "type": "oauth2",
            "oauth_flows": flow_info,
            "confidence": 0.95,
            "source": "openapi_spec",
        }
    
    elif scheme.scheme_type == AuthSchemeType.OPENID_CONNECT:
        return {
            "type": "openid_connect",
            "discovery_url": scheme.openid_connect_url,
            "confidence": 0.95,
            "source": "openapi_spec",
        }
    
    return {
        "type": "unknown",
        "confidence": 0.5,
        "source": "openapi_spec",
    }


# A scheme the spec documents as deprecated (usually only in prose, e.g. Gitea's
# query-param `access_token`: "deprecated for removal in Gitea 1.23"). Matched
# case-insensitively on the `deprecat` stem so "deprecated"/"deprecation"/
# "deprecating" all trip it. Deprecated schemes are pushed to the back of the
# auth-method ordering so they never become the connector default (an API may
# still accept a deprecated scheme today but drop it in a future version).
_DEPRECATED_RE = re.compile(r"deprecat", re.IGNORECASE)


def _scheme_is_deprecated(scheme: SecurityScheme) -> bool:
    """True when the security scheme's spec description marks it deprecated."""
    return bool(_DEPRECATED_RE.search(getattr(scheme, "description", None) or ""))


# A scheme description that shows the Authorization header's literal VALUE with no
# auth scheme in front of it (ClickUp: "add it to the header as `Authorization:
# pk_...`") documents a BARE token. apiKey schemes have no prefix field, so this
# prose is the only place the spec says so — and the architect's Bearer default for
# an empty Authorization prefix must stand down for it, or every request 401s.
_AUTH_HEADER_EXAMPLE_RE = re.compile(
    r"authorization\s*:[\s`'\"*]*([^\s`'\"*]+)", re.IGNORECASE)
_AUTH_SCHEME_WORDS = frozenset({
    "bearer", "basic", "token", "digest", "negotiate", "ntlm", "apikey", "api-key",
    "key", "hmac", "hawk", "oauth", "jwt", "sso-key",
})
# "Authorization: the key from your settings" is prose, not an example value.
_PLAIN_WORD_RE = re.compile(r"[A-Za-z][a-z]*")


def _scheme_documents_bare_token(scheme: SecurityScheme) -> bool:
    """True when the scheme's description shows ``Authorization: <token>`` with no
    scheme word. Any one bare example wins: a description that ALSO shows the
    OAuth form (``Authorization: Bearer {access_token}``) is describing a different
    credential than the pasted API key this scheme carries."""
    description = getattr(scheme, "description", None) or ""
    for m in _AUTH_HEADER_EXAMPLE_RE.finditer(description):
        value = m.group(1).rstrip(".,;:)")
        if not value or value.lower() in _AUTH_SCHEME_WORDS or _PLAIN_WORD_RE.fullmatch(value):
            continue
        return True
    return False


def auth_schemes_by_type(schemes: List[SecurityScheme]) -> Dict[str, Dict[str, Any]]:
    """Index parsed OpenAPI security schemes by canonical rsync.ai auth type.

    Returns ``{auth_type: {"header_name", "header_prefix", "query_param",
    "deprecated"}}`` so the architect can set the EXACT header / query parameter
    the spec declares for each scheme — not just the single "primary" one
    ``_pick_primary_scheme`` selects. This is what lets a connector whose primary
    scheme is OAuth2 still carry the correct ``x-api-token`` header (or
    ``?api_token=`` query param) for its secondary apiKey scheme.

    ``auth_type`` is the canonical string used elsewhere ("api_key",
    "api_key_query", "bearer", "basic", "oauth2"). An apiKey declared
    ``in: query`` collapses to "api_key_query"; ``openid_connect`` folds into
    "oauth2". The first scheme of a given type wins — EXCEPT a non-deprecated
    scheme always beats a deprecated one of the same type (so a spec that
    documents a deprecated apiKey-header alongside a live one keeps the live
    wire details).
    """
    out: Dict[str, Dict[str, Any]] = {}
    for scheme in schemes or []:
        info = security_scheme_to_auth_type(scheme)
        t = info.get("type")
        if t == "openid_connect":
            t = "oauth2"
        if not t or t == "unknown":
            continue
        deprecated = _scheme_is_deprecated(scheme)
        if t in out:
            # First-wins, but let a live scheme supplant a deprecated same-type one.
            if not (out[t].get("deprecated") and not deprecated):
                continue
        out[t] = {
            "header_name": info.get("header_name"),
            "header_prefix": info.get("header_prefix"),
            "query_param": info.get("query_param"),
            # F12 — the raw scheme NAME (e.g. 'CustomAuthentication') lets the
            # architect avoid defaulting a non-standard Authorization apiKey scheme
            # to 'Bearer' (Jellyfin's MediaBrowser token would 401 as 'Bearer <k>').
            "scheme_name": getattr(scheme, "name", None),
            # The description documents `Authorization: <token>` with no scheme, so
            # the architect keeps the empty prefix instead of defaulting to Bearer.
            "bare_token": _scheme_documents_bare_token(scheme),
            # Deprecation notice (prose-only in most specs) → de-prioritized in
            # build_supported_auth_methods so it never leads / becomes default.
            "deprecated": deprecated,
        }
    return out


# Default auth method ordering for multi-scheme APIs. A single pasted token
# (bearer / api_key) is the lowest-friction credential for a self-serve
# connector, so it leads; OAuth2 (needs provider registration + a redirect
# dance) trails. The first entry becomes the connector's default auth method.
#
# HEADER apiKey beats QUERY apiKey ("api_key" < "api_key_query"): a token in the
# URL query string leaks into logs/proxies and is more often the scheme an API
# marks deprecated (Gitea's ?access_token=), so a header credential is the safer
# default when a spec offers both.
_AUTH_METHOD_PRIORITY = ["bearer", "api_key", "api_key_query", "basic", "oauth2"]

# Canonical connection-config field(s) per auth type. MUST mirror
# architect_rest._CANONICAL_CONFIG_KEYS / _merge_auth_config_fields so the
# runtime dispatcher and the connection form agree on the same key.
_AUTH_CONFIG_KEYS = {
    "api_key": ["api_key"],
    "api_key_query": ["api_key"],
    "bearer": ["access_token", "token"],
    "oauth2": ["access_token"],
    "basic": ["username", "password"],
}


def build_supported_auth_methods(schemes: List[SecurityScheme]) -> List[Dict[str, Any]]:
    """Build the full multi-auth method list from parsed OpenAPI security schemes.

    Used when a spec declares MORE THAN ONE scheme (e.g. Pipedrive: oauth2 +
    apiKey + basic): the generated connector then accepts any of them and the
    user picks one, instead of being locked to the single "primary" scheme —
    which would strand a user who only holds, say, a personal API token.

    Each method carries the EXACT wire details from the spec (header name or
    query param) plus the canonical config field the connection form collects.
    Ordered token-friendly first (see ``_AUTH_METHOD_PRIORITY``), with deprecated
    schemes pushed to the back regardless of type so a live scheme always leads;
    the first entry is the connector default.
    """
    by_type = auth_schemes_by_type(schemes)
    # Sort key: (deprecated?, type-priority). Deprecation dominates — a live
    # query-param apiKey outranks a deprecated header one — so the default is
    # never a scheme the vendor is phasing out.
    ordered = sorted(
        by_type.keys(),
        key=lambda t: (
            1 if by_type[t].get("deprecated") else 0,
            _AUTH_METHOD_PRIORITY.index(t) if t in _AUTH_METHOD_PRIORITY else 99,
        ),
    )
    out: List[Dict[str, Any]] = []
    for t in ordered:
        info = by_type[t]
        entry: Dict[str, Any] = {"method": t, "config_keys": _AUTH_CONFIG_KEYS.get(t, [])}
        if t == "api_key_query":
            qp = info.get("query_param")
            entry["query_param"] = qp
            entry["description"] = f"API key sent as the '?{qp}=' URL query parameter."
        elif t == "api_key":
            name = info.get("header_name") or "X-API-Key"
            entry["header_name"] = name
            entry["header_prefix"] = ""
            entry["description"] = f"API key sent in the '{name}' request header."
        elif t == "bearer":
            entry["header_name"] = "Authorization"
            entry["header_prefix"] = "Bearer"
            entry["description"] = "Bearer token sent in the 'Authorization' header."
        elif t == "oauth2":
            entry["header_name"] = "Authorization"
            entry["header_prefix"] = "Bearer"
            entry["description"] = "OAuth2 access token sent in the 'Authorization' header."
        elif t == "basic":
            entry["description"] = "HTTP Basic authentication (username + password)."
        out.append(entry)
    return out


def co_required_credential_headers(
    schemes: List[SecurityScheme],
    requirement_blocks: List[Dict[str, List[str]]],
) -> List[Dict[str, str]]:
    """Detect apiKey-in-header schemes an API requires TOGETHER on one call.

    OpenAPI expresses "needs BOTH" as a SINGLE security requirement block listing
    multiple schemes (``security: [{apiKeyAuth: [], appKeyAuth: []}]`` = AND);
    SEPARATE blocks (``[{apiKeyAuth: []}, {appKeyAuth: []}]``) are OR alternatives.
    ``auth_schemes_by_type`` / ``build_supported_auth_methods`` only see the flat
    scheme LIST and collapse by type, so they reduce Datadog's two required
    headers to one — the connector then sends a single header and the API 403s.

    Returns ``[{"scheme_name", "header_name"}]`` for every apiKey-in-header scheme
    that co-occurs with at least one OTHER apiKey-in-header scheme inside the same
    requirement block. Empty when the spec only offers alternatives (pure OR), a
    single scheme, or a block that mixes a header cred with a non-header /
    non-apiKey scheme (no multi-HEADER AND group to collapse).
    """
    header_by_name: Dict[str, str] = {}
    for s in schemes or []:
        if (
            s.scheme_type == AuthSchemeType.API_KEY
            and (s.api_key_in or "").lower() == "header"
            and s.api_key_name
        ):
            header_by_name[s.name] = s.api_key_name

    out: List[Dict[str, str]] = []
    seen: set = set()
    for block in requirement_blocks or []:
        if not isinstance(block, dict):
            continue
        names = [n for n in block.keys() if n in header_by_name]
        if len(names) < 2:
            # single scheme, or the block co-lists a non-header/non-apiKey scheme
            continue
        for n in names:
            if n in seen:
                continue
            seen.add(n)
            out.append({"scheme_name": n, "header_name": header_by_name[n]})
    return out


def every_operation_requires_auth(endpoints: List[OpenAPIEndpoint]) -> bool:
    """True when every operation names a security requirement it cannot skip.

    False for an operation with no requirement (`security: []`, or none in the
    document) and for one with an empty `{}` alternative, which allows an
    anonymous call. The architect makes a credential `required` only when this
    is True.
    """
    if not endpoints:
        return False
    for ep in endpoints:
        blocks = [b for b in (ep.security or []) if isinstance(b, dict)]
        if not blocks or any(not b for b in blocks):
            return False
    return True


# Flow precedence when a spec declares more than one OAuth2 flow: a user-
# interactive authorization_code beats server-to-server client_credentials beats
# the token-leaking implicit/password grants. The first match wins.
_OAUTH_FLOW_PRECEDENCE = [
    ("authorizationCode", "authorization_code"),
    ("clientCredentials", "client_credentials"),
    ("implicit", "implicit"),
    ("password", "password"),
]

# OData / Dynamics (S2S): when a spec declares BOTH authorization_code and
# client_credentials, the machine-to-machine client_credentials grant is the
# correct one (there is no interactive user). Only the first two entries differ
# from the default precedence.
_ODATA_OAUTH_FLOW_PRECEDENCE = [
    ("clientCredentials", "client_credentials"),
    ("authorizationCode", "authorization_code"),
    ("implicit", "implicit"),
    ("password", "password"),
]


def oauth_flow_from_schemes(
    schemes: List[SecurityScheme],
    prefer_client_credentials: bool = False,
) -> Optional[Dict[str, Any]]:
    """Extract the primary OAuth2 flow (type + endpoints) from parsed schemes.

    Returns ``{flow_type, authorize_url, token_url, refresh_url, scopes}`` for the
    first OAuth2 scheme, or ``None`` when no scheme declares OAuth2.

    This is the flow info ``security_scheme_to_auth_type`` already computes but
    ``auth_schemes_by_type`` throws away (it keeps only the header/query wire
    details). The architect needs it to populate AuthConfig's ``grant_type`` and
    authorize/token/refresh URLs — otherwise a client_credentials API is
    mis-generated as authorization_code and the provider entry is left blank.

    ``prefer_client_credentials`` (set for OData/Dynamics) reorders precedence so
    the client_credentials grant wins when a scheme declares both it and
    authorization_code — Dataverse S2S has no interactive user.
    """
    precedence = _ODATA_OAUTH_FLOW_PRECEDENCE if prefer_client_credentials else _OAUTH_FLOW_PRECEDENCE
    for scheme in schemes or []:
        if scheme.scheme_type != AuthSchemeType.OAUTH2:
            continue
        flows = scheme.oauth2_flows or {}
        for spec_key, flow_type in precedence:
            if spec_key not in flows:
                continue
            flow = flows[spec_key] or {}
            scopes = flow.get("scopes") or {}
            return {
                "flow_type": flow_type,
                "authorize_url": flow.get("authorizationUrl"),
                "token_url": flow.get("tokenUrl"),
                "refresh_url": flow.get("refreshUrl"),
                "scopes": list(scopes.keys())
                if isinstance(scopes, dict)
                else list(scopes or []),
            }
        # OAuth2 declared but with no recognised flow object — still signal that
        # OAuth2 is present so the architect doesn't silently lose the method.
        return {
            "flow_type": None,
            "authorize_url": None,
            "token_url": None,
            "refresh_url": None,
            "scopes": [],
        }
    return None


# Convenience function for pipeline integration
async def discover_openapi_spec(
    service_name: str,
    base_url: Optional[str] = None,
    metadata_spec_url: Optional[str] = None,
    html_content: Optional[str] = None,
) -> OpenAPIDiscoveryResult:
    """
    Discover OpenAPI spec for a service.
    
    Args:
        service_name: Service name
        base_url: Base API URL
        metadata_spec_url: Explicit spec URL from metadata
        html_content: HTML docs for link mining
        
    Returns:
        OpenAPIDiscoveryResult
    """
    discoverer = OpenAPIDiscoverer()
    try:
        return await discoverer.discover(
            service_name=service_name,
            base_url=base_url,
            metadata_spec_url=metadata_spec_url,
            html_content=html_content,
        )
    finally:
        await discoverer.close()
