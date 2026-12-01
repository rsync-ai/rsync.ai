"""
Phase 13a — discovery-session fast path for /v1/generate.

Standalone module so it can be imported by tests without dragging in the full
agentic pipeline (which uses relative imports that don't work outside the
src.agents.tool_generator namespace).

Public surface:
  - try_session_fast_path(request, canonical_id) → optional response dict
  - write_generated_artifacts(generated, output_dir, connector_id, spec)

The caller (`integration.py`) wraps this in the GenerateResponseV1 model and
returns it from the FastAPI handler.

VERSION: 1.0.0
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


def _compute_spec_quality_tier(spec, protocol: str) -> str:
    """Tier for a deterministic spec-first connector (Track 2, gold quality).

    The fast-path always builds from a confirmed machine-readable contract
    (pasted/URL OpenAPI, GraphQL introspection, or curated vendor presets), so
    the source is authoritative by construction. We award **gold** only when
    the connector is also *substantial and operable*:

      - REST  → ≥3 resources AND at least one list resource has resolved
        pagination (pagination_type != "none"), proving the spec actually told
        us how to page — the Track-2 inference did its job.
      - GraphQL → ≥3 real query/mutation operations.

    Otherwise **silver** (e.g. a thin toy spec like Petstore: 2 resources,
    no pagination). Preflight failure still downgrades this to "draft" later.
    """
    try:
        if protocol == "graphql":
            n_ops = sum(1 for o in getattr(spec, "operations", []) if getattr(o, "graphql", None) is not None)
            return "gold" if n_ops >= 3 else "silver"
        resources = getattr(spec, "resources", None) or []
        list_resources = [r for r in resources if getattr(r, "supports_list", True)]
        pagination_resolved = any(
            (getattr(r, "pagination_type", None) or "none") != "none" for r in list_resources
        )
        return "gold" if (len(resources) >= 3 and pagination_resolved) else "silver"
    except Exception:  # pragma: no cover — tiering must never break generation
        return "silver"


def resolve_connector_output_dir(canonical_id: str, output_dir=None) -> Path:
    """Where a generated connector's files get written.

    Extracted from ``try_session_fast_path`` so it can be asserted on WITHOUT
    performing a write. The no-``output_dir`` branch falls back to a path
    relative to this file, which in a source checkout is the REAL
    ``shared/mcp-connectors`` tree -- so a test that drives the generator
    without setting ``TOOLS_DIR`` silently regenerates tracked connectors in
    the working copy. The tool_generator conftest sandboxes ``TOOLS_DIR`` for
    exactly this reason; see its ``_sandbox_generated_connector_output``.

    Behaviour is unchanged from the inlined version.
    """
    if output_dir:
        return Path(output_dir)
    # Production sets TOOLS_DIR; the agentic pipeline uses MCP_CONNECTORS_PATH
    # for legacy reasons. Try both before falling back to a relative guess.
    base_path = (
        os.getenv("TOOLS_DIR")
        or os.getenv("MCP_CONNECTORS_PATH")
        or os.path.join(os.path.dirname(__file__), "../../../../../shared/mcp-connectors")
    )
    # Prefer the `public/` subdirectory when it exists — the api-gateway's
    # connector index scans there first. Falling back to the root keeps
    # backward compat for stacks without a public/ split.
    public_path = Path(base_path) / "public"
    if public_path.is_dir():
        return public_path / canonical_id
    return Path(base_path) / canonical_id


async def try_session_fast_path(
    *,
    api_name: str,
    session_id: Optional[str],
    canonical_id: str,
    description: str = "",
    save_artifacts: bool = True,
    output_dir: Optional[str] = None,
    overwrite: bool = False,
) -> Optional[Dict[str, Any]]:
    """Render a connector directly from a confirmed discovery contract.

    ``overwrite`` rewrites the connector's current version (latest.json
    ``current_version``) in place instead of writing a new one; the response
    then carries ``overwritten: true``. A connector that does not exist yet is
    written as usual.

    Returns a dict suitable for GenerateResponseV1.model_validate(), or None
    if the session can't be fast-pathed (missing/expired/non-graphql) — in
    which case the caller falls through to the standard agentic pipeline.
    """
    if not session_id:
        return None

    from utils.session_store import get_session_store
    from agents.architect_graphql import build_graphql_spec
    from agents.architect_rest import build_rest_spec
    from generator.builder import ConnectorBuilder
    from schemas.contract import Dimension

    store = await get_session_store()
    contract = await store.get(session_id)
    if contract is None:
        logger.info("session fast-path: session %s not found, falling through", session_id)
        return None

    if not contract.can_generate:
        logger.info(
            "session fast-path: session %s can_generate=False (%s), falling through",
            session_id, contract.refusal_reason,
        )
        return None

    proto_fact = contract.facts.get(Dimension.PROTOCOL)
    protocol = (proto_fact.value if proto_fact and proto_fact.is_present else "").lower()
    # "openapi" is REST-with-a-formal-spec — same wire protocol, just better
    # provenance. The detector emits it when the URL/HTML matches OpenAPI
    # signatures (/openapi.json, swagger UI, etc.). Treating it as REST in
    # the fast-path lets specs like Petstore go through the deterministic
    # builder (which reads the spec's operations) instead of falling into
    # the slow agentic pipeline (which re-derives from Context7 docs).
    if protocol not in {"graphql", "rest", "openapi"}:
        logger.info(
            "session fast-path: protocol=%r not handled by fast-path, falling through to agentic pipeline",
            protocol,
        )
        return None

    started = datetime.now()

    if protocol == "graphql":
        logger.info(
            "✨ session fast-path: building GraphQL connector for %r from session %s",
            canonical_id, session_id,
        )

        # --- Vendor registry enrichment (GraphQL) ----------------------------------
        # Inject pre-defined GraphQL operation templates from vendor_apis.yaml so
        # the architect can use them instead of the bare _minimal_query_template
        # fallback (which generates stub queries that fail with "Field must have
        # selections" on APIs using Relay Connection types like Shopify).
        _inject_vendor_graphql_operations(contract, canonical_id)
        # --------------------------------------------------------------------------

        # Rehydrate the IntrospectionResult from the raw payload the discoverer
        # persisted on the contract. The fast path re-reads the contract from the
        # session store, which drops the parsed object — without re-supplying it,
        # build_graphql_spec falls back to a blind name heuristic that emits Relay
        # edges/node for every plural field (invalid on non-Relay APIs like
        # countries.trevorblades / rickandmorty). With introspection, the
        # type-aware generator emits the correct shape per return type.
        introspection = None
        raw_intro = (getattr(contract, "metadata", None) or {}).get("graphql_introspection_raw")
        if raw_intro:
            try:
                from utils.graphql_introspection import parse_introspection
                introspection = parse_introspection(raw_intro)
            except Exception as e:  # noqa: BLE001
                logger.warning("session fast-path: failed to rehydrate introspection: %s", e)

        try:
            spec = build_graphql_spec(
                contract,
                introspection,
                connector_name=canonical_id,
                display_name=contract.api_name.title(),
                description=description or f"GraphQL connector for {contract.api_name}",
            )
        except ValueError as e:
            logger.error("session fast-path: build_graphql_spec failed: %s", e)
            return _failure(canonical_id, "architect", f"{type(e).__name__}: {e}")

    else:
        # protocol in {"rest", "openapi"} — same builder.
        logger.info(
            "✨ session fast-path: building REST connector (protocol=%s) for %r from session %s",
            protocol, canonical_id, session_id,
        )

        # --- Vendor registry enrichment (REST) ------------------------------------
        # Inject pre-defined REST resource specs from vendor_apis.yaml so the
        # architect can use curated endpoint paths / pagination config instead of
        # LLM-hallucinated ones (which produce wrong base_url, wrong endpoints,
        # wrong pagination params).
        _inject_vendor_rest_resources(contract, canonical_id)
        # --------------------------------------------------------------------------

        try:
            spec = build_rest_spec(
                contract,
                connector_name=canonical_id,
                display_name=contract.api_name.title(),
                description=description or f"REST connector for {contract.api_name}",
            )
        except ValueError as e:
            logger.error("session fast-path: build_rest_spec failed: %s", e)
            return _failure(canonical_id, "architect", f"{type(e).__name__}: {e}")

    spec.__dict__["connector_type"] = canonical_id

    # Carry a vendor-declared logo (OpenAPI info.x-logo.url) onto the spec so the
    # logo downloader prefers it over slug-guessing. Best-effort: only fires when
    # discovery captured x_logo into the contract.
    try:
        if not getattr(spec, "logo_url", None):
            meta = getattr(contract, "metadata", None) or {}
            xlogo = meta.get("x_logo") or (meta.get("info") or {}).get("x_logo")
            if xlogo:
                spec.logo_url = xlogo
    except Exception:
        pass

    # Phase 1 connector-lifecycle model (replaces the static status/quality
    # stamping): every tool-generator output starts as `source=generated`,
    # which signals AI-built origin. The actual maturity (`lifecycle`) is
    # computed at read time by the api-gateway from real execution evidence
    # — NOT stamped here — so it can't rot like the old `status=active`
    # default did (which mislabeled untested generated connectors as more
    # trustworthy than hand-validated Shopify).
    spec.__dict__["source"] = "generated"
    # Keep the deprecated `status`/`quality_tier` writers for one release so
    # existing readers don't NPE; the api-gateway now ignores these in
    # favor of its own computed lifecycle.
    spec.__dict__["status"] = "active"
    # Track 2: compute a real tier from the spec instead of a flat "silver".
    # Gold when the connector is substantial + has resolved pagination; this is
    # rendered into metadata.json at build() below. A preflight error refuses
    # the connector before persist (see below).
    spec.__dict__["quality_tier"] = _compute_spec_quality_tier(spec, protocol)

    out_path = resolve_connector_output_dir(canonical_id, output_dir)

    builder = ConnectorBuilder()
    try:
        generated = builder.build(spec, include_dockerfile=True)
    except Exception as e:
        logger.exception("session fast-path: builder failed")
        detail = str(e) or repr(e)
        return _failure(canonical_id, "builder", f"{type(e).__name__}: {detail}")

    # Hard gate on post-generation validation. Previously the builder
    # logged "❌ Connector build failed" and returned `is_valid=False` but
    # this function ignored that and pushed forward to preflight / persist,
    # so callers got `success: true` for a generation that produced
    # invalid code. That mis-reported state caused F-10 (the broken code
    # was written to disk, overwriting the prior working version) and made
    # frontend/CI consumers unable to detect failures.
    if not getattr(generated, "is_valid", True):
        errors = list(getattr(generated, "validation_errors", []) or [])
        logger.error(
            "session fast-path: builder reported is_valid=False; refusing to persist. errors=%s",
            errors,
        )
        return _failure(
            canonical_id,
            "build",
            "; ".join(errors) if errors else "post-generation validation failed",
        )

    # Phase 13d — pre-flight validation BEFORE we persist.
    # Catches malformed connector.py / metadata.json / graphql query templates
    # at build time so the orchestrator never has to deal with them.
    from agents.preflight import preflight_check, issues_to_response_dict
    metadata_str = (
        generated.metadata if isinstance(generated.metadata, str)
        else __import__("json").dumps(generated.metadata, default=str)
    )
    preflight = preflight_check(
        connector_code=generated.code,
        metadata_json=metadata_str,
        spec=spec,
    )

    # A preflight error refuses the connector, the same way is_valid=False does
    # above. It used to be saved as a "draft" with success=True: the files
    # replaced the version already on disk, and a caller that reads `success`
    # took a connector no service could load for a finished one. Warnings
    # (an empty connection form) still save; their issues ride the response.
    if not preflight.passed:
        logger.error(
            "session fast-path: preflight failed; refusing to persist. errors=%s",
            [f"{i.code}: {i.message}" for i in preflight.errors],
        )
        refused = _failure(canonical_id, "preflight", preflight.errors[0].message)
        refused["preflight_issues"] = issues_to_response_dict(preflight.issues)
        refused["workflow_stages"] = [
            {"name": "discover",  "status": "completed"},
            {"name": "architect", "status": "completed"},
            {"name": "build",     "status": "completed"},
            {"name": "preflight", "status": "failed"},
            {"name": "persist",   "status": "skipped"},
        ]
        return refused

    # Generator-trust P3c: read each list GET's documented response example
    # through the record reader the connector ships with. Records documented
    # and 0 read refuses the connector like a preflight error; the rest warns.
    replay = _replay_spec_examples(contract, protocol, generated.code, spec, out_path)
    if replay is not None and not replay.passed:
        logger.error(
            "session fast-path: example replay failed; refusing to persist. errors=%s",
            [f"{i.code}: {i.message}" for i in replay.errors],
        )
        refused = _failure(canonical_id, "replay", replay.errors[0].message)
        refused["preflight_issues"] = issues_to_response_dict(list(preflight.issues) + replay.issues)
        refused["workflow_stages"] = [
            {"name": "discover",  "status": "completed"},
            {"name": "architect", "status": "completed"},
            {"name": "build",     "status": "completed"},
            {"name": "preflight", "status": "completed"},
            {"name": "replay",    "status": "failed"},
            {"name": "persist",   "status": "skipped"},
        ]
        return refused
    issues = list(preflight.issues) + (replay.issues if replay is not None else [])

    written_version: Optional[str] = None
    replacing: Optional[str] = None
    if save_artifacts:
        # The same refusal DeploymentService.deploy makes for the agentic path:
        # where each service reads its own copy of the catalog, a connector
        # written here is invisible to them and lost on restart.
        from deployment.service import PRIVATE_CATALOG_REFUSAL, connector_catalog_is_shared

        if not connector_catalog_is_shared():
            logger.warning("session fast-path: refusing to save %s: the catalog is not shared", canonical_id)
            return _failure(canonical_id, "persist", PRIVATE_CATALOG_REFUSAL)
        replacing = current_version_on_disk(out_path) if overwrite else None
        try:
            written_version = write_generated_artifacts(
                generated, out_path, canonical_id, spec, replace_version=replacing,
            )
        except Exception as e:
            # F-23: surface the exception class + message so operators can
            # distinguish MissingRequiredHelperError vs CompletenessError vs
            # ProtocolInvariantError vs an unexpected runtime fault. Without
            # the type name the response collapsed to "artifact write error: "
            # (empty message for exceptions whose __str__ returned "") and
            # callers saw `error_message: null`-equivalent output.
            logger.exception("session fast-path: writing artifacts failed")
            detail = str(e) or repr(e)
            return _failure(
                canonical_id,
                "persist",
                f"{type(e).__name__}: {detail}",
            )

    elapsed_ms = int((datetime.now() - started).total_seconds() * 1000)
    n_graphql_ops = sum(1 for o in spec.operations if o.graphql is not None)
    n_rest_resources = len(getattr(spec, "resources", None) or [])
    # Use whichever count is meaningful for the generated protocol
    n_ops = n_graphql_ops if protocol == "graphql" else n_rest_resources
    # Final tier = what we stamped on the spec (gold/silver), falling back to
    # the preflight suggestion.
    quality_tier = spec.__dict__.get("quality_tier") or preflight.quality_tier_suggestion or "silver"
    logger.info(
        "✅ session fast-path: %r generated in %dms (%s protocol, %d ops/resources, "
        "%d preflight issues, tier=%s)",
        canonical_id, elapsed_ms, protocol, n_ops, len(preflight.issues), quality_tier,
    )

    response: Dict[str, Any] = {
        "success": True,
        "status": "generated",
        "connector_name": canonical_id,
        "iterations": 1,
        "total_time_ms": elapsed_ms,
        "workflow_stages": [
            {"name": "discover",  "status": "completed"},
            {"name": "architect", "status": "completed"},
            {"name": "build",     "status": "completed"},
            {"name": "preflight", "status": "completed"},
            {"name": "replay",    "status": "completed" if replay is not None and replay.ran else "skipped"},
            {"name": "persist",   "status": "completed" if save_artifacts else "skipped"},
        ],
        "quality_tier": quality_tier,
        "protocol": protocol,
        "operation_count": n_ops,
        # Concrete on-disk location + version (parity with the agentic path so
        # the UI can show where the connector landed and which version it is).
        "output_path": str(out_path) if save_artifacts else None,
        "version": written_version,
        # The version was rewritten in place (overwrite), not added.
        "overwritten": replacing is not None,
        # Capability metadata (supports_source / supports_destination /
        # destination_modes / operations / quality flags). The API Gateway and
        # Frontend read these to drive source/destination pickers. Attach on the
        # fast-path response so it is present on BOTH save modes — a dry-run
        # (save_artifacts=False) previously returned an empty metadata dict
        # (KI-GEN-DRYRUN-META) because integration.py only layers managed-mode
        # flags on top when save_artifacts=True. This mirrors the agentic
        # pipeline, which sets response.metadata = spec.to_metadata_dict()
        # unconditionally (integration.py).
        "metadata": spec.to_metadata_dict(),
    }
    if issues:
        # Warnings only: an error refused the connector above.
        response["preflight_issues"] = issues_to_response_dict(issues)
    return response


def _replay_spec_examples(contract, protocol: str, code: str, spec, out_path: Path):
    """The example replay (agents/example_replay.py) for a REST connector
    generated from an OpenAPI spec that documents response examples; None for
    any other connector."""
    examples = (getattr(contract, "metadata", None) or {}).get("openapi_response_examples")
    if protocol not in {"rest", "openapi"} or not examples:
        return None
    listable = [r.name for r in (getattr(spec, "resources", None) or []) if getattr(r, "supports_list", False)]
    try:
        from agents.example_replay import replay_examples

        # The base_connector.py the connector bundles (_materialize_required_helper).
        base_connector = _locate_helper("base_connector.py", out_path)
        result = replay_examples(code=code, examples=examples, base_connector=base_connector, listable=listable)
    except Exception:
        logger.exception("session fast-path: example replay raised; skipped")
        return None
    logger.info(
        "session fast-path: example replay %s (%d resources, %d issues%s)",
        "ran" if result.ran else "skipped", result.resources_checked, len(result.issues),
        f"; {result.skip_reason}" if result.skip_reason else "",
    )
    return result


def _failure(connector_id: str, stage: str, message: str) -> Dict[str, Any]:
    return {
        "success": False,
        "status": "failed",
        "connector_name": connector_id,
        "error_message": message,
        "error_stage": stage,
    }


def write_generated_artifacts(
    generated, output_dir: Path, connector_id: str, spec, *,
    replace_version: Optional[str] = None,
) -> str:
    """Persist a GeneratedConnector to disk in the versioned layout the
    orchestrator's MCP server-manager expects.

    Layout:
      <output_dir>/
        latest.json                 → rich changelog (Phase 13f)
        versions/v1.0.0/metadata.json
        connector.py
        requirements.txt
        Dockerfile
        __init__.py
        metadata.json               (root copy for legacy scanners)
        logo.svg / logo.png         (downloaded — Phase 13f)

    Side-effects (Phase 13f, parity with the legacy orchestrator):
      - Downloads a logo from public sources (Simple Icons / Devicons /
        Worldvectorlogo / Clearbit) so the connector card shows an icon
        instead of a generic placeholder.
      - Registers the connector as an OAuth provider in
        shared/mcp-connectors/oauth/providers.json when the spec declares
        OAuth (so the api-gateway picks it up on next reload).

    ``replace_version`` (an overwrite the user asked for) rewrites that existing
    version in place instead of writing the next one. The old directory is moved
    aside first and put back when any write or check below fails, so a refused
    overwrite leaves the connector exactly as it was.
    """
    output_dir.mkdir(parents=True, exist_ok=True)

    # Versioning: compute next semver from on-disk state via
    # ConnectorVersionManager so regeneration produces v1.0.1, v1.0.2 …
    # instead of clobbering the existing v1.0.0. Previously this path was
    # hardcoded to `versions/v1.0.0/` which silently overwrote the
    # hand-authored Shopify connector the first time anyone regenerated it.
    if replace_version:
        next_version = replace_version
    else:
        try:
            from ..deployment.version_manager import ConnectorVersionManager
            # output_dir is .../public/<connector_id>; the version manager wants
            # the parent (the public dir or the mcp-connectors root) so it can
            # discover sibling versions across connectors.
            vm = ConnectorVersionManager(connectors_base_path=str(output_dir.parent))
            next_version = vm.calculate_next_version(connector_id)
        except Exception as e:  # pragma: no cover — defensive
            logger.warning(
                "session fast-path: version-manager unavailable (%s); defaulting to v1.0.0", e,
            )
            next_version = "v1.0.0"
    logger.info(
        "session fast-path: %s %s as %s into %s",
        "overwriting" if replace_version else "writing", connector_id, next_version, output_dir,
    )

    versions_dir = output_dir / "versions" / next_version
    if replace_version:
        with _rewriting_in_place(output_dir, versions_dir):
            _write_version_dir(generated, output_dir, versions_dir, connector_id, spec, next_version, overwritten=True)
    else:
        _write_version_dir(generated, output_dir, versions_dir, connector_id, spec, next_version, overwritten=False)

    # Return the concrete version actually written so the caller can report
    # it (response.version) and tag the managed-mode Docker image (I5).
    return next_version


def current_version_on_disk(output_dir: Path) -> Optional[str]:
    """The version an overwrite rewrites: latest.json ``current_version`` when
    its ``versions/`` directory exists, else None (nothing to overwrite)."""
    try:
        current = str(json.loads((output_dir / "latest.json").read_text(encoding="utf-8"))["current_version"])
    except Exception:
        return None
    return current if current and (output_dir / "versions" / current).is_dir() else None


@contextmanager
def _rewriting_in_place(output_dir: Path, versions_dir: Path):
    """Move ``versions_dir`` aside, let the caller write a fresh one, and put the
    old one (and latest.json) back if the caller raises. The backup sits in the
    connector root, outside ``versions/``, so no version listing ever sees it."""
    latest = output_dir / "latest.json"
    latest_before = latest.read_bytes() if latest.exists() else None
    backup = output_dir / f".overwrite-{versions_dir.name}-{uuid.uuid4().hex[:8]}"
    versions_dir.rename(backup)
    versions_dir.mkdir(parents=True)
    # The logo is curated, not generated: carry it over (_download_logo_safe
    # never replaces one the directory already has).
    for logo in backup.glob("logo.*"):
        if logo.is_file():
            shutil.copy2(logo, versions_dir / logo.name)
    try:
        yield
    except BaseException:
        logger.warning("session fast-path: overwrite of %s refused; restoring the old version", versions_dir)
        shutil.rmtree(versions_dir, ignore_errors=True)
        backup.rename(versions_dir)
        if latest_before is not None:
            latest.write_bytes(latest_before)
        raise
    shutil.rmtree(backup, ignore_errors=True)


def _write_version_dir(
    generated, output_dir: Path, versions_dir: Path, connector_id: str, spec, next_version: str, *,
    overwritten: bool,
) -> None:
    """Write every artifact of ``versions_dir`` and latest.json, then gate them."""
    versions_dir.mkdir(parents=True, exist_ok=True)

    init_content = f'"""{spec.display_name} MCP Connector"""\n'
    metadata_json = (
        generated.metadata
        if isinstance(generated.metadata, str)
        else json.dumps(generated.metadata, indent=2, default=str)
    )

    # Canonical versioned layout: ALL connector artifacts live under
    # versions/<v>/. The connector ROOT holds ONLY latest.json (written below).
    # There are NO root copies — every reader resolves the versioned dir via
    # utils.connector_paths / completeness_check (_REQUIRED_ROOT_FILES is just
    # ("latest.json",)). Re-introducing root copies reopens the drift bug class
    # CLAUDE.md eliminated (a fix landing on only one of two divergent copies).
    (versions_dir / "metadata.json").write_text(metadata_json, encoding="utf-8")
    (versions_dir / "connector.py").write_text(generated.code, encoding="utf-8")
    (versions_dir / "requirements.txt").write_text(generated.requirements, encoding="utf-8")
    (versions_dir / "__init__.py").write_text(init_content, encoding="utf-8")

    # spec.json — architect contract snapshot for inspection/debugging,
    # versions/<v>/ only. Best-effort; never blocks a generation.
    try:
        _spec_dump = spec.model_dump(mode="json") if hasattr(spec, "model_dump") else None
        if _spec_dump is not None:
            (versions_dir / "spec.json").write_text(
                json.dumps(_spec_dump, indent=2, default=str), encoding="utf-8"
            )
    except Exception as e:  # pragma: no cover — best effort
        logger.debug("session fast-path: spec.json write skipped: %s", e)

    # base_connector.py is a *required* runtime dependency: every generated
    # connector does `from base_connector import ...` after a sys.path.insert
    # to its parent. If it's missing the container imports fail at startup
    # and the orchestrator times out on `/health` 30+ seconds later — a long,
    # silent failure mode. Locate it deterministically and refuse to write
    # the connector if it can't be found.
    _materialize_required_helper(
        "base_connector.py", output_dir, versions_dir, required=True,
    )
    # warehouse_adapters.py is NEVER bundled per-connector: it lives ONCE at
    # public/warehouse_adapters.py and is pulled into the image at build time via
    # the Dockerfile's `COPY --from=shared warehouse_adapters.py`. `required` (True
    # for database connectors that import it, via spec.category) only gates the
    # fail-loud check; bundle=False means verify-but-don't-copy, so no stale
    # per-version copy is ever written (that drift froze 3 dead copies).
    helper_required = _spec_needs_warehouse_adapters(spec)
    _materialize_required_helper(
        "warehouse_adapters.py", output_dir, versions_dir,
        required=helper_required, bundle=False,
    )

    # Rich latest.json with timestamps + changelog (parity with orchestrator).
    # Pass `next_version` so latest.json's current_version reflects the
    # version actually written; the helper preserves prior changelog +
    # all_versions on subsequent generations.
    _write_latest_json(output_dir, current_version=next_version, overwritten=overwritten)

    # Always write a Dockerfile. The generator may produce a custom one
    # (generated.dockerfile), but if it doesn't we fall back to a default
    # so the connector is always deployable. Without this fallback the
    # connector ships missing key artifacts and the compose generator
    # silently skips it (it requires Dockerfile + latest.json to exist),
    # which is how shopify-admin-graphql ended up undeployable on main.
    dockerfile_content = getattr(generated, "dockerfile", None) or _default_dockerfile(spec)
    (versions_dir / "Dockerfile").write_text(dockerfile_content, encoding="utf-8")

    # Side effects — best effort, never raise
    _download_logo_safe(connector_id, output_dir, spec, versions_dir)
    _upsert_oauth_provider_safe(output_dir, spec)

    # Hard gate: the connector must be structurally deployable before we
    # report success. This catches the class of bug that produced
    # shopify-admin-graphql (Dockerfile / latest.json / versions/v1.0.0/
    # quietly skipped) by asserting every required file is on disk.
    from .completeness_check import check_or_raise  # local import to avoid cycle
    check_or_raise(output_dir)

    # Protocol-invariant gate: catch deterministic protocol bugs
    # (missing /mcp route, GraphQL Relay queries without an export default,
    # REST resources without a pagination_type) before the connector ships.
    from ..validation.protocol_invariants import validate_or_raise
    validate_or_raise(code=generated.code, metadata=metadata_json)


# ---------------------------------------------------------------------------
# Phase 13f — parity helpers (logo download, OAuth registration, latest.json)
# ---------------------------------------------------------------------------


class MissingRequiredHelperError(RuntimeError):
    """A required shared helper (base_connector.py / warehouse_adapters.py)
    could not be located on disk.

    Raised at generation time so the failure is surfaced immediately, not
    30+ seconds later when the connector container's import path explodes
    on first call. The previous behaviour was a silent skip — which is how
    generated connectors ended up missing base_connector.py on disk and
    failing every runtime call.
    """


def _spec_needs_warehouse_adapters(spec) -> bool:
    """Database connectors that shell into the warehouse adapter helper need
    warehouse_adapters.py. Everyone else doesn't."""
    cat = getattr(getattr(spec, "category", None), "value", None) or ""
    return cat.lower() in {"database", "data_warehouse", "warehouse"}


