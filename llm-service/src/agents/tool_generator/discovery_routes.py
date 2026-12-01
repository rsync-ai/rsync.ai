"""
Discovery session HTTP routes (Phase 0a).

Packaged as a standalone APIRouter so:
  - service.py mounts it via app.include_router(discovery_router)
  - tests instantiate a thin FastAPI() and mount only this router, avoiding
    the heavy production import chain (telemetry, schemas, mock servers, etc.)

VERSION: 1.0.0
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

# These imports are intentionally lightweight — only contract + session_store
# + discoverer. No telemetry, no LLM clients, no mock-server.
from agents.discoverer import confirm_answers, start_discovery
from src.utils.spec_limits import SpecRefusedError
from utils.discovery_telemetry import (
    get_lifecycle_counts,
    increment_lifecycle,
)
from utils.external_catalog import search_external
from utils.session_store import get_session_store
from utils.vendor_registry import (
    get_vendor,
    list_vendors,
    vendor_to_json,
)


logger = logging.getLogger(__name__)

router = APIRouter()


# ============================================================================
# Vendor registry endpoints (Phase 0b)
# ============================================================================


@router.get("/v1/vendors")
async def list_vendor_endpoint(
    q: Optional[str] = Query(None, description="case-insensitive substring filter"),
    include_learned: bool = Query(True),
):
    """List known vendors. Used by the type-ahead picker on the generate page.

    Tiers, in rank order: 1=curated (vendor_apis.yaml), 2=learned, 3=external
    directory (APIs.guru). The directory is queried only when the user is
    actually typing a name, and is fail-soft — a directory outage degrades to
    the curated list, never an error. Directory hits whose slug already exists
    in tiers 1/2 are dropped so a curated entry always wins.
    """
    vendors = list_vendors(include_learned=include_learned, query=q)

    if q and q.strip():
        try:
            seen = {v.id.lower() for v in vendors}
            external = await search_external(q)
            vendors = vendors + [v for v in external if v.id.lower() not in seen]
        except Exception as e:  # pragma: no cover — search_external is fail-soft
            logger.warning("external catalog merge failed for %r: %s", q, e)

    return {
        "vendors": [vendor_to_json(v) for v in vendors],
        "total": len(vendors),
    }


@router.get("/v1/vendors/{vendor_id}")
async def get_vendor_endpoint(vendor_id: str):
    """Resolve a vendor by id (Tier 1 → Tier 2)."""
    v = get_vendor(vendor_id)
    if v is None:
        raise HTTPException(status_code=404, detail=f"vendor {vendor_id!r} not found")
    return {"vendor": vendor_to_json(v)}


class DiscoverRequest(BaseModel):
    """Bootstrap a discovery session before generation.

    All hint fields optional. Phase 0a uses explicit hints; Phase 2/3/0b
    will plug in protocol detection, introspection, and vendor registry.
    """
    api_name: str = Field(..., description="API name, e.g. 'shopify'")
    docs_url: Optional[str] = Field(None, description="Documentation URL hint")
    protocol_hint: Optional[str] = Field(
        None,
        description="rest | graphql | openapi | auto",
    )
    base_url_hint: Optional[str] = Field(None, description="Endpoint URL hint")
    vendor_id: Optional[str] = Field(None, description="Vendor key from vendor_apis.yaml")
    api_variant_id: Optional[str] = Field(None, description="API variant id")
    # Spec-first deterministic inputs (bypass LLM/Context7 when present).
    openapi_spec: Optional[str] = Field(None, description="Inline OpenAPI/Swagger spec (JSON or YAML)")
    openapi_spec_url: Optional[str] = Field(None, description="URL to an OpenAPI/Swagger spec (.json/.yaml/.yml)")
    graphql_schema: Optional[str] = Field(None, description="Inline GraphQL introspection JSON")
    graphql_endpoint: Optional[str] = Field(None, description="GraphQL endpoint URL for live introspection")
    # P0 — paste-a-curl escape hatch. Converted server-side to a minimal
    # OpenAPI spec (deterministic, no LLM) and fed the spec-first path.
    curl_example: Optional[str] = Field(None, description="Pasted curl command from the API docs")


class ConfirmRequest(BaseModel):
    """Submit user answers for outstanding questions."""
    answers: Dict[str, Any] = Field(default_factory=dict)


@router.post("/v1/discover")
async def discover(req: DiscoverRequest):
    """Open a discovery session; return contract + open questions."""
    # P0 — paste-a-curl escape hatch: convert a pasted curl into a minimal
    # OpenAPI spec (deterministic, no LLM) and feed the spec-first path. Only
    # when the user didn't already supply a spec. Fail loud on an unparseable
    # curl rather than silently ignoring it.
    openapi_spec = req.openapi_spec
    if req.curl_example and req.curl_example.strip() and not (req.openapi_spec or req.openapi_spec_url):
        from utils.curl_parser import curl_to_openapi_json

        synthesized = curl_to_openapi_json(req.curl_example)
        if not synthesized:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Couldn't parse that curl command. Paste a complete example, e.g. "
                    'curl -H "Authorization: Bearer TOKEN" https://api.example.com/v1/items'
                ),
            )
        openapi_spec = synthesized

    try:
        contract = await start_discovery(
            api_name=req.api_name,
            docs_url=req.docs_url,
            protocol_hint=req.protocol_hint,
            base_url_hint=req.base_url_hint,
            vendor_id=req.vendor_id,
            api_variant_id=req.api_variant_id,
            openapi_spec=openapi_spec,
            openapi_spec_url=req.openapi_spec_url,
            graphql_schema=req.graphql_schema,
            graphql_endpoint=req.graphql_endpoint,
            enable_reachability_probe=True,
        )
    except SpecRefusedError as e:
        # Too large to read: say so, with the size and the limit, rather than
        # letting discovery fall back to scraping the docs.
        raise HTTPException(status_code=e.status_code, detail=e.message)
    except ValueError as e:
        # start_discovery's own validation message is written for the caller.
        # Any other ValueError comes from deeper in (a spec parse, a model
        # validation) and can quote the input it rejected, so it stays in the log.
        if str(e) == "api_name is required":
            raise HTTPException(status_code=400, detail="api_name is required")
        logger.exception("discover: start_discovery rejected the request")
        raise HTTPException(
            status_code=400,
            detail="Discovery could not start from these inputs. See the tool-generator log.",
        )

    store = await get_session_store()
    await store.put(contract)
    increment_lifecycle("created")
    return {
        "session_id": contract.session_id,
        "contract": contract.model_dump(mode="json"),
    }


# Declared BEFORE the /v1/discover/{session_id} routes on purpose: routes match
# in declaration order and {session_id} matches the literal "metrics", so this
# route placed after them answered every request with the session lookup's 404.
# Verified by tests/test_discovery_metrics_route_order.py.
@router.get("/v1/discover/metrics")
async def discovery_metrics():
    """Lifecycle counters for the discovery flow.

    Returns counts for `created`, `confirmed`, `generated`, `deleted` plus
    a derived `abandoned` (created − confirmed − generated − deleted).
    Use this to power a funnel dashboard or alerting on drop-off rates.

    Counters are process-local. With multiple llm-service replicas the
    dashboard should aggregate across instances (sum the counters).
    """
    return get_lifecycle_counts()


@router.get("/v1/discover/{session_id}")
async def get_discovery(session_id: str):
    """Read the current state of a discovery session."""
    store = await get_session_store()
    contract = await store.get(session_id)
    if contract is None:
        raise HTTPException(status_code=404, detail="discovery session not found or expired")
    return {"session_id": session_id, "contract": contract.model_dump(mode="json")}


@router.post("/v1/discover/{session_id}/confirm")
async def confirm_discovery(session_id: str, req: ConfirmRequest):
    """Apply user answers and re-evaluate the contract."""
    store = await get_session_store()
    contract = await store.get(session_id)
    if contract is None:
        raise HTTPException(status_code=404, detail="discovery session not found or expired")

    contract = await confirm_answers(contract, req.answers or {})
    await store.put(contract)
    increment_lifecycle("confirmed")
    return {"session_id": session_id, "contract": contract.model_dump(mode="json")}


@router.delete("/v1/discover/{session_id}")
async def delete_discovery(session_id: str):
    """Drop a discovery session early."""
    store = await get_session_store()
    await store.delete(session_id)
    increment_lifecycle("deleted")
    return {"deleted": session_id}


@router.get("/v1/admin/stale-connectors")
async def stale_connectors(connectors_root: Optional[str] = None):
    """List connectors generated from a now-changed vendor_apis.yaml entry.

    Audit item #12 (auto-regen on vendor_apis.yaml change). For each
    generated connector that recorded a `source_hash` in its metadata.json,
    we compute the current hash of the vendor entry and report mismatches.
    Missing source_hash means the connector predates this tracking; we
    surface it as stale so it gets regenerated on the next sweep.

    The caller (a cron, CI sweep, or operator) can then issue
    `force_regenerate=true` calls to /v1/generate for each entry.

    Pass `connectors_root` to scan a non-default directory; defaults to
    TOOLS_DIR / shared/mcp-connectors public layout.
    """
    import os
    from utils.vendor_registry import find_stale_connectors
    if connectors_root is None:
        # Try the canonical layouts in order.
        candidates = [
            os.getenv("TOOLS_DIR", ""),
            "/app/shared/mcp-connectors/public/api",
            os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "shared", "mcp-connectors", "public", "api"),
        ]
        connectors_root = next((c for c in candidates if c and os.path.isdir(c)), candidates[1])
    stale = find_stale_connectors(connectors_root)
    return {"connectors_root": connectors_root, "stale_count": len(stale), "stale": stale}
