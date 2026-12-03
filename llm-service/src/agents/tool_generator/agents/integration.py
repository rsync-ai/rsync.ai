"""
Agent Pipeline Integration Module

Provides the minimal HTTP surface used by the product:
- POST /v1/generate     Generate connector via agentic pipeline
- GET  /v1/capabilities List available connector categories

All other legacy/debug/deployment endpoints were removed pre-launch to reduce
maintenance surface and avoid route collisions (e.g., /v1/validate).
"""

import os
import json
import logging
import asyncio
import httpx
from pathlib import Path
from typing import Dict, Any, Optional, List

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, ConfigDict

from .orchestrator import AgentOrchestrator, PipelineResult, PipelineStatus
from src.utils.connector_paths import iter_connector_dirs, resolve_current_dir
from src.utils.llm_gate import register_llm_gate, require_llm
from src.utils.spec_limits import SpecRefusedError
from ..schemas.spec import ConnectorCategory
from ..deployment.service import DeploymentService, ConnectorArtifacts as DeploymentArtifacts
# The /v1/generate wire contract lives in an LLM-free module so the connector-lifecycle
# image's deterministic handler answers the SAME models rather than a hand-copied second set.
from ..contracts.generate_v1 import GenerateRequestV1, GenerateResponseV1
# Connector-lifecycle (/v1/deploy) + its shared id/mode helpers live in an LLM-free module
# so the connector-lifecycle image can serve deploy without the generation package. Re-imported
# here so the tool-generator service's generate path (managed build) and route registration are unchanged.
from ..deployment.routes import (
    lifecycle_router,
    deploy_connector_v1,
    DeployRequestV1,
    _canonicalize_connector_id,
    _managed_connectors_enabled,
    require_internal_secret,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Tool Generator (Agentic)"])

# Internal-only connectors: implemented/maintained by the platform and not intended to be
# generated via the tool-generator API (except in developer_mode).
_INTERNAL_ONLY_CONNECTORS = {"debezium", "kafka-mcp-sink", "minio"}

# _NETWORK_ALIASES_BY_CONNECTOR_ID, _managed_connectors_enabled and
# _canonicalize_connector_id were relocated to ..deployment.routes (LLM-free) and are
# imported at the top of this module — single source of truth shared with /v1/deploy.


def _is_internal_connector_on_disk(connector_id: str) -> bool:
    """
    If a connector already exists on disk and its metadata.json declares `"internal": true`,
    treat it as internal-only (not generatable via API unless developer_mode=true).

    This makes the internal-only policy future-proof: adding a new internal connector
    only requires setting `internal=true` in its metadata.json.
    """
    cid = (connector_id or "").strip().lower()
    if not cid:
        return False

    tools_dir = os.getenv("TOOLS_DIR") or os.getenv("MCP_CONNECTORS_PATH")
    if not tools_dir:
        tools_dir = os.path.join(os.path.dirname(__file__), "../../../../../shared/mcp-connectors")

    # If TOOLS_DIR points at /public, derive the base root so we can also check /internal.
    tools_path = Path(tools_dir)
    if tools_path.name in ("public", "internal"):
        tools_path = tools_path.parent

    candidates = {
        cid,
        cid.replace("-", "_"),
        cid.replace("_", "-"),
    }

    roots = [
        tools_path,
        tools_path / "public",
        tools_path / "internal",
    ]

    for root in roots:
        if not root.exists():
            continue
        try:
            for connector_dir in iter_connector_dirs(root):
                if connector_dir.name not in candidates:
                    continue
                meta_path = resolve_current_dir(connector_dir) / "metadata.json"
                if not meta_path.exists():
                    continue
                try:
                    data = json.loads(meta_path.read_text())
                    if bool(data.get("internal")) is True:
                        return True
                except Exception:
                    # If metadata is unreadable, don't accidentally block. The validator/loader will
                    # surface this elsewhere.
                    continue
        except Exception:
            continue

    return False


# GenerateRequestV1 and GenerateResponseV1 — the wire contract for /v1/generate — were
# relocated to ..contracts.generate_v1 (pydantic-only, no agent imports) so the
# connector-lifecycle image's deterministic handler answers the SAME contract instead of a hand-copied one.
# Re-exported here: every existing importer of these names keeps working unchanged.

# DeployRequestV1, DeployResponseV1, _INFLIGHT_BUILDS and _build_and_start_in_background
# were relocated to ..deployment.routes (LLM-free). DeployRequestV1 + deploy_connector_v1
# are imported at the top of this module for the managed-build fast path below.


# ---------------------------------------------------------------------------
# Phase 13a — discovery-session fast path. Implementation lives in a separate
# module so it can be unit-tested without dragging in the agentic pipeline.
# ---------------------------------------------------------------------------

def _schedule_managed_build(connector_id: str) -> None:
    """Fire-and-forget: build a just-persisted connector's image in managed mode
    (I5). It is not started: a generated connector's code runs only once a
    pipeline uses it, when the orchestrator's infra preflight starts it
    (docs/internal/ask-rsync-and-mcp-roadmap.md § 2.2).

    The fast-path / spec-first paths only write artifacts to disk; without this
    no image is built for them (the agentic path builds via
    DeploymentService.deploy). We reuse deploy_connector_v1, which itself
    detaches the actual Docker build (_build_and_start_in_background), so this
    NEVER blocks the generation response. Best-effort — failures are logged, not
    surfaced (the connector is already persisted and can also be deployed later
    via /v1/deploy). No-ops cleanly when there is no running event loop (e.g. a
    synchronous unit-test context)."""
    async def _run() -> None:
        try:
            await deploy_connector_v1(
                DeployRequestV1(
                    connector_name=connector_id,
                    build_if_missing=True,
                    force_rebuild=True,
                    start=False,
                )
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "I5 managed build (fast-path) for %s did not start: %s", connector_id, e
            )

    try:
        asyncio.create_task(_run())
    except RuntimeError as e:
        logger.debug(
            "I5 managed build not scheduled for %s (no running event loop): %s",
            connector_id, e,
        )


async def _retire_overwritten_container(connector_id: str, version: str) -> Optional[str]:
    """Stop and remove the container running the version an overwrite just rewrote.

    The orchestrator reuses a running connector container as it is, so without
    this, connections pinned to the version keep running the old code until the
    container happens to restart. With it gone, the next run's preflight deploys
    the version again, and the deployer rebuilds the image because its files
    changed (connector-deployer dockerx.Deploy, context hash). Returns None when
    the container is gone or was never there; otherwise a message for the user
    that names the container (the cause stays in the log: it can carry a host
    path or a daemon address)."""
    from ..deployment.container_names import versioned_container_name
    from ..deployment.docker_builder import ContainerRemovalError, DockerBuilder

    name = versioned_container_name(connector_id, version)
    try:
        await DockerBuilder().remove_container_if_present(name)
    except ContainerRemovalError as e:
        logger.error("overwrite of %s %s: %s: %r", connector_id, version, e, e.cause)
        return (
            f"{version} was overwritten, but its running container {name} could not "
            "be stopped. Pipelines keep running the old code until that container "
            "restarts; remove it and the next run starts the new code."
        )
    except Exception as e:  # noqa: BLE001 — DockerBuilder() itself failed
        logger.error("overwrite of %s %s: could not reach Docker: %r", connector_id, version, e)
        return (
            f"{version} was overwritten, but its running container {name} could not "
            "be checked. If it is running, pipelines keep the old code until it "
            "restarts; remove it and the next run starts the new code."
        )
    logger.info("overwrite of %s %s: container %s removed (or was not running)", connector_id, version, name)
    return None


async def _try_session_fast_path(
    request: "GenerateRequestV1",
    canonical_id: str,
) -> Optional["GenerateResponseV1"]:
    """Wrapper that delegates to session_fast_path.try_session_fast_path
    and shapes the result into a GenerateResponseV1."""
    try:
        from .session_fast_path import try_session_fast_path
    except Exception as e:
        logger.warning("session fast-path unavailable: %s", e)
        return None

    result = await try_session_fast_path(
        api_name=request.api_name,
        session_id=request.session_id,
        canonical_id=canonical_id,
        description=request.description,
        save_artifacts=request.save_artifacts,
        output_dir=request.output_dir,
        overwrite=request.overwrite,
    )
    if result is None:
        return None
    response = GenerateResponseV1.model_validate(result)

    # I5 — managed-mode deploy for the deterministic fast-path / spec-first
    # paths. Unlike the agentic pipeline (which calls DeploymentService.deploy),
    # these paths only persist artifacts to disk. In managed mode, reflect that
    # in the response metadata (parity with the agentic path) and kick off the
    # image build in the BACKGROUND (fire-and-forget), without blocking the
    # generation response on a multi-minute Docker build. The container is not
    # started; the infra preflight starts it when a pipeline first uses it.
    if request.save_artifacts and response.success:
        managed = _managed_connectors_enabled()
        meta = dict(response.metadata or {})
        meta["managed_connectors"] = managed
        if response.version:
            meta["version_dir"] = response.version
            meta["version"] = response.version.lstrip("v")
        if not managed:
            meta["deployment_mode"] = "external_mcp"
        response.metadata = meta
        if managed:
            if response.overwritten and response.version:
                response.restart_error = await _retire_overwritten_container(
                    canonical_id, response.version
                )
            _schedule_managed_build(canonical_id)
    return response


async def _try_spec_first(
    request: "GenerateRequestV1",
    canonical_id: str,
) -> Optional[Dict[str, Any]]:
    """Deterministic spec-first generation.

    Builds a connector straight from a machine-readable API contract
    (OpenAPI/Swagger or GraphQL introspection) — supplied inline, by URL, or
    auto-discovered from docs_url — by constructing a confirmed discovery
    contract and rendering it through the existing deterministic fast-path.

    Returns a GenerateResponseV1-shaped dict when a spec was obtained and
    rendered, or None when no usable spec exists (caller falls through to the
    agentic LLM pipeline). Degrades to None on any failure, EXCEPT it raises
    HTTPException(400) when an explicit GraphQL introspection was supplied but
    no endpoint — falling through to the REST agentic pipeline there would
    silently mis-generate a REST-shaped connector (the D6 bug) — and
    HTTPException(413/503) when the spec is too large to read, for the same
    reason: the docs-scraping fallback would build a worse connector unsaid.
    """
    has_spec_input = any([
        request.openapi_spec,
        request.openapi_spec_url,
        request.graphql_schema,
        request.graphql_endpoint,
    ])
    # With no explicit spec and no docs_url there is nothing to discover.
    if not has_spec_input and not request.docs_url:
        return None

    try:
        from .discoverer import build_contract_from_spec
        from utils.session_store import get_session_store

        contract = await build_contract_from_spec(
            request.api_name,
            openapi_spec=request.openapi_spec,
            openapi_spec_url=request.openapi_spec_url,
            graphql_schema=request.graphql_schema,
            graphql_endpoint=request.graphql_endpoint,
            base_url=request.base_url,
            # Only auto-discover from docs_url when no explicit spec was given,
            # so an explicit field always wins and we never double-fetch.
            docs_url=None if has_spec_input else request.docs_url,
        )
    except SpecRefusedError as e:
        logger.warning("spec-first refused for %s: %s", canonical_id, e.code)
        raise HTTPException(status_code=e.status_code, detail=e.message)
    except Exception as e:  # noqa: BLE001
        logger.warning("spec-first contract build failed for %s: %s", canonical_id, e)
        return None

    # Fail loud for explicit GraphQL introspection that can't be generated.
    # When the user pasted a GraphQL schema, falling through to the agentic
    # REST pipeline ALWAYS produces the wrong shape (a REST-flavoured bronze
    # connector) — the D6 silent-fallthrough bug. The only thing inline
    # introspection lacks is the endpoint, so refuse with an actionable
    # message instead of silently mis-generating.
    if (request.graphql_schema or request.graphql_endpoint) and (
        contract is None or not contract.can_generate
    ):
        if request.graphql_endpoint and not request.graphql_schema:
            # A live GraphQL endpoint was supplied but introspection produced no
            # usable contract (auth-gated / rate-limited / unreachable). Falling
            # through to the agentic REST pipeline would ship a broken REST-shaped
            # stub for a GraphQL API — refuse with an actionable message instead.
            detail = (
                "GraphQL introspection failed for the supplied endpoint "
                f"'{request.graphql_endpoint}'. The endpoint may require an auth "
                "token, be rate-limited, or be unreachable. Retry with a valid "
                "token, or paste the introspection JSON via 'graphql_schema'. "
                "Falling back to REST would mis-generate a GraphQL connector."
            )
        else:
            detail = (
                "GraphQL introspection was supplied but the connector endpoint "
                "is missing. Provide the GraphQL endpoint URL via 'base_url' "
                "(or 'graphql_endpoint'), e.g. https://api.github.com/graphql. "
                "Inline introspection cannot reveal the endpoint, and it is "
                "required to build a usable GraphQL connector."
            )
        raise HTTPException(status_code=400, detail=detail)

    if contract is None:
        return None
    if not contract.can_generate:
        # The caller gave a spec and nothing else to learn from, so the
        # spec-required gate would refuse next with "without a machine-readable
        # contract" — false: the spec was read. Name what it lacks instead.
        if (request.openapi_spec or request.openapi_spec_url) and _requires_spec_gate(request, canonical_id):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"The OpenAPI spec for '{request.api_name}' was read, but a "
                    f"connector cannot be built from it: {contract.refusal_reason}. "
                    "A spec whose servers URL is relative or absent has no API host: "
                    "pass the API's base URL as base_url (e.g. https://api.example.com/v1)."
                ),
            )
        logger.info(
            "spec-first: contract for %s not generatable (%s); falling through to agentic",
            canonical_id, contract.refusal_reason,
        )
        return None

    # Persist the confirmed contract so the deterministic fast-path can render
    # from it (it reads the contract back out of the session store by id).
    try:
        store = await get_session_store()
        await store.put(contract)
    except Exception as e:  # noqa: BLE001
        logger.warning("spec-first: failed to persist contract for %s: %s", canonical_id, e)
        return None

    logger.info("✨ spec-first: rendering %s deterministically from spec", canonical_id)
    # Reuse the existing fast-path wrapper by pointing the request at our
    # freshly built contract's session id.
    request.session_id = contract.session_id
    fast = await _try_session_fast_path(request=request, canonical_id=canonical_id)
    if fast is None:
        return None
    return fast.model_dump(mode="json")


