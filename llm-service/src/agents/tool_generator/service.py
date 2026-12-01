#!/usr/bin/env python3
"""
Tool Generator HTTP Service - V2 Agentic Pipeline Only

This service provides HTTP endpoints for generating MCP connectors using
the Pure Agentic Pipeline approach (spec-first with Jinja2 templates).

Features:
- Spec-first generation (no direct LLM code generation)
- Researcher Agent → MockProfile
- Architect Agent → ConnectorSpec  
- Builder → Jinja2 templates → Code
- QA Agent → Validation with chaos testing
- Auto-deployment to Docker

VERSION: 3.0.0 - Agentic Pipeline Only
"""

import os
import sys
import logging
import json
import re
import httpx
from typing import Dict, Any, Optional, List
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
import uvicorn
import asyncio

# Add parent directory to path to import from agents
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '../../..'))

# Add mcp-connectors path for schemas and generators
# In Docker: /app/shared/mcp-connectors
# In local dev: relative path
if os.path.exists('/app/shared/mcp-connectors'):
    MCP_CONNECTORS_PATH = '/app/shared/mcp-connectors'
else:
    MCP_CONNECTORS_PATH = os.path.join(os.path.dirname(__file__), '../../../../shared/mcp-connectors')
sys.path.insert(0, MCP_CONNECTORS_PATH)

from src.utils.telemetry import (
    init_tracer, instrument_fastapi, instrument_requests,
    setup_logging, bind_log_context, reset_log_context, ids_from_carrier
)
from src.utils.ratelimit import get_limiter
from src.utils import spec_limits
# S2S auth gate shared with /v1/deploy and /v1/generate (header X-Internal-Secret
# vs env INTERNAL_SERVICE_SECRET; no-op when unset, enforced when set). Imported from
# the LLM-free deployment routes module so delete_connector — which holds docker.sock
# and shutil.rmtree's the shared registry — is gated by the SAME authoritative control.
from .deployment.routes import require_internal_secret
from .deployment.container_names import teardown_name_patterns, teardown_names_for_versions
from .deployment.service import connector_catalog_is_shared

# Setup trace-aware logging FIRST
SERVICE_NAME = os.getenv("OTEL_SERVICE_NAME", "tool-generator")
setup_logging(SERVICE_NAME)
logger = logging.getLogger("tool-generator-service")

logger.info(f"MCP Connectors path: {MCP_CONNECTORS_PATH}")

# Initialize OpenTelemetry tracer
tracer = init_tracer("tool-generator", "3.0.0")
instrument_requests()

# ============================================================================
# FASTAPI APP
# ============================================================================

app = FastAPI(
    title="Tool Generator Service",
    description="Agentic MCP connector generation using spec-first approach",
    version="3.0.0"
)

# No CORS: browsers reach this service only through the api-gateway's
# /api/v1/tool-generator proxy (ToolGeneratorProxy), which checks the caller's
# workspace role and stamps the X-Workspace-ID below. Allowing a browser origin
# would let a user send any workspace id and have the egress log name it.

# Holds the caller's X-Workspace-ID for the request, so every egress record
# names its workspace (src/egress/scope.py).
from src.egress.scope import WorkspaceScopeMiddleware  # noqa: E402
app.add_middleware(WorkspaceScopeMiddleware)

# Instrument FastAPI with OpenTelemetry
instrument_fastapi(app)

# Prometheus metrics endpoint (/prometheus) — scraped by an OTel Collector → your backend. F-Obs-2.
from src.utils.metrics import mount_metrics  # noqa: E402
mount_metrics(app)

# ============================================================================
# Phase 5: Safety controls (rate limiting + request size + concurrency)
# ============================================================================

def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name, "") or "").strip()
    if raw == "":
        return default
    try:
        return int(raw)
    except Exception:
        return default

TG_MAX_REQUEST_BYTES = _env_int("RSYNC_LLM_MAX_REQUEST_BYTES", 200_000)
TG_MAX_CONCURRENCY = _env_int("RSYNC_LLM_MAX_CONCURRENCY", 4)
RL_IP_PER_MIN = _env_int("RSYNC_LLM_RL_IP_PER_MIN", 60)
RL_USER_PER_MIN = _env_int("RSYNC_LLM_RL_USER_PER_MIN", 120)

_limiter = get_limiter()
_semaphore = asyncio.Semaphore(max(1, TG_MAX_CONCURRENCY))

# Per-route request-body ceilings. Paths not listed use TG_MAX_REQUEST_BYTES.
# The GUI's discovery flow posts the pasted/uploaded spec to these two routes.
_SPEC_ROUTE_SUFFIXES = ("/v1/generate", "/v1/discover")
# A spec rides inside a JSON string, where escaping can double it (every quote
# and newline gains a backslash), next to a few small fields. The spec itself is
# held to its format's limit — spec_limits.JSON_SPEC_MAX_BYTES for JSON,
# SPEC_MAX_BYTES for YAML — with its size in the refusal, where it is parsed;
# this ceiling only stops a body no spec within the larger limit could make.
_SPEC_BODY_OVERHEAD_BYTES = 64 * 1024


def _is_spec_route(path: str) -> bool:
    """Matched on suffix because the api-gateway proxies these under a prefix
    (e.g. ``/api/v1/tool-generator/v1/generate``) while a direct/dev call hits
    ``/v1/generate``. Both must get the spec ceiling."""
    return path.endswith(_SPEC_ROUTE_SUFFIXES)


def _route_body_limit(path: str) -> int:
    """Body-size ceiling for a request path — higher for spec-bearing routes."""
    if _is_spec_route(path):
        return 2 * spec_limits.ANY_SPEC_MAX_BYTES + _SPEC_BODY_OVERHEAD_BYTES
    return TG_MAX_REQUEST_BYTES


def _too_large_response(path: str) -> JSONResponse:
    """The 413 for a body over its route's ceiling. On a spec route it says so in
    words the GUI shows as they are (``error`` for the gateway, ``detail`` for a
    direct FastAPI client)."""
    if _is_spec_route(path):
        msg = spec_limits.too_large_message(None)
        return JSONResponse(
            status_code=413,
            content={"error": msg, "detail": msg, "code": spec_limits.SpecTooLargeError.code},
        )
    return JSONResponse(status_code=413, content={"error": "request_too_large"})