def _helper_candidates(helper: str, output_dir: Path) -> "list[Path]":
    """Where ``helper`` may sit, nearest first, walking up only."""
    # 1. Already at output_dir (e.g. caller pre-staged it).
    # 2. parent (.../public/<id>/.. = .../public/) — common shared location.
    # 3. parent.parent (.../public/.. = shared/mcp-connectors/) — canonical home.
    # 4. parent.parent.parent (...shared/mcp-connectors/.. = shared/) — defensive fallback.
    return [
        output_dir / helper,
        output_dir.parent / helper,
        output_dir.parent.parent / helper,
        output_dir.parent.parent.parent / helper,
    ]


def _locate_helper(helper: str, output_dir: Path) -> Optional[Path]:
    """The ``helper`` file a connector written to ``output_dir`` bundles, or None."""
    return next((c for c in _helper_candidates(helper, output_dir) if c.is_file()), None)


def _materialize_required_helper(
    helper: str, output_dir: Path, versions_dir: Path, *, required: bool,
    bundle: bool = True,
) -> None:
    """Locate ``helper`` via a deterministic walk-up search.

    When ``bundle`` is True (``base_connector.py``): copy the located file into
    the versioned snapshot dir so the image ships a physical copy.

    When ``bundle`` is False (``warehouse_adapters.py``): DO NOT copy it — just
    verify it's reachable at the canonical shared location and leave it to be
    pulled into the image at build time via the Dockerfile's
    ``COPY --from=shared warehouse_adapters.py``. A physical per-connector
    ``warehouse_adapters.py`` silently goes stale: it froze three dead copies
    (stripe/github-rest/petstore) carrying an old load-job bug — exactly the
    per-version-copy drift this repo eliminated (see the Connector Patch Sync
    Ledger in CAPABILITIES-ARCHIVE.md). The hand-curated bigquery/postgresql
    warehouse connectors ship NO bundled copy — they import the adapter and pull
    it via ``COPY --from=shared`` at build time, so it never goes stale; this
    makes generated connectors match them.

    Raises MissingRequiredHelperError when ``required`` and the file is not
    found anywhere; silently no-ops when optional and not found.

    Search order is deterministic and walk-up-only — never traverse sideways
    or into subdirectories — so re-generations against the same repo always
    pick the same helper file.
    """
    found = _locate_helper(helper, output_dir)
    if found is not None:
        if bundle:
            # versions/<v>/ only — no root copy (see write_generated_artifacts).
            (versions_dir / helper).write_bytes(found.read_bytes())
        return

    if required:
        searched = " | ".join(str(c) for c in _helper_candidates(helper, output_dir))
        raise MissingRequiredHelperError(
            f"Required shared helper {helper!r} not found in any of: {searched}. "
            f"Every generated connector imports it; refusing to write a "
            f"connector that would crash on first import."
        )


