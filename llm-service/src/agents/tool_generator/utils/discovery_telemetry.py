"""
Discovery telemetry — emits OTEL spans + structured logs for each
GenerationContract built or updated.

Used by the Discoverer to record:
  - Per-dimension fact confidence + source (one attribute per dimension)
  - Total elapsed time
  - Refusal reason if any
  - Number of open questions
  - Vendor / variant if matched

Aggregating these in Grafana lets us track:
  - Detection accuracy by source (vendor_yaml vs heuristic vs introspection)
  - Refusal rate by api_name (which vendors hallucinate vs work cleanly)
  - "How many sessions reach can_generate=true on the first POST?"

The module is a thin wrapper around the existing OpenTelemetry tracer so
test environments without OTEL fall back to no-op behaviour.

VERSION: 1.0.0
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Lifecycle counters (audit item #11)
# ---------------------------------------------------------------------------
# Discovery sessions move through this lifecycle:
#   created  →  confirmed  →  generated
# Or they're abandoned at any step (TTL expires, user navigates away).
#
# We can't emit Prometheus metrics without adding a runtime dep, but a
# process-local Counter is enough to power a /metrics endpoint and the
# eval harness can read it directly. Abandonment is derived as:
#     abandoned = created - confirmed - generated - deleted
# This avoids fragile Redis keyspace-notification plumbing while still
# giving operators a clear funnel.
_LIFECYCLE_COUNTS: Dict[str, int] = {
    "created": 0,
    "confirmed": 0,
    "generated": 0,
    "deleted": 0,
}
_LIFECYCLE_LOCK = threading.Lock()

VALID_LIFECYCLE_STATES = frozenset(_LIFECYCLE_COUNTS.keys())


def increment_lifecycle(state: str) -> None:
    """Increment a discovery-session lifecycle counter.

    `state` must be one of: created, confirmed, generated, deleted.
    Silently ignored otherwise (defensive — callers may pass strings).
    """
    if state not in VALID_LIFECYCLE_STATES:
        logger.debug("increment_lifecycle ignored unknown state=%r", state)
        return
    with _LIFECYCLE_LOCK:
        _LIFECYCLE_COUNTS[state] += 1


def get_lifecycle_counts() -> Dict[str, int]:
    """Return a snapshot of lifecycle counters + derived 'abandoned'."""
    with _LIFECYCLE_LOCK:
        snap = dict(_LIFECYCLE_COUNTS)
    # Derive abandonment from the funnel. Negative means upstream out-of-
    # order calls (e.g., confirm without create) — surface as zero so the
    # metric never goes negative on a dashboard.
    abandoned = snap["created"] - snap["confirmed"] - snap["generated"] - snap["deleted"]
    snap["abandoned"] = max(0, abandoned)
    return snap


def _tracer():
    """Lazy import to keep unit tests offline."""
    try:
        from opentelemetry import trace
        return trace.get_tracer("tool-generator.discovery")
    except Exception:
        return None


@contextmanager
def discovery_span(operation: str, **attrs: Any) -> Iterator[Optional[Any]]:
    """Open an OTEL span if the tracer is available; otherwise no-op.

    `operation` is one of: 'start', 'confirm', 'probe', 'introspection'.
    `attrs` become span attributes (and are also emitted in a structured
    log so plain stdout shows the same data).
    """
    tracer = _tracer()
    started = time.perf_counter()
    if tracer is None:
        # Structured log fallback so tests + dev see something
        logger.info("discovery.%s start %s", operation, _stringify(attrs))
        try:
            yield None
        finally:
            elapsed = (time.perf_counter() - started) * 1000
            logger.info("discovery.%s end elapsed_ms=%.2f", operation, elapsed)
        return

    with tracer.start_as_current_span(f"discovery.{operation}") as span:
        for k, v in attrs.items():
            try:
                span.set_attribute(k, _attr_safe(v))
            except Exception:
                pass
        try:
            yield span
        finally:
            elapsed = (time.perf_counter() - started) * 1000
            try:
                span.set_attribute("elapsed_ms", round(elapsed, 2))
            except Exception:
                pass


def record_contract_state(span: Any, contract: Any) -> None:
    """Annotate a span with summary attributes from a GenerationContract."""
    if span is None:
        return
    try:
        span.set_attribute("contract.api_name", contract.api_name)
        span.set_attribute("contract.session_id", contract.session_id)
        span.set_attribute("contract.can_generate", bool(contract.can_generate))
        if contract.refusal_reason:
            span.set_attribute("contract.refusal_reason", contract.refusal_reason[:200])
        span.set_attribute("contract.questions_count", len(contract.questions or []))

        # Per-dimension confidence + source (flattened so they're queryable)
        for dim, fact in (contract.facts or {}).items():
            dim_name = getattr(dim, "value", str(dim))
            try:
                span.set_attribute(f"fact.{dim_name}.source", str(fact.source.value))
                span.set_attribute(f"fact.{dim_name}.confidence", round(float(fact.confidence), 3))
                span.set_attribute(f"fact.{dim_name}.is_present", bool(fact.is_present))
            except Exception:
                continue
    except Exception as e:
        logger.debug("record_contract_state failed: %s", e)


def _attr_safe(v: Any) -> Any:
    """Coerce attribute value to types OTEL accepts (str/int/float/bool/list)."""
    if isinstance(v, (str, int, float, bool)):
        return v
    if v is None:
        return ""
    if isinstance(v, (list, tuple)):
        return [_attr_safe(x) for x in v if isinstance(x, (str, int, float, bool))]
    return str(v)


def _stringify(d: Dict[str, Any]) -> str:
    return " ".join(f"{k}={_attr_safe(v)!r}" for k, v in d.items())