def _client_ip(req: Request) -> str:
    xff = (req.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if xff:
        return xff
    return (req.client.host if req.client else "unknown") or "unknown"

def _user_key(req: Request) -> Optional[str]:
    for h in ("x-rsync-user-id", "x-user-id", "x-userid", "x-forwarded-user"):
        v = (req.headers.get(h) or "").strip()
        if v:
            return v
    return None

@app.middleware("http")
async def safety_middleware(request: Request, call_next):
    if request.url.path == "/health":
        return await call_next(request)

    async with _semaphore:
        body = None
        if request.method in ("POST", "PUT", "PATCH"):
            limit = _route_body_limit(request.url.path)
            # Reject on the declared Content-Length BEFORE buffering the body, so
            # an oversize request never fully materializes in memory. (A missing
            # or lying header falls through to the post-read length check below.)
            declared = request.headers.get("content-length")
            if declared is not None:
                try:
                    if int(declared) > limit:
                        return _too_large_response(request.url.path)
                except ValueError:
                    pass
            body = await request.body()
            if body is not None and len(body) > limit:
                return _too_large_response(request.url.path)

        # Bind pipeline/execution ids so all logs for this request correlate by pipeline in your log backend.
        pid, eid = ids_from_carrier(request.headers, body)
        ctx_tokens = bind_log_context(pid, eid) if (pid or eid) else None

        ip = _client_ip(request)
        user = _user_key(request)

        try:
            try:
                ok, retry = await _limiter.hit(f"rl:toolgen:ip:{ip}", RL_IP_PER_MIN, 60)
                if not ok:
                    return JSONResponse(status_code=429, content={"error": "rate_limited", "scope": "ip"}, headers={"Retry-After": str(retry)})
                if user:
                    ok, retry = await _limiter.hit(f"rl:toolgen:user:{user}", RL_USER_PER_MIN, 60)
                    if not ok:
                        return JSONResponse(status_code=429, content={"error": "rate_limited", "scope": "user"}, headers={"Retry-After": str(retry)})
            except Exception as e:
                logger.warning(f"⚠️  Rate limiter error (fail-open): {e}")

            return await call_next(request)
        finally:
            if ctx_tokens is not None:
                reset_log_context(ctx_tokens)

# Get tools directory (where generated connectors are written).
# New layout prefers /public (UI-visible connectors) while keeping shared libs (oauth, schemas, base_connector.py)
# at the root /app/shared/mcp-connectors.
_local_base = os.path.join(os.path.dirname(__file__), "../../../../shared/mcp-connectors")
_default_tools_dir = _local_base
if os.path.isdir("/app/shared/mcp-connectors/public"):
    _default_tools_dir = "/app/shared/mcp-connectors/public"
elif os.path.isdir(os.path.join(_local_base, "public")):
    _default_tools_dir = os.path.join(_local_base, "public")

TOOLS_DIR = os.getenv("TOOLS_DIR", _default_tools_dir)


# ============================================================================
# REQUEST/RESPONSE MODELS
# ============================================================================

class ValidateRequest(BaseModel):
    """Request to validate a connector name before generation"""
    connector_name: str


class ValidateResponse(BaseModel):
    """Response from connector name validation"""
    valid: bool
    connector_name: str
    normalized_name: str
    is_known_api: bool = False
    has_documentation: bool = False
    correct_name: Optional[str] = None
    similar_connectors: List[str] = []
    suggestions: List[str] = []
    confidence: float = 1.0
    category: Optional[str] = None
    warning: Optional[str] = None
    can_generate: bool = True
    # Non-blocking advisory: EXISTING connectors that are near-duplicates of the
    # requested NEW id (same vendor root like `stripe-demo` beside `stripe`, or an
    # identical display name under a different id). Purely informational — does NOT
    # gate can_generate. Kept separate from `warning`/`similar_connectors` so it
    # never trips the frontend's `/already exists/i` force-regenerate detection and
    # doesn't overload `similar_connectors` (which means "similar known-API names").
    near_duplicate_connectors: List[str] = []


"""
NOTE: Legacy /generate-legacy endpoint and its request/response models were removed.
All connector generation is handled by the agentic pipeline routes registered from
`agents/integration.py` under the `/v1/*` prefix.
"""


class ListConnectorsResponse(BaseModel):
    """Response listing available connectors"""
    connectors: List[Dict[str, Any]]
    total: int

class OAuthProviderSummary(BaseModel):
    id: str
    name: str
    category: Optional[str] = None
    logo: Optional[str] = None
    requires_subdomain: bool = False


class OAuthAuthorizeUrlRequest(BaseModel):
    provider: str = Field(..., description="OAuth provider id (e.g., 'pipedrive', 'hubspot')")
    redirect_uri: str = Field(..., description="OAuth redirect/callback URI")
    state: str = Field(..., description="Opaque CSRF state")
    subdomain: Optional[str] = Field(None, description="Required for some providers (zendesk/shopify/etc.)")
    use_pkce: bool = Field(False, description="If true, return PKCE challenge parameters")


class OAuthAuthorizeUrlResponse(BaseModel):
    success: bool
    provider: str
    authorize_url: str
    pkce: Optional[Dict[str, str]] = None


class OAuthExchangeCodeRequest(BaseModel):
    provider: str = Field(..., description="OAuth provider id")
    code: str = Field(..., description="Authorization code")
    redirect_uri: str = Field(..., description="Redirect URI used in the authorize step")
    connection_id: str = Field(..., description="Connection id under which to store the token")
    subdomain: Optional[str] = Field(None, description="Required for some providers")
    code_verifier: Optional[str] = Field(None, description="PKCE code_verifier (if used)")


class OAuthExchangeCodeResponse(BaseModel):
    success: bool
    provider: str
    connection_id: str
    stored: bool = False
    expires_in: Optional[int] = None
    has_refresh_token: bool = False
    token_type: Optional[str] = None


# ============================================================================
# UTILITY FUNCTIONS
# ============================================================================

def _sanitize_connector_name(name: str) -> tuple:
    """
    Sanitize connector name for use as Python identifier and file path.
    
    Returns: (safe_name, class_name)
    """
    # Remove leading/trailing whitespace
    name = name.strip()
    
    # Convert to lowercase for file names
    safe_name = name.lower()
    
    # Replace spaces and hyphens with underscores
    safe_name = safe_name.replace(' ', '_').replace('-', '_')
    
    # Remove any characters that aren't alphanumeric or underscore
    safe_name = ''.join(c for c in safe_name if c.isalnum() or c == '_')
    
    # Ensure it doesn't start with a number
    if safe_name and safe_name[0].isdigit():
        safe_name = 'connector_' + safe_name
    
    # Generate class name (PascalCase)
    class_name = ''.join(word.capitalize() for word in safe_name.split('_'))
    
    return safe_name, class_name


_RE_NON_ID = re.compile(r"[^a-z0-9-]+")


def _canonicalize_connector_id(raw: str) -> str:
    """
    Canonical connector id (kebab-case).

    This should match the runtime id used across the platform:
    - metadata.json `id`
    - metadata.json `connector_type`
    - MCP tool prefix (e.g., aws-s3_export)
    """
    s = (raw or "").strip().lower()
    s = s.replace(" ", "-").replace("_", "-")
    s = _RE_NON_ID.sub("", s)
    while "--" in s:
        s = s.replace("--", "-")
    s = s.strip("-")
    if s == "s3":
        return "aws-s3"
    if s == "postgres":
        return "postgresql"
    return s


def _tools_base_path() -> Path:
    """
    Normalize TOOLS_DIR into the MCP connectors *base* folder.

    - If TOOLS_DIR points at .../public or .../internal, treat its parent as the base.
    - Otherwise, treat TOOLS_DIR as the base.
    """
    p = Path(TOOLS_DIR)
    if p.name in ("public", "internal"):
        return p.parent
    return p


def _connector_search_roots(include_internal: bool) -> List[tuple[Path, bool]]:
    """
    Return (root_path, implied_internal) roots to scan for connectors.
    """
    base = _tools_base_path()
    roots: List[tuple[Path, bool]] = []

    public_root = base / "public" if (base / "public").is_dir() else base
    roots.append((public_root, False))

    if include_internal:
        internal_root = base / "internal"
        if internal_root.is_dir():
            roots.append((internal_root, True))

    return roots


def _read_json_file(path: Path) -> Optional[Dict[str, Any]]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _iter_connector_entries(include_internal: bool) -> List[Dict[str, Any]]:
    """
    Enumerate connector entries under the new nested layout.

    Supports:
    - <base>/public/<category>/<id>/metadata.json
    - <base>/internal/<id>/metadata.json
    - Versions-only layout: <connector>/latest.json + <connector>/versions/<v>/metadata.json

    Returns a list of dicts:
      { "connector_dir": Path, "asset_dir": Path, "metadata": dict, "internal": bool }
    """
    entries: List[Dict[str, Any]] = []

    for root, implied_internal in _connector_search_roots(include_internal):
        if not root.exists():
            continue

        # Track which connector dirs have a non-versioned metadata.json.
        root_meta_dirs: set[Path] = set()

        for meta_path in root.rglob("metadata.json"):
            if "versions" in meta_path.parts:
                continue
            data = _read_json_file(meta_path)
            if not isinstance(data, dict):
                continue
            connector_dir = meta_path.parent
            root_meta_dirs.add(connector_dir)
            internal_flag = bool(data.get("internal")) or implied_internal
            entries.append(
                {
                    "connector_dir": connector_dir,
                    "asset_dir": connector_dir,
                    "metadata": data,
                    "internal": internal_flag,
                }
            )

        # Versions-only fallback: latest.json at connector root, versioned metadata in versions/<v>/metadata.json
        for latest_path in root.rglob("latest.json"):
            if "versions" in latest_path.parts:
                continue
            connector_dir = latest_path.parent
            if connector_dir in root_meta_dirs:
                continue
            latest = _read_json_file(latest_path)
            if not isinstance(latest, dict):
                continue
            current_version = (latest.get("current_version") or latest.get("latest") or "").strip()
            if not current_version:
                continue
            if not str(current_version).startswith("v"):
                current_version = f"v{current_version}"
            version_dir = connector_dir / "versions" / str(current_version)
            meta_path = version_dir / "metadata.json"
            data = _read_json_file(meta_path)
            if not isinstance(data, dict):
                continue
            internal_flag = bool(data.get("internal")) or implied_internal
            entries.append(
                {
                    "connector_dir": connector_dir,
                    "asset_dir": version_dir,
                    "metadata": data,
                    "internal": internal_flag,
                }
            )

    return entries


def _build_connector_index(include_internal: bool) -> Dict[str, Dict[str, Any]]:
    """
    Build a canonical-id -> entry index for fast lookup.
    """
    idx: Dict[str, Dict[str, Any]] = {}

    for entry in _iter_connector_entries(include_internal=include_internal):
        meta = entry.get("metadata") or {}
        if not isinstance(meta, dict):
            continue

        connector_dir: Path = entry["connector_dir"]
        dir_name = connector_dir.name

        candidates: List[str] = []
        for k in ("id", "connector_type", "name", "display_name"):
            v = meta.get(k)
            if isinstance(v, str) and v.strip():
                candidates.append(v)
        aliases = meta.get("aliases") or []
        if isinstance(aliases, list):
            candidates.extend([a for a in aliases if isinstance(a, str)])

        # Always include on-disk dir name variants as last resort.
        candidates.extend([dir_name, dir_name.replace("_", "-"), dir_name.replace("-", "_")])

        for c in candidates:
            key = _canonicalize_connector_id(c)
            if key and key not in idx:
                idx[key] = entry

    return idx


def _find_near_duplicate_connectors(
    canonical_id: str,
    requested_name: str,
    *,
    include_internal: bool = True,
) -> List[str]:
    """Advisory (non-blocking): find EXISTING connectors that are near-duplicates of a
    NEW connector id ``canonical_id``.

    Two signals, either of which flags a near-duplicate:
      - **shared vendor root** with a separator, e.g. ``stripe-demo`` beside ``stripe``
        (``canonical_id.startswith(eid + "-") or eid.startswith(canonical_id + "-")``).
        The trailing ``-`` is required so ``stripe`` does NOT match ``stripergram``.
      - **identical display name** (case-insensitive) under a different id.

    Never returns an exact id match — that is the ``already_exists`` path. Iterates
    ``_iter_connector_entries`` (one entry per on-disk connector) and dedupes by
    connector dir defensively. Returns human labels like ``"Stripe (stripe)"``.

    Purpose: surface that spinning up a new name (to skip force-regenerate) creates a
    SEPARATE connector, so the shared registry doesn't silently fragment.
    """
    if not canonical_id:
        return []

    req_disp = (requested_name or "").strip().lower()
    seen_dirs: set = set()
    out: List[str] = []

    for entry in _iter_connector_entries(include_internal=include_internal):
        cdir = entry.get("connector_dir")
        if cdir in seen_dirs:
            continue
        seen_dirs.add(cdir)

        meta = entry.get("metadata") or {}
        if not isinstance(meta, dict):
            continue

        eid = _canonicalize_connector_id(
            meta.get("id")
            or meta.get("connector_type")
            or meta.get("name")
            or (cdir.name if cdir is not None else "")
        )
        if not eid or eid == canonical_id:
            continue

        edisp = meta.get("display_name") or meta.get("name") or eid
        shared_root = canonical_id.startswith(f"{eid}-") or eid.startswith(f"{canonical_id}-")
        same_display = (
            isinstance(edisp, str) and req_disp != "" and edisp.strip().lower() == req_disp
        )
        if shared_root or same_display:
            label = f"{edisp} ({eid})"
            if label not in out:
                out.append(label)

    return out


def _resolve_connector_dir(connector_name: str, include_internal: bool = True) -> tuple[Path, str, Dict[str, Any]]:
    """
    Resolve the on-disk connector directory for a user-provided identifier.

    Returns: (connector_dir, canonical_id, entry)
    """
    canonical_id = _canonicalize_connector_id(connector_name)
    if not canonical_id:
        raise HTTPException(400, "Connector name cannot be empty")

    idx = _build_connector_index(include_internal=include_internal)
    entry = idx.get(canonical_id)
    if entry is None:
        # Best-effort: also try legacy underscore variant.
        entry = idx.get(_canonicalize_connector_id(canonical_id.replace("-", "_")))
    if entry is None:
        raise HTTPException(404, f"Connector '{connector_name}' not found")

    connector_dir: Path = entry["connector_dir"]
    return connector_dir, canonical_id, entry


# ============================================================================
# DISCOVERY SESSION ENDPOINTS (Phase 0a)
# Routes live in discovery_routes.py so they're independently testable
# without dragging in the full production import chain.
# ============================================================================

try:
    # In Docker/production the working dir is not the tool_generator package,
    # so add it to sys.path before importing the lightweight router module.
    _tg_dir = os.path.dirname(os.path.abspath(__file__))
    if _tg_dir not in sys.path:
        sys.path.insert(0, _tg_dir)
    from discovery_routes import router as _discovery_router  # noqa: E402
    app.include_router(_discovery_router)
    logger.info("✅ Discovery routes mounted (/v1/discover, /v1/vendors)")
except Exception as e:  # pragma: no cover
    logger.warning(f"⚠️  Discovery routes unavailable: {e}")


# ============================================================================
# HEALTH ENDPOINT
# ============================================================================

@app.get("/health")
async def health_check():
    """Health check endpoint"""
    return {
        "status": "healthy",
        "service": "tool-generator",
        "version": "3.0.0",
        "approach": "agentic-pipeline",
        "agentic_routes": AGENTIC_ROUTES_AVAILABLE,
        # What the api-gateway's generation core probes before it admits a run
        # (connector_generations.go probeGenerator): this service fetches a spec
        # or docs page by URL, and saves where every service reads the catalog.
        "generate_from_url": True,
        "catalog_shared": connector_catalog_is_shared(),
    }


# ============================================================================
# VALIDATION ENDPOINT
# ============================================================================

# Known APIs/services for validation and autocorrect
KNOWN_APIS = {
    # Databases
    "postgresql": {"category": "relational_db", "aliases": ["postgres", "pg"]},
    "mysql": {"category": "relational_db", "aliases": ["mariadb"]},
    "oracle": {"category": "relational_db", "aliases": ["oracle-db", "oracle database", "oracledb"]},
    "mongodb": {"category": "document_db", "aliases": ["mongo"]},
    "redis": {"category": "key_value_db", "aliases": []},
    "elasticsearch": {"category": "search_db", "aliases": ["elastic", "es"]},
    "cassandra": {"category": "wide_column_db", "aliases": []},
    "dynamodb": {"category": "key_value_db", "aliases": ["dynamo"]},
    "neo4j": {"category": "graph_db", "aliases": []},
    "influxdb": {"category": "time_series_db", "aliases": ["influx"]},
    "clickhouse": {"category": "relational_db", "aliases": []},
    "snowflake": {"category": "relational_db", "aliases": []},
    "bigquery": {"category": "relational_db", "aliases": ["bq", "google bigquery"]},
    # Streaming
    "kafka": {"category": "streaming", "aliases": []},
    "debezium": {"category": "cdc", "aliases": []},
    "rabbitmq": {"category": "messaging", "aliases": ["rabbit"]},
    # APIs/SaaS
    "stripe": {"category": "api_saas", "aliases": []},
    "shopify": {"category": "api_saas", "aliases": []},
    "salesforce": {"category": "crm", "aliases": ["sfdc"]},
    "hubspot": {"category": "crm", "aliases": []},
    "zendesk": {"category": "api_saas", "aliases": []},
    "slack": {"category": "api_saas", "aliases": []},
    "twilio": {"category": "api_saas", "aliases": []},
    "sendgrid": {"category": "api_saas", "aliases": []},
    "mailchimp": {"category": "api_saas", "aliases": []},
    "github": {"category": "api_saas", "aliases": ["gh"]},
    "gitlab": {"category": "api_saas", "aliases": []},
    "jira": {"category": "api_saas", "aliases": []},
    "notion": {"category": "api_saas", "aliases": []},
    "airtable": {"category": "api_saas", "aliases": []},
    "freshdesk": {"category": "api_saas", "aliases": []},
    "intercom": {"category": "api_saas", "aliases": []},
    "pipedrive": {"category": "crm", "aliases": []},
    # Google Services
    "google-sheets": {"category": "api_saas", "aliases": ["google sheets", "gsheets", "sheets"]},
    "google-drive": {"category": "cloud_storage", "aliases": ["google drive", "gdrive", "drive"]},
    "google-calendar": {"category": "api_saas", "aliases": ["google calendar", "gcalendar"]},
    "gmail": {"category": "api_saas", "aliases": ["google mail"]},
    # Storage
    "s3": {"category": "cloud_storage", "aliases": ["aws-s3", "amazon-s3", "aws s3", "aws_s3", "amazon s3"]},
    "gcs": {"category": "cloud_storage", "aliases": ["google-cloud-storage", "google cloud storage", "google_cloud_storage"]},
    "azure-blob": {"category": "cloud_storage", "aliases": ["blob", "azure blob", "azure_blob", "azure blob storage"]},
    "minio": {"category": "object_storage", "aliases": []},
}


def _levenshtein_distance(s1: str, s2: str) -> int:
    """Calculate Levenshtein distance between two strings"""
    if len(s1) < len(s2):
        return _levenshtein_distance(s2, s1)
    if len(s2) == 0:
        return len(s1)
    
    previous_row = range(len(s2) + 1)
    for i, c1 in enumerate(s1):
        current_row = [i + 1]
        for j, c2 in enumerate(s2):
            insertions = previous_row[j + 1] + 1
            deletions = current_row[j] + 1
            substitutions = previous_row[j] + (c1 != c2)
            current_row.append(min(insertions, deletions, substitutions))
        previous_row = current_row
    return previous_row[-1]


_RE_NON_ALNUM_PY = re.compile(r"[^a-z0-9]+")


def _norm_alnum(s: str) -> str:
    return _RE_NON_ALNUM_PY.sub("", (s or "").strip().lower())


def _safe_float(v: Any) -> Optional[float]:
    try:
        f = float(v)
        if f != f:  # NaN
            return None
        return f
    except Exception:
        return None


def _context7_local_match_score(query: str, library_id: str) -> float:
    """
    Backstop match scoring when context7-mcp doesn't return match_score (or is older).
    Uses only the returned library_id string (e.g. "/owner/repo[/version]").
    """
    q = _norm_alnum(query)
    if not q:
        return 0.0
    lid = (library_id or "").strip()
    if not lid:
        return 0.0
    parts = [p for p in lid.split("/") if p]
    owner = parts[0] if len(parts) >= 1 else ""
    repo = parts[1] if len(parts) >= 2 else ""
    candidates = [
        lid,
        owner,
        repo,
        f"{owner}/{repo}" if owner and repo else "",
        f"{owner}-{repo}" if owner and repo else "",
    ]
    best = 0.0
    for c in candidates:
        cn = _norm_alnum(c)
        if not cn:
            continue
        # Avoid over-confident substring matches for very short queries.
        if len(q) >= 4 and q in cn:
            best = max(best, 0.95)
            continue
        d = _levenshtein_distance(q, cn)
        denom = max(len(q), len(cn))
        if denom <= 0:
            continue
        best = max(best, max(0.0, min(1.0, 1.0 - (d / float(denom)))))
    return best


def _find_similar_apis(name: str, threshold: int = 2) -> List[dict]:
    """Find similar known APIs using fuzzy matching"""
    name_lower = name.lower().strip()
    # Normalize for comparison: remove separators (spaces, hyphens, underscores)
    name_normalized = name_lower.replace(" ", "").replace("-", "").replace("_", "")
    similar = []
    
    for api_name, api_info in KNOWN_APIS.items():
        api_normalized = api_name.replace("-", "").replace("_", "")
        
        # Exact match on canonical name
        if api_name == name_lower:
            return [{"name": api_name, "distance": 0, "category": api_info["category"], "exact_match": True, "via_alias": False}]
        
        # Exact match on alias - return the input name as valid, not the canonical name
        if name_lower in api_info.get("aliases", []):
            return [{"name": api_name, "distance": 0, "category": api_info["category"], "exact_match": True, "via_alias": True, "input_name": name_lower}]
        
        # Fuzzy match on canonical name (compare normalized versions)
        distance = _levenshtein_distance(name_normalized, api_normalized)
        if distance <= threshold:
            similar.append({"name": api_name, "distance": distance, "category": api_info["category"], "exact_match": False, "via_alias": False})
        
        # Fuzzy match on aliases (compare normalized versions)
        for alias in api_info.get("aliases", []):
            alias_normalized = alias.replace(" ", "").replace("-", "").replace("_", "")
            alias_distance = _levenshtein_distance(name_normalized, alias_normalized)
            if alias_distance <= threshold:
                similar.append({"name": api_name, "distance": alias_distance, "category": api_info["category"], "exact_match": False, "via_alias": True})
    
    # Sort by distance (best match first)
    similar.sort(key=lambda x: x["distance"])
    return similar[:3]  # Return top 3 matches


@app.post("/v1/validate", response_model=ValidateResponse)
async def validate_connector_name(request: ValidateRequest):
    """
    Validate a connector name before generation.
    
    Checks:
    - Name format validity
    - Spell-check against known APIs
    - If connector already exists
    - Similar connector suggestions
    - Context7 documentation availability
    """
    connector_name = request.connector_name.strip()
    
    if not connector_name:
        raise HTTPException(400, "Connector name cannot be empty")
    
    safe_name, class_name = _sanitize_connector_name(connector_name)
    name_lower = connector_name.lower()
    canonical_id = _canonicalize_connector_id(connector_name)
    
    # Check if already exists
    existing = _build_connector_index(include_internal=True)
    already_exists = canonical_id in existing
    
    # Detect if it looks like a test/invalid name
    test_patterns = ['test', 'asdf', 'qwer', 'foo', 'bar', 'xxx', '123']
    is_test = any(p in name_lower for p in test_patterns)
    
    # For test values, skip similarity check and return early
    if is_test:
        response = ValidateResponse(
            valid=False,
            connector_name=connector_name,
            normalized_name=safe_name,
            is_known_api=False,
            has_documentation=False,
            correct_name=None,
            similar_connectors=[],
            suggestions=[],
            confidence=0.0,
            category=None,
            can_generate=False,
            warning="This appears to be a test value. Please use a real API/service name."
        )
        return response
    
    # Find similar/matching known APIs (spell-check)
    similar_apis = _find_similar_apis(name_lower)
    
    # Determine if it's a known API (exact match - either canonical name or alias)
    is_known = len(similar_apis) > 0 and similar_apis[0]["distance"] == 0
    is_exact_alias = is_known and similar_apis[0].get("via_alias", False)
    is_exact_canonical = is_known and similar_apis[0].get("exact_match", False) and not is_exact_alias
    
    # Check for typo (close but not exact match)
    has_typo = len(similar_apis) > 0 and 0 < similar_apis[0]["distance"] <= 2
    
    # Check Context7 for documentation (improves confidence for unknown APIs).
    #
    # IMPORTANT: Context7 search can return *some* result even for nonsense queries.
    # We therefore require a minimum match score (computed by context7-mcp) before
    # treating it as authoritative documentation for this specific connector_name.
    has_context7_docs = False
    context7_library_id = None
    context7_match_score: Optional[float] = None
    if not is_known:
        try:
            # Quick check if Context7 has docs for this API
            context7_url = os.getenv("CONTEXT7_MCP_URL", "http://context7-mcp:8080")
            # Default: strict match threshold for validation UI (avoid false positives).
            min_score = _safe_float(os.getenv("CONTEXT7_VALIDATE_MIN_SCORE", "0.90")) or 0.90
            async with httpx.AsyncClient(timeout=3.0) as client:
                # Try to resolve library ID
                payload = {"library_name": connector_name, "min_score": min_score}
                resolve_response = await client.post(
                    f"{context7_url}/resolve",
                    # Context7 MCP expects snake_case
                    json=payload
                )
                # Backward-compat: older context7-mcp builds won't accept min_score (422).
                if resolve_response.status_code == 422:
                    resolve_response = await client.post(
                        f"{context7_url}/resolve",
                        json={"library_name": connector_name},
                    )
                if resolve_response.status_code == 200:
                    data = resolve_response.json()
                    # Our Context7 MCP returns a single library_id (not a list)
                    if data.get("success") is True and data.get("library_id"):
                        library_id = data.get("library_id")
                        # Prefer server-provided score; otherwise compute a local backstop.
                        context7_match_score = _safe_float(data.get("match_score"))
                        if context7_match_score is None:
                            context7_match_score = _context7_local_match_score(connector_name, str(library_id))

                        # Enforce min_score client-side as well (defense in depth).
                        if context7_match_score is not None and context7_match_score >= min_score:
                            has_context7_docs = True
                            context7_library_id = library_id
                            logger.info(
                                f"✅ Context7 accepted docs for '{connector_name}' → {context7_library_id} "
                                f"(match_score={context7_match_score:.2f}, min_score={min_score:.2f})"
                            )
                        else:
                            logger.info(
                                f"ℹ️ Context7 resolve low-match for '{connector_name}' → {library_id} "
                                f"(match_score={context7_match_score if context7_match_score is not None else 'n/a'}, "
                                f"min_score={min_score:.2f})"
                            )
        except Exception as e:
            logger.debug(f"Context7 check failed for '{connector_name}': {e}")
            # Not an error - Context7 may be unavailable or library not found
            pass
    
    # Build response based on match type
    correct_name = None
    similar_list = []
    suggestions_list = []
    
    if is_exact_alias:
        # User entered a valid alias like "aws s3" - accept as valid, no suggestions
        # Use the input name they provided, not the canonical name
        detected_category = similar_apis[0]["category"]
    elif is_exact_canonical:
        # User entered canonical name - accept as valid, no suggestions
        detected_category = similar_apis[0]["category"]
    elif has_typo:
        # User has a typo - suggest the canonical name
        correct_name = similar_apis[0]["name"]
        detected_category = similar_apis[0]["category"]
        similar_list = [api["name"] for api in similar_apis if api["name"] != name_lower and api["name"] != safe_name]
        suggestions_list = [api["name"] for api in similar_apis]
    else:
        # Unknown or no close match
        detected_category = similar_apis[0]["category"] if similar_apis else None
        similar_list = [api["name"] for api in similar_apis if api["name"] != name_lower and api["name"] != safe_name]
        suggestions_list = [api["name"] for api in similar_apis]
    
    # Calculate confidence based on multiple signals.
    # IMPORTANT: Context7 docs should increase confidence even when the user has a small typo,
    # otherwise we show misleading "docs available" without suggesting the correct canonical id.
    if is_known:
        confidence = 1.0
        has_documentation = True
    elif has_context7_docs:
        # Context7 has docs and passed strict match threshold.
        # Prefer the match_score from context7-mcp (0..1) if available.
        ms = context7_match_score
        if ms is None:
            confidence = 0.9 if has_typo else 0.95
        else:
            # Clamp + avoid "perfect" when it's not a hardcoded known API.
            confidence = max(0.0, min(0.99, ms))
        has_documentation = True
    elif has_typo:
        confidence = 0.8
        has_documentation = False
    else:
        # Unknown and no Context7 docs - lower confidence
        confidence = 0.5
        has_documentation = False
    
    response = ValidateResponse(
        valid=not is_test,
        connector_name=connector_name,
        normalized_name=safe_name,
        is_known_api=is_known or has_context7_docs,
        has_documentation=has_documentation,
        correct_name=correct_name,
        similar_connectors=similar_list,
        suggestions=suggestions_list,
        confidence=confidence,
        category=detected_category,
        can_generate=not is_test
    )
    
    if already_exists:
        response.warning = (
            f"Connector '{canonical_id}' already exists. Regenerate it to save a new "
            "version, or overwrite its current version in place."
        )
        response.can_generate = False
    elif has_typo:
        response.warning = f"Did you mean '{correct_name}'? Click to use the correct name."
    elif is_exact_alias:
        # User entered a valid alias - no warning needed, it's recognized
        pass
    elif not is_known and not has_context7_docs:
        # Not in our list and not in Context7 - warn that URL is recommended
        response.warning = "We couldn't find docs in Knowledge Base. Providing a URL ensures better accuracy."

    # Non-blocking near-duplicate advisory. Only meaningful for a NEW id — when the
    # id already exists the `already_exists` branch above already tells the whole
    # story, so skip it there to avoid a redundant notice.
    if not already_exists:
        response.near_duplicate_connectors = _find_near_duplicate_connectors(
            canonical_id, connector_name, include_internal=True
        )

    return response


#
# NOTE: Legacy /generate-legacy endpoint removed.
# Generation is served by routes registered from `agents/integration.py` under /v1/*.
#


# ============================================================================
# CONNECTOR MANAGEMENT ENDPOINTS
# ============================================================================

# Short-TTL cache for the connector catalog. Scanning + parsing every connector's
# metadata.json costs ~2-5s once large connectors (github-rest's 207 resources,
# github-graphql's 306 ops) are present. The planner polls this endpoint with a
# tight timeout on every plan, so an uncached call wedged plan generation. The
# catalog only changes when a connector is (re)generated -> a 60s cache is safe.
_CONNECTORS_CATALOG_CACHE: Dict[str, Any] = {"ts": 0.0, "resp": None}
_CONNECTORS_CATALOG_TTL = 60.0


@app.get("/v1/connectors", response_model=ListConnectorsResponse)
async def list_connectors():
    """List all generated connectors"""
    import time as _time
    _now = _time.monotonic()
    _cached = _CONNECTORS_CATALOG_CACHE.get("resp")
    if _cached is not None and _now - _CONNECTORS_CATALOG_CACHE["ts"] < _CONNECTORS_CATALOG_TTL:
        return _cached

    connectors: List[Dict[str, Any]] = []

    for entry in _iter_connector_entries(include_internal=False):
        meta = entry.get("metadata") or {}
        if not isinstance(meta, dict):
            continue

        connector_dir: Path = entry["connector_dir"]
        asset_dir: Path = entry["asset_dir"]

        canonical_id = _canonicalize_connector_id(
            str(meta.get("id") or meta.get("connector_type") or connector_dir.name)
        )

        connector_file_candidates = [
            connector_dir / "connector.py",
            asset_dir / "connector.py",
        ]
        has_connector = any(p.exists() for p in connector_file_candidates)

        if not has_connector:
            continue

        connectors.append(
            {
                "name": canonical_id,
                "path": str(connector_dir),
                "has_metadata": True,
                "display_name": meta.get("display_name") or meta.get("name") or canonical_id,
                "category": meta.get("category") or "unknown",
                "version": meta.get("version") or "1.0.0",
                "description": meta.get("description") or "",
            }
        )
    
    resp = ListConnectorsResponse(
        connectors=connectors,
        total=len(connectors)
    )
    _CONNECTORS_CATALOG_CACHE["ts"] = _now
    _CONNECTORS_CATALOG_CACHE["resp"] = resp
    return resp


@app.get("/connectors/{connector_name}")
async def get_connector_details(connector_name: str):
    """Get details for a specific connector"""
    connector_dir, canonical_id, entry = _resolve_connector_dir(connector_name, include_internal=True)
    asset_dir: Path = entry.get("asset_dir") or connector_dir
    connector_path = str(connector_dir)
    
    # Read metadata
    metadata = entry.get("metadata") or {}
    
    # Read connector code preview
    connector_file = str((connector_dir / "connector.py") if (connector_dir / "connector.py").exists() else (asset_dir / "connector.py"))
    code_preview = ""
    if os.path.exists(connector_file):
        try:
            with open(connector_file, 'r') as f:
                code_preview = f.read()[:1000] + "..."
        except Exception:
            pass
    
    return {
        "name": canonical_id,
        "dir_name": connector_dir.name,
        "path": connector_path,
        "metadata": metadata,
        "code_preview": code_preview,
        "files": os.listdir(connector_path) if os.path.exists(connector_path) else []
    }


# Hand-curated / internal / core connectors shipped + maintained in this repo and
# shared by ALL tenants on the globally-shared registry. delete_connector must NEVER
# stop/remove their containers or rmtree their dirs — even for an authenticated
# internal caller — since that would break every pipeline using them.
# Keep in lockstep with api-gateway connector_generator.go `protectedConnectorIDs`;
# every id must name a connector on disk (test_protected_connectors_exist_on_disk.py).
_PROTECTED_CORE_CONNECTORS = {
    "postgresql", "mysql", "oracle", "sqlserver", "mongodb",
    "bigquery", "redshift", "snowflake", "databricks", "clickhouse",
    "aws-s3", "gcs", "azure-blob",
    "stripe", "notion",
    "github-rest", "shopify-admin-graphql", "google-sheets",
    "kafka-mcp-sink", "debezium", "minio",
}


def _is_protected_core_connector(connector_id: str) -> bool:
    """True when connector_id resolves to a shipped hand-curated / internal / core
    connector that must never be deleted via the API. Canonicalizes first so aliases
    (s3 -> aws-s3, postgres -> postgresql) are covered."""
    return _canonicalize_connector_id(connector_id) in _PROTECTED_CORE_CONNECTORS


@app.delete("/v1/connectors/{connector_name}", dependencies=[Depends(require_internal_secret)])
async def delete_connector(connector_name: str):
    """Delete a connector and its Docker container"""
    connector_dir, canonical_id, entry = _resolve_connector_dir(connector_name, include_internal=True)

    # Refuse to delete a hand-curated / internal / core connector on the globally-shared
    # registry — even for an authenticated internal caller. These ids are shipped +
    # maintained in-repo and shared by ALL tenants; a stop/rm + rmtree here would break
    # every pipeline that uses them. Also honor a metadata `internal: true` flag so new
    # internal connectors are covered without touching this list.
    if _is_protected_core_connector(canonical_id) or bool((entry.get("metadata") or {}).get("internal")):
        raise HTTPException(
            status_code=403,
            detail=(
                f"Connector '{canonical_id}' is a protected core/internal connector "
                "and cannot be deleted via this API."
            ),
        )

    dir_name = connector_dir.name
    connector_path = str(connector_dir)

    try:
        # Step 1: Stop and remove the connector's containers — every version, on THIS
        # stack only, never another stack sharing the Docker host:
        # `<STACK_PREFIX>-<id>-vX-Y-Z-mcp` (kebab + legacy underscore id variants) and
        # the legacy stable names.
        versioned_prefixes, legacy_stable_candidates = teardown_name_patterns(dir_name, canonical_id)
        if (os.getenv("DEPLOYER_URL") or "").strip():
            not_removed = await _undeploy_through_the_deployer(connector_dir, dir_name, canonical_id)
        else:
            not_removed = _remove_with_the_docker_sdk(versioned_prefixes, legacy_stable_candidates)
        if not_removed:
            # Deleting the files under a container that is still running leaves it
            # serving a connector that no longer exists, and the delete reads as done.
            # Keep the files so a retry can finish the job.
            raise HTTPException(
                status_code=500,
                detail=(
                    f"Could not remove {len(not_removed)} container(s) of connector "
                    f"'{canonical_id}': {', '.join(not_removed)}. Its files were kept, "
                    "so the delete can be retried. See the tool-generator log."
                ),
            )

        # Step 2: Delete files
        import shutil
        shutil.rmtree(connector_path)
        logger.info(f"🗑️ Deleted connector files: {dir_name}")

        return {"success": True, "message": f"Connector '{canonical_id}' and its container deleted"}
    except HTTPException:
        raise
    except Exception:
        # The exception goes to this log only: a Docker or filesystem error can
        # name a host path or a daemon address, and the caller shows `detail`.
        logger.exception("Failed to delete connector")
        raise HTTPException(500, "Failed to delete connector. See the tool-generator log.")


_VERSION_DIR = re.compile(r"^v?\d+\.\d+\.\d+$")


async def _undeploy_through_the_deployer(connector_dir: Path, *connector_ids: str) -> List[str]:
    """connector-deployer mode (DEPLOYER_URL set): there is no Docker socket here and
    the deployer has no list call, so undeploy the name of every version on disk, one
    by one (undeploy is idempotent: a name with no container is a no-op). Returns the
    names the deployer could not remove."""
    from .deployment.docker_builder import ContainerRemovalError, DockerBuilder

    versions_dir = connector_dir / "versions"
    versions = sorted(
        p.name for p in versions_dir.iterdir() if p.is_dir() and _VERSION_DIR.match(p.name)
    ) if versions_dir.is_dir() else []
    builder = DockerBuilder()
    not_removed: List[str] = []
    for name in teardown_names_for_versions(versions, *connector_ids):
        try:
            await builder.remove_container_if_present(name)
        except ContainerRemovalError as e:
            logger.error("delete: the deployer could not remove %s (%r)", name, e.cause)
            not_removed.append(name)
    return not_removed


def _remove_with_the_docker_sdk(versioned_prefixes: List[str], legacy_names: List[str]) -> List[str]:
    """Docker-SDK mode: remove every container whose name matches this stack's
    versioned prefixes, then the legacy stable names. Returns the names Docker
    refused to remove. A daemon that cannot be reached raises: nothing can say the
    containers are gone, so the caller must not delete the files."""
    try:
        import docker
    except ImportError:
        logger.warning("⚠️ Docker SDK not available, skipping container cleanup")
        return []
    client = docker.from_env()
    not_removed: List[str] = []

    for c in client.containers.list(all=True):
        cname = str(getattr(c, "name", None) or "")
        if not cname.endswith("-mcp") or not any(cname.startswith(pfx) for pfx in versioned_prefixes):
            continue
        try:
            logger.info(f"🛑 Stopping container: {cname}")
            c.stop(timeout=5)
        except Exception:
            pass
        try:
            c.remove(force=True)
            logger.info(f"✅ Removed container: {cname}")
        except docker.errors.NotFound:
            pass
        except docker.errors.APIError as de:
            logger.error(f"❌ Docker API error ({cname}): {de}")
            not_removed.append(cname)

    for container_name in legacy_names:
        try:
            container = client.containers.get(container_name)
        except docker.errors.NotFound:
            logger.info(f"ℹ️ Legacy container '{container_name}' not found (already removed)")
            continue
        try:
            logger.info(f"🛑 Stopping legacy container: {container_name}")
            container.stop(timeout=5)
        except Exception:
            pass
        try:
            container.remove(force=True)
            logger.info(f"✅ Removed legacy container: {container_name}")
        except docker.errors.NotFound:
            pass
        except docker.errors.APIError as de:
            logger.error(f"❌ Docker API error ({container_name}): {de}")
            not_removed.append(container_name)
    return not_removed

@app.get("/v1/oauth/providers", response_model=List[OAuthProviderSummary])
async def list_oauth_providers():
    """
    List OAuth providers available in the shared oauth registry.
    Intended for UI "Connect" flows (Fivetran-style).
    """
    try:
        from oauth.oauth_registry import list_oauth_providers as _list
        providers = _list()
        return [
            OAuthProviderSummary(
                id=p.get("id"),
                name=p.get("name"),
                category=p.get("category"),
                logo=p.get("logo"),
                requires_subdomain=bool(p.get("requires_subdomain", False)),
            )
            for p in (providers or [])
        ]
    except Exception:
        logger.exception("Failed to list OAuth providers")
        raise HTTPException(status_code=500, detail="Failed to list OAuth providers. See the tool-generator log.")


@app.post("/v1/oauth/authorize_url", response_model=OAuthAuthorizeUrlResponse)
async def oauth_authorize_url(req: OAuthAuthorizeUrlRequest):
    """
    Build an OAuth authorization URL for a provider.
    Client should redirect the user to the returned URL.
    """
    try:
        from oauth.oauth_registry import get_oauth_url, generate_pkce_challenge

        pkce = generate_pkce_challenge() if req.use_pkce else None
        authorize_url = get_oauth_url(
            provider_name=req.provider,
            redirect_uri=req.redirect_uri,
            state=req.state,
            subdomain=req.subdomain,
        )
        if not authorize_url:
            raise HTTPException(status_code=404, detail=f"Unknown OAuth provider: {req.provider}")

        # Add PKCE params to the URL if requested
        if pkce:
            from urllib.parse import urlparse, parse_qsl, urlencode, urlunparse
            u = urlparse(authorize_url)
            q = dict(parse_qsl(u.query))
            q["code_challenge"] = pkce["code_challenge"]
            q["code_challenge_method"] = pkce["code_challenge_method"]
            authorize_url = urlunparse(u._replace(query=urlencode(q)))

        return OAuthAuthorizeUrlResponse(
            success=True,
            provider=req.provider,
            authorize_url=authorize_url,
            pkce=pkce,
        )
    except HTTPException:
        raise
    except Exception as e:
        # Most common operational failure: provider exists but credentials are not configured in env.
        msg = str(e)
        if "Missing environment variable:" in msg:
            missing = msg.split("Missing environment variable:", 1)[-1].strip()
            raise HTTPException(
                status_code=400,
                detail=(
                    f"OAuth provider '{req.provider}' is disabled. "
                    f"Missing environment variable: {missing}"
                ),
            )
        # Anything else stays in this log: an OAuth registry error can name a
        # host, a client id or a file path, and the caller shows `detail`.
        logger.exception("Failed to build authorize URL")
        raise HTTPException(status_code=500, detail="Failed to build authorize URL. See the tool-generator log.")


# Pure token-exchange form builder lives in utils.oauth_exchange so its
# grant-honoring logic is unit-testable without importing this whole app.
from utils.oauth_exchange import build_token_exchange_data


# S2S GATE (see require_internal_secret). tool-generator publishes no host port,
# but it sits on the rsync-ai-mcp network *with the untrusted JIT connectors it
# builds* -- the exact threat model that gate was written for. These three routes
# are the HTTP face of the TokenManager store (the tool_generator_oauth_tokens
# volume), and it is one flat map keyed by connection_id with no tenant axis, so
# ungated they let any container on that network enumerate every connection id
# that has a token, delete any of them, or plant an attacker-controlled token
# under someone else's connection_id.
#
# Nothing in this repo calls them: the product's OAuth flow is the api-gateway's
# own (oauthHandler + the oauth_tokens table), connectors read TokenManager off
# the shared volume directly, and ToolGeneratorProxy forwards no internal secret
# -- so the gate costs no caller. Verified by
# tests/test_oauth_routes_require_the_internal_secret.py.
@app.post(
    "/v1/oauth/exchange",
    response_model=OAuthExchangeCodeResponse,
    dependencies=[Depends(require_internal_secret)],
)
async def oauth_exchange_code(req: OAuthExchangeCodeRequest):
    """
    Exchange an OAuth authorization code for tokens and store them under connection_id.

    Notes:
    - Provider client credentials are read from env vars defined in oauth_registry.
    - Tokens are stored via TokenManager and never returned in the response.
    """
    try:
        from oauth.oauth_registry import get_oauth_provider, get_token_url, get_provider_credentials
        from oauth.token_manager import TokenManager, OAuthToken

        provider = get_oauth_provider(req.provider)
        if not provider:
            raise HTTPException(status_code=404, detail=f"Unknown OAuth provider: {req.provider}")

        token_url = get_token_url(req.provider, subdomain=req.subdomain)
        if not token_url:
            raise HTTPException(status_code=500, detail=f"Token URL not configured for provider: {req.provider}")

        creds = get_provider_credentials(req.provider)

        form = build_token_exchange_data(
            provider,
            code=req.code,
            redirect_uri=req.redirect_uri,
            client_id=creds["client_id"],
            client_secret=creds["client_secret"],
            code_verifier=req.code_verifier,
        )

        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                token_url,
                data=form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )

        if resp.status_code < 200 or resp.status_code >= 300:
            # Never include resp.text (may contain sensitive fields depending on provider)
            raise HTTPException(status_code=400, detail=f"Token exchange failed (HTTP {resp.status_code})")

        data = resp.json() if resp.content else {}
        token = OAuthToken(
            access_token=data.get("access_token", ""),
            refresh_token=data.get("refresh_token"),
            token_type=data.get("token_type", "Bearer"),
            expires_in=data.get("expires_in"),
            scope=data.get("scope"),
            provider=req.provider,
            extra_data={k: v for k, v in (data or {}).items() if k not in {"access_token", "refresh_token"}},
        )
        if not token.access_token:
            raise HTTPException(status_code=400, detail="Token exchange response missing access_token")

        tm = TokenManager()
        tm.store_token(req.connection_id, token)

        return OAuthExchangeCodeResponse(
            success=True,
            provider=req.provider,
            connection_id=req.connection_id,
            stored=True,
            expires_in=token.expires_in,
            has_refresh_token=bool(token.refresh_token),
            token_type=token.token_type,
        )
    except HTTPException:
        raise
    except Exception as e:
        msg = str(e)
        if "Missing environment variable:" in msg:
            missing = msg.split("Missing environment variable:", 1)[-1].strip()
            raise HTTPException(
                status_code=400,
                detail=(
                    f"OAuth provider '{req.provider}' is disabled. "
                    f"Missing environment variable: {missing}"
                ),
            )
        logger.exception("Failed to exchange OAuth code")
        raise HTTPException(status_code=500, detail="Failed to exchange OAuth code. See the tool-generator log.")


