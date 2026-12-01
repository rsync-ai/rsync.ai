"""
Capability-conformance core.

Independently derives a connector's *capability* — whether it can act as a
source, a destination, which destination modes, and whether it paginates —
straight from the raw machine-readable contract (an OpenAPI dict or a GraphQL
introspection result), using **zero** generator code. It then compares that
independent derivation against the connector's generated ``metadata.json`` and
reports per-assertion findings.

Why a second, independent derivation? "gold + compiles" hides runtime defects
(MEMORY): a read-only API can be mis-flagged writable, dead ``upsert``/``delete``
modes can be advertised, a paginating collection can be emitted as a single-page
source. Re-using the architect's own logic to "check" the architect would be
circular — so this module re-derives capability from first principles and
asserts the two agree.

Severity tiers used by :func:`conformance_report`:
  * ``conformance`` — a real mismatch; fails the gate (A6 source, A7 destination,
    A8 mode-overclaim).
  * ``advisory``    — a documented known-gap or weak signal; WARN only, never
    flakes the gate (dead modes per the orchestrator, A9 pagination drift).

Pure / dependency-light: only the standard library. No network, no Docker, no
generator pipeline import.

VERSION: 1.0.0
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Set

# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

# HTTP write verb -> destination mode.
_WRITE_VERB_MODE: Dict[str, str] = {
    "post": "append",
    "put": "upsert",
    "patch": "upsert",
    "delete": "delete",
}

_HTTP_METHODS = {"get", "head", "options", "trace"} | set(_WRITE_VERB_MODE)

# Query-parameter names that signal a paginated collection (lowercased).
_PAGINATION_PARAM_HINTS: Set[str] = {
    "page", "page_token", "pagetoken", "page_number", "pagenumber",
    "page_size", "pagesize", "per_page", "perpage",
    "cursor", "page_cursor", "next_cursor", "continuation_token",
    "after", "before", "starting_after", "ending_before",
    "offset", "skip", "next", "next_page", "next_page_token",
    "page[after]", "page[number]", "page[size]", "page[cursor]",
}

# Response-body property names that signal pagination (lowercased).
_PAGINATION_RESPONSE_HINTS: Set[str] = {
    "next", "next_cursor", "next_page", "next_page_token", "cursor",
    "has_more", "paging", "pagination", "page_info", "pageinfo", "links",
}

# GraphQL mutation-name keyword -> destination mode (substring match, lowercased).
_GQL_MODE_KEYWORDS = (
    ("delete", "delete"), ("remove", "delete"), ("destroy", "delete"),
    ("archive", "delete"), ("drop", "delete"),
    ("create", "append"), ("add", "append"), ("insert", "append"),
    ("append", "append"),
    ("update", "upsert"), ("upsert", "upsert"), ("set", "upsert"),
    ("edit", "upsert"), ("modify", "upsert"), ("change", "upsert"),
)


# ---------------------------------------------------------------------------
# Capability
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Capability:
    """A connector's data-movement capability."""

    supports_source: bool
    supports_destination: bool
    destination_modes: frozenset
    paginates: bool


def _coerce_modes(modes: Iterable[str]) -> frozenset:
    return frozenset(str(m).strip().lower() for m in (modes or []) if str(m).strip())


# ---------------------------------------------------------------------------
# Independent derivation — OpenAPI
# ---------------------------------------------------------------------------

def _param_names(params: Iterable[Dict[str, Any]]) -> Set[str]:
    out: Set[str] = set()
    for p in params or []:
        if isinstance(p, dict):
            name = p.get("name")
            if isinstance(name, str):
                out.add(name.strip().lower())
    return out


def _response_property_names(operation: Dict[str, Any]) -> Set[str]:
    names: Set[str] = set()
    responses = operation.get("responses") or {}
    for _status, body in responses.items():
        if not isinstance(body, dict):
            continue
        content = body.get("content") or {}
        for _ctype, media in content.items():
            if not isinstance(media, dict):
                continue
            schema = media.get("schema") or {}
            props = schema.get("properties") or {}
            for key in props:
                names.add(str(key).strip().lower())
    return names