def _default_dockerfile(spec) -> str:
    """Minimum-viable Dockerfile shipped when the generator doesn't emit one.

    Matches the pattern other connectors use: python:3.13-slim base, pip
    install from requirements.txt, copy the build context, expose 8000,
    healthcheck on /health, and run connector.py. base_connector.py is
    moved into /app/shared/mcp-connectors/ at build time so connector
    imports resolve at runtime regardless of layout.
    """
    title = getattr(spec, "display_name", None) or getattr(spec, "name", "MCP")
    connector_type = getattr(spec, "connector_type", None) or getattr(spec, "name", "")
    category = getattr(getattr(spec, "category", None), "value", None) or "api_saas"
    version = getattr(spec, "version", "1.0.0")
    return f"""# Default Dockerfile emitted by session_fast_path._default_dockerfile
FROM python:3.13-slim

LABEL org.opencontainers.image.title="{title} MCP Connector"
LABEL org.opencontainers.image.version="{version}"
LABEL ai.rsync.connector.type="{connector_type}"
LABEL ai.rsync.connector.category="{category}"
LABEL mcp.managed="true"

RUN apt-get update && apt-get install -y --no-install-recommends \\
    curl \\
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

RUN mkdir -p /app/shared/mcp-connectors

COPY . /app/

# warehouse_adapters.py lives ONCE at public/ and is pulled in at build time via
# the `shared` named context — never bundled per-connector (anti-drift; a stale
# per-version copy froze 3 dead copies). Harmless for non-warehouse connectors;
# required for database/data_warehouse ones to import it at runtime.
COPY --from=shared warehouse_adapters.py /app/warehouse_adapters.py
# Stable batch paging for SQL sources; the SQL export fails without it.
COPY --from=shared sql_paging.py /app/sql_paging.py

RUN if [ -f /app/base_connector.py ]; then \\
      cp /app/base_connector.py /app/shared/mcp-connectors/; \\
      rm -f /app/base_connector.py; \\
    fi

ENV PYTHONPATH="/app/shared/mcp-connectors:/app:${{PYTHONPATH}}"
ENV MCP_HTTP_MODE=true
ENV DOCKER_CONTAINER=true
ENV MCP_PORT=8000
ENV PORT=8000

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \\
  CMD curl -f http://localhost:8000/health || exit 1

CMD ["python", "connector.py"]
"""


