"""
Protocol detector — soft advisor that guesses an API's wire protocol from
URL and docs HTML.

Design principles:
  - READ-ONLY. Never mutates pipeline state. Never raises.
  - Multi-signal scoring with explicit `Evidence` chain.
  - Conservative: if no signal fires, returns REST with low confidence.
    The Discoverer records a guess only at confidence >= 0.5.

Used by:
  - Discoverer `_probe_pipeline` (via `detect_protocol`)

VERSION: 1.0.0
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import List, Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclass
class Evidence:
    """A single signal contributing to the final guess."""
    signal: str            # short tag, e.g. "url_path", "html_openapi_mention"
    protocol: str          # what the signal pointed to: rest|graphql|openapi
    weight: float          # 0..1
    detail: str = ""       # human-readable context


@dataclass
class ProtocolGuess:
    """The detector's verdict.

    `confidence` is the total weight of signals supporting the winning
    protocol, capped at 1.0. `evidence` lists every signal seen so callers
    can show users why we picked what we picked.
    """
    protocol: str
    confidence: float
    evidence: List[Evidence] = field(default_factory=list)


# ---------------------------------------------------------------------------
# URL signals
# ---------------------------------------------------------------------------


_GRAPHQL_PATH_PATTERNS = (
    re.compile(r"/graphql(?:\.json)?(?:/|$)", re.IGNORECASE),
    re.compile(r"/graphiql(?:/|$)", re.IGNORECASE),
    re.compile(r"/api/graph(?:/|$)", re.IGNORECASE),
)
_GRAPHQL_DOCS_PATH_PATTERNS = (
    re.compile(r"/admin-graphql(?:/|$)", re.IGNORECASE),
    re.compile(r"/graphql-api(?:/|$)", re.IGNORECASE),
    re.compile(r"/(?:api|docs)/graphql", re.IGNORECASE),
)
_OPENAPI_HINTS = (
    re.compile(r"/openapi\.(?:json|yaml|yml)$", re.IGNORECASE),
    re.compile(r"/swagger\.(?:json|yaml|yml)$", re.IGNORECASE),
    re.compile(r"/v\d+/swagger", re.IGNORECASE),
)


def detect_from_url(url: Optional[str]) -> List[Evidence]:
    """Scan a URL for protocol hints. Returns 0..N Evidence entries."""
    out: List[Evidence] = []
    if not url:
        return out
    try:
        parsed = urlparse(url)
    except Exception:
        return out

    path = (parsed.path or "")

    for pat in _GRAPHQL_PATH_PATTERNS:
        if pat.search(path):
            out.append(Evidence(
                signal="url_path",
                protocol="graphql",
                weight=0.9,
                detail=f"path matches {pat.pattern!r}",
            ))
            break  # one URL signal is enough

    for pat in _GRAPHQL_DOCS_PATH_PATTERNS:
        if pat.search(path):
            out.append(Evidence(
                signal="docs_path",
                protocol="graphql",
                weight=0.7,
                detail=f"docs path matches {pat.pattern!r}",
            ))
            break

    for pat in _OPENAPI_HINTS:
        if pat.search(path):
            out.append(Evidence(
                signal="url_openapi_file",
                protocol="openapi",
                weight=0.95,
                detail=f"openapi file extension {pat.pattern!r}",
            ))
            break

    return out


# ---------------------------------------------------------------------------
# HTML / SDL signals
# ---------------------------------------------------------------------------


_GRAPHQL_SDL_KEYWORDS = (
    re.compile(r"\btype\s+Query\b"),
    re.compile(r"\btype\s+Mutation\b"),
    re.compile(r"\btype\s+Subscription\b"),
    re.compile(r"\bscalar\s+[A-Z]\w*\b"),
    re.compile(r"\binterface\s+[A-Z]\w*\b"),
    re.compile(r"\bunion\s+[A-Z]\w*\s*="),
    re.compile(r"\benum\s+[A-Z]\w*\s*\{"),
)
_GRAPHQL_QUERY_BLOCK = re.compile(
    r"\b(?:query|mutation|subscription)\s+\w*\s*[\(\{]",
    re.IGNORECASE,
)
_GRAPHQL_INTROSPECTION_TOKEN = re.compile(r"__schema|__typename|__type", re.IGNORECASE)


def detect_from_html(html: Optional[str]) -> List[Evidence]:
    """Scan documentation HTML for SDL or example query patterns.

    Counts unique pattern matches to avoid one repeated keyword spiking the
    score. Caps at 0.7 since HTML content can be present alongside REST docs
    (some pages document both).
    """
    if not html:
        return []

    text = html

    sdl_hits = sum(1 for pat in _GRAPHQL_SDL_KEYWORDS if pat.search(text))
    query_block_count = len(_GRAPHQL_QUERY_BLOCK.findall(text))
    introspection_hits = len(_GRAPHQL_INTROSPECTION_TOKEN.findall(text))

    out: List[Evidence] = []

    if sdl_hits >= 2:
        out.append(Evidence(
            signal="html_sdl",
            protocol="graphql",
            weight=min(0.7, 0.2 + 0.1 * sdl_hits),
            detail=f"{sdl_hits} SDL keyword patterns",
        ))
    if query_block_count >= 3:
        out.append(Evidence(
            signal="html_query_blocks",
            protocol="graphql",
            weight=min(0.6, 0.3 + 0.05 * query_block_count),
            detail=f"{query_block_count} GraphQL operation blocks",
        ))
    if introspection_hits >= 1:
        out.append(Evidence(
            signal="html_introspection_token",
            protocol="graphql",
            weight=0.5,
            detail=f"{introspection_hits} __schema/__type token mentions",
        ))

    # OpenAPI signals in HTML
    if 'openapi' in text.lower() and 'swagger' in text.lower():
        out.append(Evidence(
            signal="html_openapi_mention",
            protocol="openapi",
            weight=0.4,
            detail="page mentions both 'openapi' and 'swagger'",
        ))

    return out


# ---------------------------------------------------------------------------
# Aggregator
# ---------------------------------------------------------------------------


def aggregate(evidences: List[Evidence]) -> ProtocolGuess:
    """Combine per-signal evidences into a single guess.

    Strategy:
      1. Sum weights per protocol (capped at 1.0 each).
      2. Pick the protocol with the highest summed weight.
      3. Confidence = summed weight of the winner, capped at 1.0.
      4. If no signals fire → REST @ 0.0 confidence (asks user).

    Conflicting signals (e.g., both REST and GraphQL evidence) are handled
    by majority weight; this is rare in practice but covered by tests.
    """
    if not evidences:
        return ProtocolGuess(protocol="rest", confidence=0.0, evidence=[])

    totals: dict[str, float] = {}
    for ev in evidences:
        totals[ev.protocol] = min(1.0, totals.get(ev.protocol, 0.0) + ev.weight)

    if not totals:
        return ProtocolGuess(protocol="rest", confidence=0.0, evidence=evidences)

    winner = max(totals.items(), key=lambda kv: kv[1])
    return ProtocolGuess(
        protocol=winner[0],
        confidence=round(winner[1], 3),
        evidence=evidences,
    )


# ---------------------------------------------------------------------------
# Public combined entry point
# ---------------------------------------------------------------------------


def detect_protocol(
    url: Optional[str] = None,
    html: Optional[str] = None,
    extra_evidence: Optional[List[Evidence]] = None,
) -> ProtocolGuess:
    """Combine URL + HTML signals into a guess. Synchronous, no I/O."""
    evidences: List[Evidence] = []
    evidences.extend(detect_from_url(url))
    evidences.extend(detect_from_html(html))
    if extra_evidence:
        evidences.extend(extra_evidence)
    return aggregate(evidences)