@app.get("/v1/oauth/connections", dependencies=[Depends(require_internal_secret)])
async def list_oauth_connections():
    """List stored OAuth connections (no secrets)."""
    try:
        from oauth.token_manager import TokenManager
        tm = TokenManager()
        return {"success": True, "connections": tm.list_connections()}
    except Exception:
        logger.exception("Failed to list OAuth connections")
        raise HTTPException(status_code=500, detail="Failed to list OAuth connections. See the tool-generator log.")


@app.delete(
    "/v1/oauth/connections/{connection_id}",
    dependencies=[Depends(require_internal_secret)],
)
async def delete_oauth_connection(connection_id: str):
    """Delete stored token for a connection_id (no-op if not found)."""
    try:
        from oauth.token_manager import TokenManager
        tm = TokenManager()
        deleted = tm.delete_token(connection_id)
        return {"success": True, "deleted": bool(deleted), "connection_id": connection_id}
    except Exception:
        logger.exception("Failed to delete OAuth connection")
        raise HTTPException(status_code=500, detail="Failed to delete OAuth connection. See the tool-generator log.")


# ============================================================================
# AGENTIC PIPELINE ROUTES (/v1/*)
# ============================================================================

AGENTIC_ROUTES_AVAILABLE = False

try:
    from .agents.integration import register_agentic_routes
    register_agentic_routes(app)
    AGENTIC_ROUTES_AVAILABLE = True
    logger.info("✅ Agentic routes registered successfully")
