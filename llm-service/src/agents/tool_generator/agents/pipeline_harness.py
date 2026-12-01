"""
Phase 13e — pipeline harness.

A thin orchestrator stand-in that runs source→destination data flow in
process. Lets us prove the *contract* between generated connectors and
any data-warehouse destination without spinning up Docker containers.

What it proves
  - The generated connector's `export()` returns rows in a shape that
    matches the destination's `import_data()` expectation
  - The runtime auth dispatcher (Phase 12) formats requests correctly
  - Rows survive the source → destination handoff (no field loss/coercion)
  - The destination interface is generic: same harness drives postgres,
    mysql, redshift, bigquery, snowflake — any MCP destination connector

What it doesn't do
  - Spawn Docker containers (orchestrator's ServerManager handles that)
  - Implement retry/backoff/HITL — that's the executor agent's job
  - Run the planner — destination + operation are explicit inputs

Used by:
  - Phase 13e e2e tests (mock source → in-process destination assertion)
  - Future smoke tests against real warehouses (gated by env vars)

VERSION: 1.0.0
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Protocol

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Adapter protocols
# ---------------------------------------------------------------------------


class SourceAdapter(Protocol):
    """The minimum surface a generated connector exposes for data export.

    Matches the generated GraphQL connector's `export()` signature exactly,
    so a fresh-built connector can be passed in directly with no shim.
    """
    def export(
        self,
        operation_name: str,
        variables: Optional[Dict[str, Any]] = None,
        config: Optional[Dict[str, Any]] = None,
    ) -> Any:
        ...


class DestinationAdapter(Protocol):
    """The minimum surface a destination connector exposes for data import.

    `import_data` accepts a list of row-dicts; returns an `ImportResult`-like
    object with `written` + `failed` + `errors` attributes (matches the
    generated graphql connector and built-in destinations like postgres).
    """
    def import_data(
        self,
        target: str,
        records: List[Dict[str, Any]],
        config: Optional[Dict[str, Any]] = None,
    ) -> Any:
        ...


# ---------------------------------------------------------------------------
# Result type
# ---------------------------------------------------------------------------


@dataclass
class PipelineRunResult:
    """Outcome of a single source→destination flow."""
    success: bool
    rows_read: int
    rows_written: int
    rows_failed: int
    elapsed_ms: int
    errors: List[str] = field(default_factory=list)
    sample_row: Optional[Dict[str, Any]] = None     # first row, for assertion convenience


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def run_pipeline(
    *,
    source: SourceAdapter,
    source_op: str,
    source_variables: Optional[Dict[str, Any]] = None,
    source_config: Optional[Dict[str, Any]] = None,
    destination: DestinationAdapter,
    destination_target: str,
    destination_config: Optional[Dict[str, Any]] = None,
    transformer: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
) -> PipelineRunResult:
    """Run one source→destination flow.

    Steps:
      1. Call source.export(...) → ExportResult-like (has .rows)
      2. Optional transformer step (e.g. flatten / rename / filter)
      3. Call destination.import_data(target, rows) → ImportResult-like

    Failures are captured into PipelineRunResult.errors instead of raising,
    so a single failed run doesn't abort a test sweep over multiple
    destinations.
    """
    started = time.perf_counter()
    errors: List[str] = []
    rows: List[Dict[str, Any]] = []

    # 1. Source extract
    try:
        # Support both calling conventions:
        #   New (GraphQL connectors, PR #14+): export(params: Dict)
        #   Legacy (DB connectors): export(operation, variables=..., config=...)
        try:
            export_result = source.export({
                "operation_name": source_op,
                "table": source_op,
                "variables": source_variables or {},
                "config": source_config or {},
            })
        except TypeError:
            export_result = source.export(
                source_op,
                variables=source_variables or {},
                config=source_config or {},
            )
        # Detect connector-level error response: {"success": False, "error": "..."}
        # These must be treated as failures, not silently written as data rows.
        if isinstance(export_result, dict) and export_result.get("success") is False:
            err_msg = export_result.get("error") or "source export returned success=False"
            raise RuntimeError(err_msg)
        rows = _coerce_rows(export_result)
    except Exception as e:
        logger.exception("pipeline_harness: source.export failed")
        errors.append(f"source: {e}")
        return PipelineRunResult(
            success=False,
            rows_read=0,
            rows_written=0,
            rows_failed=0,
            elapsed_ms=int((time.perf_counter() - started) * 1000),
            errors=errors,
        )

    rows_read = len(rows)
    sample = rows[0] if rows else None

    # 2. Optional transform
    if transformer is not None:
        try:
            rows = transformer(rows)
        except Exception as e:
            logger.exception("pipeline_harness: transformer failed")
            errors.append(f"transformer: {e}")
            return PipelineRunResult(
                success=False,
                rows_read=rows_read,
                rows_written=0,
                rows_failed=0,
                elapsed_ms=int((time.perf_counter() - started) * 1000),
                errors=errors,
                sample_row=sample,
            )

    # 3. Destination load
    try:
        import_result = destination.import_data(
            destination_target,
            rows,
            config=destination_config or {},
        )
        succeeded = int(getattr(import_result, "written", getattr(import_result, "succeeded", len(rows))))
        failed = int(getattr(import_result, "failed", 0))
        for err_item in (getattr(import_result, "errors", []) or []):
            errors.append(f"destination: {getattr(err_item, 'message', getattr(err_item, 'error', str(err_item)))}")
    except Exception as e:
        logger.exception("pipeline_harness: destination.import_data failed")
        errors.append(f"destination: {e}")
        return PipelineRunResult(
            success=False,
            rows_read=rows_read,
            rows_written=0,
            rows_failed=rows_read,
            elapsed_ms=int((time.perf_counter() - started) * 1000),
            errors=errors,
            sample_row=sample,
        )

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    overall_success = failed == 0 and len(errors) == 0
    logger.info(
        "pipeline_harness: %s rows_read=%d written=%d failed=%d in %dms",
        "✅ success" if overall_success else "❌ partial",
        rows_read, succeeded, failed, elapsed_ms,
    )
    return PipelineRunResult(
        success=overall_success,
        rows_read=rows_read,
        rows_written=succeeded,
        rows_failed=failed,
        elapsed_ms=elapsed_ms,
        errors=errors,
        sample_row=sample,
    )


def _coerce_rows(export_result: Any) -> List[Dict[str, Any]]:
    """Tolerant extractor that handles all shapes the source might return.

    Real connectors return ExportResult{rows, total, errors}. Some return
    a bare list of dicts. Some return a single dict (mistakenly). Tolerate
    all three so the harness doesn't break on minor variations.
    """
    if export_result is None:
        return []
    if isinstance(export_result, list):
        return [r for r in export_result if isinstance(r, dict)]
    if isinstance(export_result, dict):
        # New API: {"data": [...], "row_count": N, ...} or {"records": [...], ...}
        for key in ("data", "records", "rows"):
            v = export_result.get(key)
            if isinstance(v, list):
                return [r for r in v if isinstance(r, dict)]
        # Legacy: single-object response — wrap in list
        return [export_result]
    rows = getattr(export_result, "rows", None)
    if isinstance(rows, list):
        return [r for r in rows if isinstance(r, dict)]
    return []


# ---------------------------------------------------------------------------
# In-memory destination — generic warehouse stand-in for tests
# ---------------------------------------------------------------------------


class InMemoryDestination:
    """A lightweight destination that records writes per target.

    Used by Phase 13e tests as a stand-in for any data warehouse. The
    contract it implements (import_data → ImportResult-like) is the same
    one PostgreSQL / MySQL / Redshift / BigQuery / Snowflake connectors
    implement, so a passing test against this proves the source connector
    produces output that any of them would accept.

    Tracks per-target row history so tests can assert on what landed.
    """

    def __init__(self, *, fail_predicate: Optional[Callable[[Dict[str, Any]], bool]] = None):
        self._tables: Dict[str, List[Dict[str, Any]]] = {}
        self._fail_predicate = fail_predicate

    def import_data(
        self,
        target: str,
        records: List[Dict[str, Any]],
        config: Optional[Dict[str, Any]] = None,
    ):
        """Append records to `target` table; respect fail_predicate per row."""
        bucket = self._tables.setdefault(target, [])
        succeeded = 0
        errors: List[Dict[str, Any]] = []
        for idx, record in enumerate(records or []):
            if not isinstance(record, dict):
                errors.append({"index": idx, "error": "row not a dict"})
                continue
            if self._fail_predicate and self._fail_predicate(record):
                errors.append({"index": idx, "error": "fail_predicate matched"})
                continue
            bucket.append(record)
            succeeded += 1

        return _ImportResult(written=succeeded, failed=len(errors), errors=errors)

    def rows_written(self, target: str) -> List[Dict[str, Any]]:
        return list(self._tables.get(target, []))

    def total_rows(self) -> int:
        return sum(len(v) for v in self._tables.values())

    def reset(self) -> None:
        self._tables.clear()


@dataclass
class _ImportResult:
    written: int
    failed: int
    errors: List[Dict[str, Any]] = field(default_factory=list)