def _requires_spec_gate(request: "GenerateRequestV1", canonical_id: str) -> bool:
    """True when generation has no machine-readable contract to build from.

    Reached only after the spec-first path returned None (no OpenAPI/GraphQL spec,
    none discoverable). If the request also has no docs to learn from AND the
    connector is not a curated/learned vendor preset, the only remaining path is
    LLM synthesis from the description prose — which ships hallucinated resources
    (the metabase '/will','/table;' failure). Per the spec-first capability
    decision we refuse rather than ship an unreliable connector.
    """
    if request.docs_url or request.docs_text:
        return False
    try:
        from utils.vendor_registry import get_vendor
        if get_vendor(canonical_id) is not None:
            return False
    except Exception:  # noqa: BLE001 — vendor registry optional; default to gating
        pass
    return True


# SEC-H-03: /v1/generate can reach _schedule_managed_build -> deploy_connector_v1(
# force_rebuild=True), which BUILDS an image via docker.sock. Same S2S gate as
# /v1/deploy — reuse the SAME require_internal_secret (header X-Internal-Secret vs env
# INTERNAL_SERVICE_SECRET). No-op when the secret is unset (dev/e2e/OSS); enforced when set.
# api-gateway's guarded GenerateConnector handler sends the header.
@router.post("/generate", dependencies=[Depends(require_internal_secret)])
async def generate_connector_v1(request: GenerateRequestV1) -> Dict[str, Any]:
    """
    Generate an MCP connector using the agentic pipeline (synchronous, blocking).

    Research → Architect → Build → QA (+ optional retries)
    """
    logger.info(f"🚀 /v1/generate request for: {request.api_name}")

    canonical_id = _canonicalize_connector_id(request.api_name)
    if canonical_id in _INTERNAL_ONLY_CONNECTORS and not request.developer_mode:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Connector '{canonical_id}' is internal-only and cannot be generated via this API. "
                "Set developer_mode=true only if you are intentionally regenerating internal connectors."
            ),
        )
    if _is_internal_connector_on_disk(canonical_id) and not request.developer_mode:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Connector '{canonical_id}' is marked internal in metadata.json and cannot be generated via this API. "
                "Set developer_mode=true only if you are intentionally regenerating internal connectors."
            ),
        )

    # Phase 13a: discovery-session fast path. When a confirmed contract
    # exists in Redis, render directly from it — no agentic pipeline needed.
    # GraphQL specs go through build_graphql_spec() (deterministic). Other
    # protocols fall through to the existing pipeline below.
    if request.session_id:
        fast_response = await _try_session_fast_path(
            request=request,
            canonical_id=canonical_id,
        )
        if fast_response is not None:
            # Lifecycle counter (audit #11) — fast-path success.
            if fast_response.success:
                try:
                    from utils.discovery_telemetry import increment_lifecycle
                    increment_lifecycle("generated")
                except Exception:
                    pass
            return fast_response.model_dump(mode="json")

    # Spec-first deterministic path. When the API exposes (or the user pastes)
    # a machine-readable contract — OpenAPI/Swagger for REST, introspection for
    # GraphQL — build from THAT (complete, exact, no LLM variance) instead of
    # scraping Context7 docs. Falls through to the agentic pipeline below when
    # no usable spec can be obtained.
    spec_first = await _try_spec_first(request=request, canonical_id=canonical_id)
    if spec_first is not None:
        if spec_first.get("success"):
            try:
                from utils.discovery_telemetry import increment_lifecycle
                increment_lifecycle("generated")
            except Exception:
                pass
        return spec_first

    # Generator-trust P4a: only the deterministic paths above can rewrite a version
    # in place. The AI pipeline below always writes a new version, so an overwrite
    # that reaches it is refused rather than silently saved as something else.
    if request.overwrite:
        return GenerateResponseV1(
            success=False,
            status="failed",
            connector_name=canonical_id,
            error_stage="overwrite",
            error_message=(
                "Overwriting the current version needs an API spec (OpenAPI or "
                "GraphQL) or a confirmed discovery session; this request has "
                "neither, and the AI pipeline always saves a new version."
            ),
            suggestions=[
                "Provide the API's OpenAPI/Swagger spec or GraphQL endpoint.",
                "Or turn overwrite off to save the result as a new version.",
            ],
        ).model_dump(mode="json")

    # B2 spec-required gate: refuse pure-prose generation. The spec-first path
    # found no machine-readable contract; without docs or a curated vendor preset
    # the legacy agentic pipeline would synthesize hallucinated resources from the
    # description alone. Fail loud with an actionable error instead.
    if _requires_spec_gate(request, canonical_id):
        raise HTTPException(
            status_code=422,
            detail=(
                f"Cannot reliably generate a connector for '{request.api_name}' "
                "without a machine-readable contract. Provide one of: an "
                "OpenAPI/Swagger spec (openapi_spec_url or openapi_spec), a GraphQL "
                "endpoint (graphql_endpoint), API docs (docs_url / docs_text), or "
                "paste a sample request (curl). Generating from the description "
                "alone produces unreliable, hallucinated endpoints."
            ),
        )

    # Parse category if provided
    category_override = None
    if request.category:
        try:
            category_override = ConnectorCategory(request.category)
        except ValueError:
            raise HTTPException(400, f"Invalid category: {request.category}")

    # Determine output directory
    if request.output_dir:
        output_dir = Path(request.output_dir)
    else:
        base_path = os.getenv(
            "MCP_CONNECTORS_PATH",
            os.path.join(os.path.dirname(__file__), "../../../../../shared/mcp-connectors"),
        )
        # IMPORTANT: We write connectors under canonical kebab-case IDs to avoid
        # future aws_s3 vs aws-s3 style mismatches across the stack.
        output_dir = Path(base_path) / canonical_id

    # Everything above is deterministic. The agentic pipeline below reads the
    # docs with a model, so it is the one step that needs an LLM set up.
    require_llm()

    orchestrator = AgentOrchestrator()

    # Execute pipeline
    result = await orchestrator.execute(
        api_name=request.api_name,
        description=request.description,
        docs_url=request.docs_url,
        docs_text=request.docs_text,
        use_context7=request.use_context7,
        category_override=category_override,
        api_category_hint=request.api_category_hint,
        developer_mode=request.developer_mode,
        enable_chaos=request.enable_chaos,
        output_dir=output_dir,
    )

    pipeline_result: PipelineResult = result.output

    response = GenerateResponseV1(
        success=pipeline_result.success,
        status=pipeline_result.status.value,
        iterations=pipeline_result.iterations,
        total_time_ms=pipeline_result.total_time_ms,
        workflow_stages=pipeline_result.stages if pipeline_result.stages else [],
        error_message=pipeline_result.error_message or None,
        error_stage=pipeline_result.error_stage or None,
    )

    # Propagate detailed error context for debugging (especially LLM parsing failures)
    if not pipeline_result.success and pipeline_result.error_message:
        error_details = {}
        # Extract error details from failed agent results
        if pipeline_result.researcher_result and not pipeline_result.researcher_result.success:
            if isinstance(pipeline_result.researcher_result.error, str):
                # Try to extract AgentError details if present
                try:
                    # AgentError stores details in the exception, check metadata
                    if hasattr(pipeline_result.researcher_result, 'metadata'):
                        error_details.update(pipeline_result.researcher_result.metadata)
                except Exception:
                    pass
        if pipeline_result.architect_result and not pipeline_result.architect_result.success:
            if hasattr(pipeline_result.architect_result, 'metadata'):
                error_details.update(pipeline_result.architect_result.metadata)
        
        # If we have useful debugging info, attach it
        if error_details:
            # Add to response metadata for UI debugging (don't clutter error_message)
            if not response.metadata:
                response.metadata = {}
            response.metadata["error_details"] = error_details

    if pipeline_result.artifacts:
        response.connector_name = pipeline_result.artifacts.spec.connector_type
        response.class_name = pipeline_result.artifacts.spec.class_name
        response.code_preview = pipeline_result.artifacts.code[:500] + "..."
        response.metadata = pipeline_result.artifacts.spec.to_metadata_dict()
        # NOTE: We do not treat output_dir as authoritative. Saving uses DeploymentService which
        # always writes to the canonical MCP connectors directory under TOOLS_DIR.
        response.output_path = str(output_dir)

        if request.save_artifacts:
            # Save artifacts to disk using VERSIONED storage (latest.json + versions/<semver>/...)
            # This must succeed even when Docker is unavailable, otherwise runtime version resolution breaks.
            try:
                # Adapt generation artifacts to deployment artifacts
                deploy_artifacts = DeploymentArtifacts(
                    # Store by canonical connector id (kebab-case). This is what the rest of the
                    # system uses for runtime tool prefix + connection types.
                    name=pipeline_result.artifacts.spec.connector_type,
                    code=pipeline_result.artifacts.code,
                    metadata_json=pipeline_result.artifacts.metadata_json,
                    requirements_txt=pipeline_result.artifacts.requirements_txt,
                    dockerfile=pipeline_result.artifacts.dockerfile,
                    spec_json=json.dumps(pipeline_result.artifacts.spec.model_dump(), indent=2, default=str),
                    mock_profile_json=json.dumps(pipeline_result.artifacts.mock_profile.model_dump(), indent=2, default=str),
                    # Let DeploymentService compute the next version and keep Docker/image tags consistent.
                    version="latest",
                )

                deploy_service = DeploymentService()
                managed = _managed_connectors_enabled()
                deploy_result = await deploy_service.deploy(
                    artifacts=deploy_artifacts,
                    build_docker=managed,
                    # Built, not started: the infra preflight starts it on first use.
                    start_container=False,
                    verify=True,
                    validation_passed=bool(getattr(pipeline_result.artifacts, "validation_passed", True)),
                )

                if not deploy_result.success:
                    raise RuntimeError(deploy_result.error_message or "Failed to save connector artifacts")

                # Canonical output path is where DeploymentService saved the connector
                response.output_path = deploy_result.output_path
                response.version = (deploy_result.version or "").strip() or None
                # Also reflect the concrete version inside the returned metadata for UI/debugging.
                # Keep semver-without-v in metadata.version, and keep directory tag in metadata.version_dir.
                if response.metadata is None:
                    response.metadata = {}
                if response.version:
                    response.metadata["version_dir"] = response.version
                    response.metadata["version"] = response.version.lstrip("v")
                response.metadata["managed_connectors"] = managed
                if not managed:
                    response.metadata["deployment_mode"] = "external_mcp"
                logger.info(f"✅ Saved connector artifacts (versioned) to: {deploy_result.output_path}")
            except Exception as e:
                # F-20-followup: an artifact-persistence failure must surface through the
                # GenerateResponseV1 body (exactly like the generation-failure path above),
                # NOT as a bare HTTPException. The wizard reads `error_message` off the
                # response model; raising a 500 gives it `{"detail": ...}` instead, so the
                # user sees `success:false, error:null` and can't tell what broke. Mirror the
                # normal contract: flag the response failed, thread the reason, and return it.
                logger.error(f"❌ Failed to save connector artifacts (versioned): {e}", exc_info=True)
                response.success = False
                response.status = "failed"
                response.error_message = str(e) or "Failed to save generated connector"
                response.error_stage = "artifact_persistence"
                return response.model_dump(exclude_none=False, exclude_defaults=False)
        else:
            logger.info("🧪 Dry-run: save_artifacts=false (skipping persistence/deploy)")

        # NOTE: Auto-deploy was intentionally removed here.
        # Deploying would re-save artifacts and bump versions unexpectedly.

        # Surface OAuth setup instructions so the UI can tell the user what env vars to set.
        auth = pipeline_result.artifacts.spec.auth
        if auth and auth.type.value == "oauth2":
            provider_id = (auth.oauth_provider or pipeline_result.artifacts.spec.name or "").strip().lower().replace("_", "-")
            env_prefix = provider_id.upper().replace("-", "_")
            response.oauth_setup = {
                "provider_id": provider_id,
                "client_id_env": f"{env_prefix}_CLIENT_ID",
                "client_secret_env": f"{env_prefix}_CLIENT_SECRET",
                "auth_url": auth.authorize_url or "",
                "token_url": auth.token_url or "",
                "scopes": " ".join(auth.oauth_scopes or []),
            }

    if pipeline_result.draft:
        response.is_draft = True
        response.draft_warnings = pipeline_result.draft.warnings
        response.connector_name = pipeline_result.draft.spec.connector_type
        response.class_name = pipeline_result.draft.spec.class_name
        response.code_preview = pipeline_result.draft.code[:500] + "..."
        if pipeline_result.draft.feedback:
            response.suggestions = pipeline_result.draft.feedback.suggestions

    # Lifecycle counter (audit #11). Count successful generations only so
    # the abandoned-derivation (created − confirmed − generated − deleted)
    # stays meaningful — a failed generation shouldn't decrement
    # 'abandoned' since the user may still retry.
    if pipeline_result.success:
        try:
            from utils.discovery_telemetry import increment_lifecycle
            increment_lifecycle("generated")
        except Exception:
            # Telemetry is best-effort; never fail a generation on metrics.
            pass

    return response.model_dump(exclude_none=False, exclude_defaults=False)