def _write_latest_json(output_dir: Path, current_version: str = "v1.0.0", *, overwritten: bool = False) -> None:
    """Write a richer latest.json that matches the orchestrator's shape so
    `scripts/mcp_generate_compose.py` and other tooling treat fast-path
    connectors as first-class citizens.

    Round-4 fix: this helper used to hard-code `current_version: v1.0.0`,
    so when a regen produced v1.0.1+ on disk the file flipped back to
    v1.0.0 every time and the UI (which reads `current_version` from
    `latest.json`) silently kept advertising the stale version. Now:
      - `current_version` reflects the version just written
      - existing changelog entries are preserved (no history wipe)
      - `all_versions` accumulates every version we've ever written
    """
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Preserve prior changelog + version history when latest.json exists.
    existing_changelog: Dict[str, Any] = {}
    existing_versions: List[str] = []
    existing_deprecated: List[str] = []
    latest_path = output_dir / "latest.json"
    if latest_path.exists():
        try:
            prior = json.loads(latest_path.read_text(encoding="utf-8"))
            if isinstance(prior.get("changelog"), dict):
                existing_changelog = prior["changelog"]
            if isinstance(prior.get("all_versions"), list):
                existing_versions = [str(v) for v in prior["all_versions"]]
            if isinstance(prior.get("deprecated_versions"), list):
                existing_deprecated = [str(v) for v in prior["deprecated_versions"]]
        except Exception as e:
            logger.warning("session fast-path: failed to read prior latest.json (will overwrite): %s", e)

    changelog = dict(existing_changelog)
    if current_version not in changelog:
        changelog[current_version] = {
            "released": now,
            "changes": (
                ["Initial release — generated via discovery flow (session fast path)"]
                if not existing_versions
                else [f"Regenerated via discovery flow — supersedes {existing_versions[-1]}"]
            ),
            "breaking_changes": False,
            "validation_passed": True,   # the caller refuses before this on a preflight error
        }
    elif overwritten:
        entry = dict(changelog[current_version])
        entry["changes"] = list(entry.get("changes") or []) + [f"Overwritten in place {now}"]
        changelog[current_version] = entry

    all_versions = list(existing_versions)
    if current_version not in all_versions:
        all_versions.append(current_version)

    payload = {
        "current_version": current_version,
        "updated_at": now,
        "changelog": changelog,
        "all_versions": all_versions,
        "deprecated_versions": existing_deprecated,
    }
    try:
        latest_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except Exception as e:
        logger.warning("session fast-path: failed to write latest.json: %s", e)


