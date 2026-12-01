"""Post-generation completeness check for connector artifacts on disk.

A single deterministic gate that runs after every persistence path. Its job
is to ensure that a generated connector is structurally deployable before
the generator reports success. Catches the bug class that produced
shopify-admin-graphql: a connector landed on disk missing Dockerfile,
latest.json, versions/<v>/ — every individual write step succeeded, and
nothing noticed until the orchestrator tried to deploy.

The check is intentionally narrow: it does not validate connector *quality*
(that's the QA agent's job), only that the on-disk layout is complete enough
to deploy. Three levels of severity:

  - required (raises CompletenessError):
        files without which the connector is structurally broken
        at deploy time or first runtime call
  - protocol_required (raises CompletenessError):
        files only required for some protocols / categories
        (e.g. a warehouse adapter for data-warehouse / non-DBAPI database
        connectors — satisfied by a physical versions/<v>/warehouse_adapters.py
        OR by delegating to the single canonical shared adapter that the
        Dockerfile pulls in via the `shared` BuildKit named context)
  - recommended (reports as warnings, never raises):
        files that improve UX/QA but won't break a deploy
        (e.g. logo, spec.json, mock_profile.json)

Designed to be called from every generation entrypoint. The check is pure
filesystem inspection — no network, no docker, no LLM. Trivially testable.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional


class CompletenessError(RuntimeError):
    """Raised when a generated connector is missing required files."""


@dataclass
class CompletenessReport:
    connector_dir: Path
    connector_id: str
    version: str
    passed: bool
    missing_required: list[str] = field(default_factory=list)
    missing_protocol_required: list[str] = field(default_factory=list)
    missing_recommended: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "connector_dir": str(self.connector_dir),
            "connector_id": self.connector_id,
            "version": self.version,
            "passed": self.passed,
            "missing_required": list(self.missing_required),
            "missing_protocol_required": list(self.missing_protocol_required),
            "missing_recommended": list(self.missing_recommended),
            "notes": list(self.notes),
        }


# The connector root holds ONLY the version pointer. All connector artifacts
# live under versions/<current_version>/ — there are no root copies anymore
# (see src/utils/connector_paths and the removed _sync_top_level_files).
_REQUIRED_ROOT_FILES = (
    "latest.json",
)
_REQUIRED_VERSIONED_FILES = (
    "connector.py",
    "metadata.json",
    "requirements.txt",
    "Dockerfile",
    "__init__.py",
    "base_connector.py",
)

# Files we'd like every connector to have but don't fail a deploy without.
_RECOMMENDED_FILES = (
    "spec.json",
    "mock_profile.json",
)

# Connector categories that additionally require warehouse_adapters.py.
_WAREHOUSE_CATEGORIES = {"database", "data_warehouse", "warehouse"}


def _has_logo(asset_dir: Path) -> bool:
    return any(
        (asset_dir / candidate).is_file()
        for candidate in ("logo.svg", "logo.png", "logo.jpg")
    )


def _resolve_version(connector_dir: Path) -> str:
    """Read current_version from latest.json (or fall back to v1.0.0)."""
    latest_path = connector_dir / "latest.json"
    if latest_path.is_file():
        try:
            data = json.loads(latest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return "v1.0.0"
        v = (data.get("current_version") or data.get("version") or "").strip()
        if v:
            return v if v.startswith("v") else f"v{v}"
    return "v1.0.0"


def _connector_metadata(connector_dir: Path) -> dict[str, Any]:
    # Metadata lives in the canonical version dir; fall back to a root copy only
    # for flat-layout / transitional connectors.
    version = _resolve_version(connector_dir)
    for meta_path in (
        connector_dir / "versions" / version / "metadata.json",
        connector_dir / "metadata.json",
    ):
        if meta_path.is_file():
            try:
                return json.loads(meta_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                return {}
    return {}


def _shared_warehouse_adapter(connector_dir: Path) -> Optional[Path]:
    """Locate the single canonical shared ``warehouse_adapters.py``.

    Data-warehouse / non-DBAPI connectors do not ship a physical
    ``warehouse_adapters.py`` in their version dir. The module lives ONCE at
    ``shared/mcp-connectors/public/warehouse_adapters.py`` and is pulled into
    each image at build time via the Dockerfile's ``COPY --from=shared`` BuildKit
    named context (declared in docker-compose.mcp.yml build.additional_contexts).
    This is the anti-drift design — one adapter, no per-connector copies — used
    by the hand-built warehouse connectors and the generator's
    ``connector_database.py.j2``. Walk up from the connector dir to the
    ``public/`` root to find it; return None if absent.
    """
    for parent in connector_dir.resolve().parents:
        candidate = parent / "warehouse_adapters.py"
        if candidate.is_file():
            return candidate
        if parent.name == "public":
            break
    return None


def _dockerfile_pulls_shared_adapter(versions_dir: Path) -> bool:
    """True when the connector's Dockerfile bundles the shared adapter at build
    time via the ``shared`` named context (``COPY --from=shared
    warehouse_adapters.py``), proving the delegating import resolves at runtime.
    """
    dockerfile = versions_dir / "Dockerfile"
    if not dockerfile.is_file():
        return False
    text = dockerfile.read_text(encoding="utf-8", errors="ignore")
    return "warehouse_adapters.py" in text and "--from=shared" in text


def check(connector_dir: Path) -> CompletenessReport:
    """Inspect ``connector_dir`` and return a CompletenessReport.

    Does not raise — caller decides whether to assert ``passed`` or just
    log the report. Use ``check_or_raise`` for the assert-style behavior.
    """
    connector_dir = Path(connector_dir).resolve()
    metadata = _connector_metadata(connector_dir)
    connector_id = (metadata.get("id") or metadata.get("connector_type") or connector_dir.name).strip()
    version = _resolve_version(connector_dir)
    versions_dir = connector_dir / "versions" / version

    report = CompletenessReport(
        connector_dir=connector_dir,
        connector_id=connector_id,
        version=version,
        passed=True,
    )

    if not connector_dir.is_dir():
        report.passed = False
        report.missing_required.append(str(connector_dir))
        return report

    for fname in _REQUIRED_ROOT_FILES:
        if not (connector_dir / fname).is_file():
            report.missing_required.append(fname)

    if not versions_dir.is_dir():
        report.missing_required.append(f"versions/{version}/")
    else:
        for fname in _REQUIRED_VERSIONED_FILES:
            if not (versions_dir / fname).is_file():
                report.missing_required.append(f"versions/{version}/{fname}")

    # Category-conditional requirement: warehouse / non-DBAPI-database connectors
    # must be able to reach a warehouse adapter. That is satisfied EITHER by a
    # self-contained physical copy in the version dir, OR by delegating to the
    # single canonical shared adapter (public/warehouse_adapters.py) that the
    # Dockerfile pulls in via the `shared` named context. The shared path is the
    # anti-drift design used by both the hand-built warehouse connectors and the
    # generator's connector_database.py.j2 — a physical per-connector copy would
    # reintroduce the very drift this repo eliminated, so it must NOT be required.
    category = (metadata.get("category") or "").strip().lower()
    if category in _WAREHOUSE_CATEGORIES:
        has_versioned_copy = (versions_dir / "warehouse_adapters.py").is_file()
        delegates_to_shared = (
            _shared_warehouse_adapter(connector_dir) is not None
            and _dockerfile_pulls_shared_adapter(versions_dir)
        )
        if not (has_versioned_copy or delegates_to_shared):
            report.missing_protocol_required.append(
                f"versions/{version}/warehouse_adapters.py"
            )

    # OAuth needs no per-connector files: the gateway injects the token into
    # the connection config and the orchestrator refreshes it. A connector
    # never carries an oauth/ copy (test_dead_connector_layers_stay_deleted).

    # Recommended-but-not-required files (versioned dir is the canonical home).
    for fname in _RECOMMENDED_FILES:
        if not (versions_dir / fname).is_file() and not (connector_dir / fname).is_file():
            report.missing_recommended.append(fname)
    if not _has_logo(versions_dir) and not _has_logo(connector_dir):
        report.missing_recommended.append("logo.{svg,png,jpg}")

    report.passed = (
        not report.missing_required and not report.missing_protocol_required
    )
    return report


def check_or_raise(connector_dir: Path) -> CompletenessReport:
    """Run :func:`check` and raise :class:`CompletenessError` on failure.

    Returns the report on success so callers can log warnings about
    recommended-but-missing files.
    """
    report = check(connector_dir)
    if not report.passed:
        details = []
        if report.missing_required:
            details.append("required: " + ", ".join(report.missing_required))
        if report.missing_protocol_required:
            details.append(
                "protocol-required: " + ", ".join(report.missing_protocol_required)
            )
        raise CompletenessError(
            f"Generated connector at {report.connector_dir} is incomplete — "
            + " | ".join(details)
        )
    return report


__all__ = [
    "CompletenessError",
    "CompletenessReport",
    "check",
    "check_or_raise",
]