except ImportError as e:
    logger.warning(f"⚠️ Agentic routes not available: {e}")
except Exception as e:
    logger.error(f"❌ Failed to register agentic routes: {e}", exc_info=True)


# ============================================================================
# MAIN
# ============================================================================

def main():
    """Run the service"""
    port = int(os.getenv("PORT", "5010"))
    host = os.getenv("HOST", "0.0.0.0")
    
    logger.info("=" * 60)
    logger.info("🚀 Tool Generator Service Starting (V3 - Agentic Only)")
    logger.info("=" * 60)
    logger.info(f"Host: {host}")
    logger.info(f"Port: {port}")
    logger.info(f"Tool Generator Routes Available: {AGENTIC_ROUTES_AVAILABLE}")
    logger.info(f"Core Endpoints:")
    logger.info(f"  - GET  http://localhost:{port}/health")
    if AGENTIC_ROUTES_AVAILABLE:
        logger.info(f"Tool Generator v1 Endpoints:")
        logger.info(f"  - POST http://localhost:{port}/v1/generate              → Generate new connector")
        logger.info(f"  - GET  http://localhost:{port}/v1/capabilities          → Get capabilities")
        logger.info(f"  - POST http://localhost:{port}/v1/validate              → Validate connector name")
        logger.info(f"  - GET  http://localhost:{port}/v1/connectors            → List all connectors")
        logger.info(f"  - DELETE http://localhost:{port}/v1/connectors/{{name}}  → Delete connector")
        logger.info(f"Note: External clients should use API Gateway at /api/v1/connectors/*")
    logger.info("=" * 60)
    
    uvicorn.run(app, host=host, port=port)      


if __name__ == "__main__":
    main()