def _download_logo_safe(connector_id: str, output_dir: Path, spec, versions_dir: Path) -> None:
    """Download a connector logo via the existing logo_downloader utility.

    Tries the connector_id and the spec's display_name (often a vendor name
    like "Shopify") which Simple Icons / Devicons can resolve more reliably
    than a slugified suffix like 'shopify-pf'.

    The logo is written into ``versions_dir`` only (no root copy — the
    api-gateway logo handler and completeness_check both resolve the versioned
    asset dir).

    Idempotency guard: skip download entirely if a logo already exists in the
    versioned dir. Without this, every regen overwrote the curated asset with
    whatever generic thumbnail the downloader could scrape — e.g. Shopify's
    well-recognised green-bag mark got replaced with a 2.7KB plaintext "S"
    placeholder on the round-4 regen. The first-time generation still downloads.
    """
    existing_logo = next(
        (p for p in versions_dir.glob("logo.*") if p.is_file() and p.stat().st_size > 0),
        None,
    )
    if existing_logo is not None:
        logger.info(
            "session fast-path: 🎨 logo download SKIPPED — preserving curated %s (%d bytes)",
            existing_logo.name, existing_logo.stat().st_size,
        )
        return
    logger.info("session fast-path: 🎨 attempting logo download for %r", connector_id)
    download_logo = None
    # Try multiple import paths because `utils` may resolve to the
    # tool-generator's local utils package (which has no logo_downloader).
    # The real one lives at src/utils/logo_downloader.py.
    for module_path in ("src.utils.logo_downloader", "utils.logo_downloader"):
        try:
            mod = __import__(module_path, fromlist=["download_logo"])
            download_logo = getattr(mod, "download_logo", None)
            if download_logo is not None:
                break
        except ImportError:
            continue
    # Last resort: explicitly add /app/src to sys.path then retry
    if download_logo is None:
        try:
            import sys as _sys
            if "/app/src" not in _sys.path:
                _sys.path.insert(0, "/app/src")
            mod = __import__("src.utils.logo_downloader", fromlist=["download_logo"])
            download_logo = getattr(mod, "download_logo", None)
        except Exception as e:
            logger.warning("session fast-path: logo_downloader unavailable: %s", e)
            return
    if download_logo is None:
        logger.warning("session fast-path: logo_downloader.download_logo not found")
        return

    # Try multiple candidate names: the canonical id first, then the
    # display_name and a stripped version (e.g. shopify-pick-zte208 →
    # shopify) so vendor-prefixed connectors find the parent vendor's logo.
    candidates: list[str] = []
    if connector_id:
        candidates.append(connector_id)
    if getattr(spec, "display_name", None):
        candidates.append(spec.display_name)
    # Strip trailing -<suffix> tokens so "shopify-pick-zte208" → "shopify"
    base = (connector_id or "").split("-")[0]
    if base and base not in candidates:
        candidates.append(base)

    # Thread base_url through so the downloader can derive the real brand
    # domain even when the connector id isn't in CONNECTOR_REGISTRY. Without
    # this the downloader sees only the connector id and falls back to
    # f"{id}.com" — which for protocol-suffixed names like "stripe-rest"
    # is a non-existent domain that Clearbit / Google-favicons answer with
    # generic gray placeholder JPEGs (the same junk byte-for-byte across
    # unrelated brands).
    vendor_base_url = getattr(spec, "base_url", None) or None

    # Protocol hint lets the downloader fall back to a meaningful protocol mark
    # (GraphQL hexagon / Swagger) instead of a grey letter box when no brand
    # logo resolves — see logo_downloader._protocol_fallback_icons.
    protocol = getattr(spec, "protocol", None)
    protocol_hint = getattr(protocol, "value", str(protocol)) if protocol is not None else None
    # Vendor-declared logo (OpenAPI info.x-logo.url) when the spec carries it.
    spec_logo_url = getattr(spec, "logo_url", None) or None

    for name in candidates:
        try:
            # Download directly into the versioned asset dir (versions/<v>/) —
            # the api-gateway GET /connectors/{id}/logo handler resolves there.
            success, filename = download_logo(
                name, str(versions_dir), base_url=vendor_base_url,
                protocol_hint=protocol_hint, logo_url=spec_logo_url,
            )
        except Exception as e:
            logger.debug("session fast-path: download_logo(%r) raised: %s", name, e)
            continue
        if success:
            logger.info("session fast-path: 🎨 logo downloaded for %r as %s", connector_id, filename)
            return
    logger.info(
        "session fast-path: no logo available from public sources for %r", connector_id,
    )


