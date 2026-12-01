"""
Harness matrix — Tier-1 integration: run the REAL generator over synthetic
specs and assert capability-conformance on the actual detection path.

Unlike ``test_capability_conformance.py`` (which unit-tests the pure derivation
functions), this drives the deterministic spec-first pipeline in-process —
``build_contract_from_spec`` → ``build_rest_spec`` → ``spec.to_metadata_dict()``
— so the architect's own source/destination/mode derivation is checked against
an independent reading of the same raw spec. Offline: inline specs, no network,
no LLM, no Docker.

    docker exec -w /app/src/agents/tool_generator rsync-ai-tool-generator \
        python -m pytest tests/test_harness_matrix.py -q

VERSION: 1.0.0
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from harness.conformance import (  # noqa: E402
    conformance_report,
    expected_capability_from_openapi,
    generated_capability_from_metadata,
)

_BASE_URL = "https://api.example.com/v1"


def _op(params=None):
    op = {"responses": {"200": {"description": "ok"}}}
    if params:
        op["parameters"] = params
    return op


def _spec(paths):
    return {
        "openapi": "3.0.0",
        "info": {"title": "Example", "version": "1.0.0"},
        "servers": [{"url": _BASE_URL}],
        "paths": paths,
    }


# --- synthetic specs spanning the capability axes -------------------------

READ_ONLY = _spec({
    "/widgets": {"get": _op()},
    "/widgets/{id}": {"get": _op()},
})

FULL_CRUD = _spec({
    "/widgets": {"get": _op(), "post": _op()},
    "/widgets/{id}": {"get": _op(), "patch": _op(), "delete": _op()},
})

PAGINATED = _spec({
    "/widgets": {"get": _op(params=[
        {"name": "cursor", "in": "query", "schema": {"type": "string"}},
    ])},
})


async def _generate_metadata(name: str, spec_dict: dict) -> dict:
    """Run the deterministic spec-first pipeline and return the connector's
    generated metadata dict (same path /v1/generate uses for spec-first)."""
    from agents.discoverer import build_contract_from_spec
    from agents.architect_rest import build_rest_spec

    contract = await build_contract_from_spec(
        name, openapi_spec=json.dumps(spec_dict), base_url=_BASE_URL,
    )
    assert contract is not None, "spec-first contract was None (spec not parsed)"
    assert contract.can_generate, "contract.can_generate is False"
    spec = build_rest_spec(contract)
    return spec.to_metadata_dict()


def _conformance(name: str, spec_dict: dict):
    meta = asyncio.run(_generate_metadata(name, spec_dict))
    expected = expected_capability_from_openapi(spec_dict)
    generated = generated_capability_from_metadata(meta)
    return expected, generated, conformance_report(name, expected, generated), meta


class TestRealGenerationConformance:
    def test_read_only_spec_not_flagged_writable(self):
        expected, generated, report, _meta = _conformance("widgets_ro", READ_ONLY)
        assert expected.supports_destination is False
        # The architect must NOT mis-flag a read-only API as a destination.
        assert generated.supports_destination is False, (
            "read-only spec was flagged supports_destination=True"
        )
        assert report.conformance_ok, [f.__dict__ for f in report.findings if not f.ok]

    def test_crud_spec_is_source_and_destination(self):
        expected, generated, report, _meta = _conformance("widgets_crud", FULL_CRUD)
        assert expected.supports_destination is True
        assert generated.supports_source is True
        assert generated.supports_destination is True
        # Architect must not over-claim modes beyond the spec's verbs.
        assert generated.destination_modes <= expected.destination_modes, (
            f"mode overclaim: gen={sorted(generated.destination_modes)} "
            f"exp={sorted(expected.destination_modes)}"
        )
        assert report.conformance_ok, [f.__dict__ for f in report.findings if not f.ok]

    def test_generated_metadata_exposes_capability_flags(self):
        _e, _g, _r, meta = _conformance("widgets_ro", READ_ONLY)
        # The harness depends on these keys existing in generated metadata.
        assert "supports_source" in meta
        assert "supports_destination" in meta
        assert "destination_modes" in meta