def expected_capability_from_openapi(spec: Dict[str, Any]) -> Capability:
    """Derive capability directly from a raw OpenAPI/Swagger document.

    * source       — any path exposes a GET
    * destination  — any path exposes a POST/PUT/PATCH/DELETE
    * modes        — POST→append, PUT/PATCH→upsert, DELETE→delete
    * paginates    — any GET declares a pagination query param (op- or
                     path-level), or a GET response body carries a pagination
                     property (cursor/next/has_more/...)
    """
    paths = (spec or {}).get("paths") or {}

    has_get = False
    modes: Set[str] = set()
    paginates = False

    for _path, item in paths.items():
        if not isinstance(item, dict):
            continue
        path_level_params = item.get("parameters") or []
        for method, operation in item.items():
            m = method.lower()
            if m not in _HTTP_METHODS or not isinstance(operation, dict):
                continue
            if m == "get":
                has_get = True
                if not paginates:
                    merged = list(path_level_params) + list(operation.get("parameters") or [])
                    if _param_names(merged) & _PAGINATION_PARAM_HINTS:
                        paginates = True
                    elif _response_property_names(operation) & _PAGINATION_RESPONSE_HINTS:
                        paginates = True
            elif m in _WRITE_VERB_MODE:
                modes.add(_WRITE_VERB_MODE[m])

    return Capability(
        supports_source=has_get,
        supports_destination=bool(modes),
        destination_modes=frozenset(modes),
        paginates=paginates,
    )


# ---------------------------------------------------------------------------
# Independent derivation — GraphQL
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Generated side — read the connector's own metadata.json
# ---------------------------------------------------------------------------

def generated_capability_from_metadata(metadata: Dict[str, Any]) -> Capability:
    """Read the capability the *generated* connector advertises in its
    ``metadata.json`` dict."""
    meta = metadata or {}

    paginates = False
    top = meta.get("pagination_type")
    if isinstance(top, str) and top.strip().lower() not in ("", "none"):
        paginates = True
    for r in meta.get("resources") or []:
        if not isinstance(r, dict):
            continue
        pt = r.get("pagination_type")
        if isinstance(pt, str) and pt.strip().lower() not in ("", "none"):
            paginates = True
            break

    return Capability(
        supports_source=bool(meta.get("supports_source")),
        supports_destination=bool(meta.get("supports_destination")),
        destination_modes=_coerce_modes(meta.get("destination_modes")),
        paginates=paginates,
    )


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Finding:
    assertion: str
    expected: Any
    generated: Any
    ok: bool
    severity: str  # "hard" | "conformance" | "advisory"


@dataclass
class ConformanceReport:
    connector: str
    findings: List[Finding] = field(default_factory=list)

    @property
    def conformance_ok(self) -> bool:
        """True iff every hard/conformance finding passes (advisory ignored)."""
        return all(
            f.ok for f in self.findings if f.severity in ("hard", "conformance")
        )

    @property
    def advisory_failures(self) -> List[Finding]:
        return [f for f in self.findings if f.severity == "advisory" and not f.ok]

    def summary(self) -> str:
        status = "PASS" if self.conformance_ok else "FAIL"
        warns = len(self.advisory_failures)
        return f"{self.connector}: {status}" + (f" (+{warns} warn)" if warns else "")


def conformance_report(
    connector: str,
    expected: Capability,
    generated: Capability,
    *,
    dead_modes: Set[str] | None = None,
) -> ConformanceReport:
    """Compare an independently-derived ``expected`` capability against the
    connector's ``generated`` capability.

    ``dead_modes`` names destination modes that the orchestrator cannot route
    today (e.g. ``upsert``/``delete`` per ``mcp/client.go``); when the connector
    advertises one, it is surfaced as an *advisory* warning rather than a hard
    failure — the connector is conformant with the docs, the runtime just hasn't
    caught up.
    """
    dead = {m.lower() for m in (dead_modes or set())}
    findings: List[Finding] = []

    # A6 — source flag matches the docs.
    findings.append(Finding(
        "supports_source", expected.supports_source, generated.supports_source,
        expected.supports_source == generated.supports_source, "conformance",
    ))

    # A7 — destination flag matches the docs.
    findings.append(Finding(
        "supports_destination", expected.supports_destination,
        generated.supports_destination,
        expected.supports_destination == generated.supports_destination,
        "conformance",
    ))

    # A8 — advertised modes must not exceed what the docs' verbs support
    # (under-claiming is acceptable; over-claiming is a real defect).
    overclaim = generated.destination_modes - expected.destination_modes
    findings.append(Finding(
        "destination_modes",
        sorted(expected.destination_modes), sorted(generated.destination_modes),
        not overclaim, "conformance",
    ))

    # A8b — advisory: advertised-but-dead modes (real per docs, unroutable today).
    for mode in sorted(generated.destination_modes & dead):
        findings.append(Finding(
            "dead_destination_mode", "routable", mode, False, "advisory",
        ))

    # A9 — advisory: docs paginate but the connector did not emit pagination.
    pagination_ok = (not expected.paginates) or generated.paginates
    findings.append(Finding(
        "pagination", expected.paginates, generated.paginates,
        pagination_ok, "advisory",
    ))

    return ConformanceReport(connector=connector, findings=findings)