def _upsert_oauth_provider_safe(output_dir: Path, spec) -> None:
    """Register the connector as an OAuth provider in
    shared/mcp-connectors/oauth/providers.json when its auth declares OAuth.

    Walks up from output_dir to find the providers.json — same algorithm
    the legacy orchestrator uses, so generated connectors and built-ins
    end up in the same registry file.
    """
    auth = getattr(spec, "auth", None)
    if auth is None:
        return

    declares_oauth = (
        getattr(auth.type, "value", str(auth.type)) == "oauth2"
    )
    # Phase 12 multi-auth: also register if any supported method is oauth2
    for sm in (getattr(auth, "supported_methods", None) or []):
        if getattr(sm.method, "value", str(sm.method)) == "oauth2":
            declares_oauth = True
            break
    if not declares_oauth:
        return

    # Locate providers.json by walking up the dir tree (same as orchestrator)
    providers_json: Optional[Path] = None
    candidate = output_dir
    for _ in range(8):
        candidate = candidate.parent
        for rel in ("oauth/providers.json", "mcp-connectors/oauth/providers.json"):
            p = candidate / rel
            if p.exists():
                providers_json = p
                break
        if providers_json is not None:
            break
    if providers_json is None:
        logger.info("session fast-path: oauth/providers.json not found; skipping OAuth registration")
        return

    provider_id = (
        getattr(auth, "oauth_provider", None)
        or getattr(spec, "name", None)
        or output_dir.name
    ).strip().lower().replace("_", "-")
    env_prefix = provider_id.upper().replace("-", "_")

    new_entry: Dict[str, Any] = {
        # Friendly display name — use display_name ("Pipedrive"), NOT name
        # ("pipedrive", the lowercase identifier), so the merge doesn't downcase
        # an existing provider's human-readable name.
        "name": getattr(spec, "display_name", None) or getattr(spec, "name", None) or provider_id,
        "auth_url": getattr(auth, "authorize_url", "") or "",
        "token_url": getattr(auth, "token_url", "") or "",
        # refresh_url + grant_type tell api-gateway how to acquire/renew the token
        # (e.g. a client_credentials provider must NOT run the authorization_code
        # redirect dance). Empty values are dropped by the `if v` merge below.
        "refresh_url": getattr(auth, "refresh_url", "") or "",
        "grant_type": getattr(auth, "grant_type", "") or "",
        "scopes": " ".join(getattr(auth, "oauth_scopes", None) or []),
        "client_id_env": f"{env_prefix}_CLIENT_ID",
        "client_secret_env": f"{env_prefix}_CLIENT_SECRET",
    }
    base_url = getattr(spec, "base_url", None)
    if base_url:
        new_entry["base_url"] = str(base_url)

    # Per-tenant providers (e.g. Shopify) embed a {shop}/{subdomain} placeholder
    # in their auth/token URLs; api-gateway substitutes the user-supplied subdomain
    # at connect time only when this flag is set.
    auth_token_urls = f"{new_entry['auth_url']} {new_entry['token_url']} {base_url or ''}"
    requires_subdomain = bool(getattr(auth, "requires_subdomain", False)) or (
        "{shop}" in auth_token_urls or "{subdomain}" in auth_token_urls
    )
    if requires_subdomain:
        new_entry["requires_subdomain"] = True

    # Offline providers (e.g. Shopify offline tokens) issue non-expiring access
    # tokens with no refresh_token. Mark them so api-gateway stamps a far-future
    # expiry instead of a bogus 1h one — otherwise the orchestrator treats the
    # token as dead ~1h after connecting and the connection silently breaks.
    if bool(getattr(auth, "token_never_expires", False)):
        new_entry["token_never_expires"] = True

    try:
        try:
            registry: Dict[str, Any] = json.loads(providers_json.read_text())
        except (json.JSONDecodeError, OSError):
            registry = {}
        existing = registry.get(provider_id, {})
        merged = {**existing, **{k: v for k, v in new_entry.items() if v}}
        registry[provider_id] = merged
        providers_json.write_text(json.dumps(registry, indent=2) + "\n")
        logger.info(
            "session fast-path: 🔐 registered OAuth provider %r in %s",
            provider_id, providers_json,
        )
    except Exception as e:
        logger.warning("session fast-path: failed to upsert OAuth provider %r: %s", provider_id, e)