# deploy_connector_v1 (POST /v1/deploy) was relocated to ..deployment.routes (LLM-free) and
# is imported at the top of this module. It is mounted for the tool-generator service in
# register_agentic_routes() below, and served standalone by the connector-lifecycle image.


@router.get("/capabilities")
async def get_capabilities() -> Dict[str, Any]:
    """Return available categories and their UI-facing descriptions."""
    from .base import load_capability_rules

    rules = load_capability_rules()
    categories = rules.get("categories", {})

    return {
        "categories": list(categories.keys()),
        "category_details": {
            name: {
                "display_name": config.get("display_name", name),
                "description": config.get("description", ""),
                "examples": config.get("examples", []),
            }
            for name, config in categories.items()
        },
    }


def register_agentic_routes(app):
    """
    Register tool-generator agentic routes under /v1.
    """
    app.include_router(router, prefix="/v1", tags=["Tool Generator v1"])
    register_llm_gate(app)
    # Connector-lifecycle /v1/deploy now lives in ..deployment.routes (LLM-free, also served
    # standalone by the connector-lifecycle image). Mount it here so this service's /v1/deploy
    # is unchanged.
    app.include_router(lifecycle_router, prefix="/v1", tags=["Connector Lifecycle"])
    logger.info("✅ Registered tool generator routes at /v1")