def _upsert_oauth_provider_from_metadata(output_dir: Path, metadata: Dict[str, Any]) -> None:
    """Register an OAuth provider in shared/mcp-connectors/oauth/providers.json
    from a connector's metadata.json dict.

    The agentic /v1/generate deploy path (DeploymentService) only has metadata.json
    on hand — not a ConnectorSpec object — so it can't call _upsert_oauth_provider_safe.
    This mirrors that function but reads the flat metadata fields and uses the relaxed
    PR #257 guard: register when OAuth2 is primary OR the docs supplied
    authorize_url+token_url even though the primary auth is a token/PAT (e.g. GitLab,
    GitHub). The entry stays dormant until its <PROVIDER>_CLIENT_ID/_SECRET env vars
    are set, so registering simply makes "Connect with <provider>" available.
    """
    if not isinstance(metadata, dict):
        return
    auth_type = metadata.get("auth_type")
    authorize_url = metadata.get("authorize_url") or ""
    token_url = metadata.get("token_url") or ""
    has_oauth_endpoints = bool(authorize_url and token_url)
    if auth_type != "oauth2" and not has_oauth_endpoints:
        return

    providers_json: Optional[Path] = None
    candidate = output_dir
    for _ in range(8):
        candidate = candidate.parent
        for rel in ("oauth/providers.json", "mcp-connectors/oauth/providers.json"):
            p = candidate / rel
            if p.exists():
                providers_json = p
                break
        if providers_json is not None:
            break
    if providers_json is None:
        logger.info("deploy path: oauth/providers.json not found; skipping OAuth registration")
        return

    provider_id = (
        metadata.get("oauth_provider")
        or metadata.get("connector_type")
        or metadata.get("id")
        or output_dir.name
    ).strip().lower().replace("_", "-")
    env_prefix = provider_id.upper().replace("-", "_")

    scopes = metadata.get("oauth_scopes") or []
    scopes_str = scopes if isinstance(scopes, str) else " ".join(str(s) for s in scopes)

    new_entry: Dict[str, Any] = {
        "name": metadata.get("display_name") or metadata.get("name") or provider_id,
        "auth_url": authorize_url,
        "token_url": token_url,
        # See _upsert_oauth_provider_safe: carry the flow's refresh endpoint +
        # grant type so api-gateway picks the right token-exchange path.
        "refresh_url": metadata.get("refresh_url") or "",
        "grant_type": metadata.get("grant_type") or "",
        "scopes": scopes_str,
        "client_id_env": f"{env_prefix}_CLIENT_ID",
        "client_secret_env": f"{env_prefix}_CLIENT_SECRET",
    }
    base_url = metadata.get("base_url")
    if base_url:
        new_entry["base_url"] = str(base_url)

    auth_token_urls = f"{authorize_url} {token_url} {base_url or ''}"
    if "{shop}" in auth_token_urls or "{subdomain}" in auth_token_urls:
        new_entry["requires_subdomain"] = True

    try:
        try:
            registry: Dict[str, Any] = json.loads(providers_json.read_text())
        except (json.JSONDecodeError, OSError):
            registry = {}
        existing = registry.get(provider_id, {})
        merged = {**existing, **{k: v for k, v in new_entry.items() if v}}
        registry[provider_id] = merged
        providers_json.write_text(json.dumps(registry, indent=2) + "\n")
        logger.info("deploy path: 🔐 registered OAuth provider %r in %s", provider_id, providers_json)
    except Exception as e:
        logger.warning("deploy path: failed to upsert OAuth provider %r: %s", provider_id, e)


# ---------------------------------------------------------------------------
# Vendor registry enrichment
# ---------------------------------------------------------------------------


def _inject_vendor_graphql_operations(contract: Any, canonical_id: str) -> None:
    """Enrich ``contract.metadata`` with pre-defined GraphQL operations from
    the vendor registry (vendor_apis.yaml).

    This ensures the architect uses production-ready query templates instead of
    the bare ``_minimal_query_template`` fallback, which generates stubs that
    are rejected by GraphQL servers with "Field must have selections".

    ``canonical_id`` is expected to be ``<vendor>-<api>`` (e.g.
    ``shopify-admin-graphql``). We split on the first ``-`` to get the vendor
    key, then look for an ``admin-graphql`` api variant (or the first graphql
    one if no exact match).
    """
    try:
        from utils.vendor_registry import get_vendor
    except ImportError:
        logger.debug("session fast-path: vendor_registry not available, skipping enrichment")
        return

    if not canonical_id:
        return

    # Parse "<vendor>-<rest>" — handle connectors like "shopify-admin-graphql"
    # or plain "shopify" where no dash exists.
    parts = canonical_id.split("-", 1)
    vendor_id = parts[0].strip().lower()
    api_hint = parts[1].strip().lower() if len(parts) > 1 else ""

    vendor = get_vendor(vendor_id, include_learned=False)
    if vendor is None:
        logger.debug(
            "session fast-path: no vendor registry entry for %r, skipping graphql_operations enrichment",
            vendor_id,
        )
        return

    # Find best-matching API variant: exact id match, then graphql protocol
    api = None
    if api_hint:
        api = vendor.get_api(api_hint)
    if api is None:
        # Fall back to first graphql api with pre-defined operations
        for a in vendor.apis:
            if a.protocol == "graphql" and a.graphql_operations:
                api = a
                break
    if api is None or not api.graphql_operations:
        logger.debug(
            "session fast-path: vendor %r has no graphql_operations, skipping enrichment",
            vendor_id,
        )
        return

    # Serialize to plain dicts so the architect contract metadata can hold them
    ops = [
        {
            "name": go.name,
            "operation_name": go.operation_name,
            "operation_type": go.operation_type,
            "query_template": go.query_template,
            "description": go.description,
            "return_type": go.return_type,
        }
        for go in api.graphql_operations
    ]

    contract.metadata["vendor_graphql_operations"] = ops
    logger.info(
        "session fast-path: injected %d vendor GraphQL operations from %r/%r into contract",
        len(ops), vendor_id, api.id,
    )


def _inject_vendor_rest_resources(contract: Any, canonical_id: str) -> None:
    """Enrich ``contract.metadata`` with pre-defined REST resources from the
    vendor registry (vendor_apis.yaml).

    This ensures the REST architect uses production-ready endpoint paths, correct
    pagination strategies, and correct response-shape hints instead of whatever
    the LLM hallucinated, eliminating bugs like:
      - ``base_url: http://localhost:9999``
      - ``/v2/customers`` instead of ``/v1/customers``
      - wrong cursor path (``next`` instead of ``paging.next.after``)
      - missing ``has_more`` / ``starting_after`` logic for Stripe

    ``canonical_id`` is expected to be ``<vendor>-<api>`` (e.g. ``stripe-rest``
    or plain ``stripe``). We split on the first ``-`` to get the vendor key,
    then look for a ``rest`` api variant (or the first REST one).
    """
    try:
        from utils.vendor_registry import get_vendor
    except ImportError:
        logger.debug("session fast-path: vendor_registry not available, skipping REST enrichment")
        return

    if not canonical_id:
        return

    parts = canonical_id.split("-", 1)
    vendor_id = parts[0].strip().lower()
    api_hint = parts[1].strip().lower() if len(parts) > 1 else ""

    vendor = get_vendor(vendor_id, include_learned=False)
    if vendor is None:
        logger.debug(
            "session fast-path: no vendor registry entry for %r, skipping rest_resources enrichment",
            vendor_id,
        )
        return

    # Find best-matching API variant: exact id match, then first REST variant with resources
    api = None
    if api_hint:
        api = vendor.get_api(api_hint)
    if api is None or not api.rest_resources:
        for a in vendor.apis:
            if a.protocol == "rest" and a.rest_resources:
                api = a
                break
    if api is None or not api.rest_resources:
        logger.debug(
            "session fast-path: vendor %r has no rest_resources, skipping enrichment",
            vendor_id,
        )
        return

    # Also inject supported_auth_methods from the vendor API variant so the
    # REST architect's _build_auth_config can pick the correct header/prefix.
    if api.supported_auth_methods and not contract.metadata.get("supported_auth_methods"):
        auth_methods = [
            {
                "method": sm.method,
                "header_name": sm.header_name,
                "header_prefix": sm.header_prefix,
                "config_keys": list(sm.config_keys),
                "description": sm.description,
                # api_key_query carries the credential in ?<query_param>=… — forward it
                # so _build_supported_methods/_build_auth_config resolve query-param auth.
                "query_param": sm.query_param,
            }
            for sm in api.supported_auth_methods
        ]
        contract.metadata["supported_auth_methods"] = auth_methods

    # Inject vendor-declared constant headers (e.g. Notion-Version) so the REST
    # architect can fold them into ConnectorSpec.default_headers — the tier-1
    # analogue of an OpenAPI forced-value header param. Never a credential.
    if api.constant_headers and not contract.metadata.get("vendor_default_headers"):
        contract.metadata["vendor_default_headers"] = dict(api.constant_headers)

    # Serialize to plain dicts for the architect
    resources = [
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
            "record_is_object": rr.record_is_object,
            "id_field": rr.id_field,
            "supports_create": rr.supports_create,
            "supports_update": rr.supports_update,
            "supports_delete": rr.supports_delete,
            "update_method": rr.update_method,
            "supports_incremental": rr.supports_incremental,
            "incremental_param": rr.incremental_param,
            "incremental_field": rr.incremental_field,
            "description": rr.description,
        }
        for rr in api.rest_resources
    ]

    contract.metadata["vendor_rest_resources"] = resources
    logger.info(
        "session fast-path: injected %d vendor REST resources from %r/%r into contract",
        len(resources), vendor_id, api.id,
    )
