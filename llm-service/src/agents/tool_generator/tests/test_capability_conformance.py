"""
Capability-conformance core — Tier-1 unit tests.

The differentiator of the connector test harness: independently derive a
connector's *capability* (source / destination / destination-modes /
pagination) straight from the raw machine-readable contract (OpenAPI dict or
GraphQL introspection), with ZERO reuse of generator code, then assert the
generated connector's metadata matches that independent derivation.

This catches the class of bug "gold+compiles hides runtime defects" (MEMORY):
a read-only API mis-flagged writable, dead upsert/delete modes advertised, a
paginating collection emitted as a single-page source, etc.

Pure functions only — no network, no Docker, no generator pipeline. Runs in the
`rsync-ai-tool-generator` container:

    docker exec -w /app/src/agents/tool_generator rsync-ai-tool-generator \
        python -m pytest tests/test_capability_conformance.py -q

VERSION: 1.0.0
"""

from __future__ import annotations

import os
import sys

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # .../tool_generator
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from harness.conformance import (
    Capability,
    conformance_report,
    expected_capability_from_openapi,
    generated_capability_from_metadata,
)


# ---------------------------------------------------------------------------
# Helpers — minimal OpenAPI specs
# ---------------------------------------------------------------------------

def _op(params=None, response_props=None):
    op = {"responses": {"200": {"description": "ok"}}}
    if params:
        op["parameters"] = params
    if response_props is not None:
        op["responses"]["200"]["content"] = {
            "application/json": {
                "schema": {"type": "object", "properties": response_props}
            }
        }
    return op


def _spec(paths):
    return {"openapi": "3.0.0", "info": {"title": "t", "version": "1"}, "paths": paths}


# ---------------------------------------------------------------------------
# expected_capability_from_openapi
# ---------------------------------------------------------------------------

class TestExpectedFromOpenAPI:
    def test_read_only_is_source_not_destination(self):
        spec = _spec({
            "/widgets": {"get": _op()},
            "/widgets/{id}": {"get": _op()},
        })
        cap = expected_capability_from_openapi(spec)
        assert cap.supports_source is True
        assert cap.supports_destination is False
        assert cap.destination_modes == frozenset()

    def test_post_yields_append(self):
        spec = _spec({"/widgets": {"get": _op(), "post": _op()}})
        cap = expected_capability_from_openapi(spec)
        assert cap.supports_destination is True
        assert cap.destination_modes == frozenset({"append"})

    def test_full_crud_yields_all_modes(self):
        spec = _spec({
            "/widgets": {"get": _op(), "post": _op()},
            "/widgets/{id}": {"get": _op(), "put": _op(), "delete": _op()},
        })
        cap = expected_capability_from_openapi(spec)
        assert cap.supports_destination is True
        assert cap.destination_modes == frozenset({"append", "upsert", "delete"})

    def test_patch_is_upsert(self):
        spec = _spec({"/widgets/{id}": {"patch": _op()}})
        cap = expected_capability_from_openapi(spec)
        assert cap.destination_modes == frozenset({"upsert"})

    def test_pagination_param_detected(self):
        spec = _spec({"/widgets": {"get": _op(params=[
            {"name": "cursor", "in": "query", "schema": {"type": "string"}},
        ])}})
        assert expected_capability_from_openapi(spec).paginates is True

    def test_path_level_pagination_param_detected(self):
        # Parameters declared at the path level apply to every operation.
        spec = _spec({"/widgets": {
            "parameters": [{"name": "page", "in": "query", "schema": {"type": "integer"}}],
            "get": _op(),
        }})
        assert expected_capability_from_openapi(spec).paginates is True

    def test_pagination_response_hint_detected(self):
        spec = _spec({"/widgets": {"get": _op(response_props={
            "data": {"type": "array"},
            "next_cursor": {"type": "string"},
        })}})
        assert expected_capability_from_openapi(spec).paginates is True

    def test_no_pagination(self):
        spec = _spec({"/widgets": {"get": _op(params=[
            {"name": "category", "in": "query", "schema": {"type": "string"}},
        ])}})
        assert expected_capability_from_openapi(spec).paginates is False

    def test_empty_spec_is_inert(self):
        cap = expected_capability_from_openapi(_spec({}))
        assert cap == Capability(False, False, frozenset(), False)

    def test_methods_are_case_insensitive(self):
        spec = _spec({"/widgets": {"GET": _op(), "POST": _op()}})
        cap = expected_capability_from_openapi(spec)
        assert cap.supports_source is True
        assert cap.destination_modes == frozenset({"append"})


# ---------------------------------------------------------------------------
# generated_capability_from_metadata
# ---------------------------------------------------------------------------

class TestGeneratedFromMetadata:
    def test_reads_flags_and_modes(self):
        meta = {
            "supports_source": True,
            "supports_destination": True,
            "destination_modes": ["append", "upsert"],
        }
        cap = generated_capability_from_metadata(meta)
        assert cap.supports_source is True
        assert cap.supports_destination is True
        assert cap.destination_modes == frozenset({"append", "upsert"})

    def test_paginates_from_resource_pagination_type(self):
        meta = {
            "supports_source": True,
            "supports_destination": False,
            "destination_modes": [],
            "resources": [
                {"name": "widgets", "pagination_type": "cursor"},
                {"name": "kinds", "pagination_type": "none"},
            ],
        }
        assert generated_capability_from_metadata(meta).paginates is True

    def test_no_pagination_when_all_none(self):
        meta = {
            "supports_source": True,
            "supports_destination": False,
            "destination_modes": [],
            "resources": [{"name": "widgets", "pagination_type": "none"}],
        }
        assert generated_capability_from_metadata(meta).paginates is False

    def test_missing_keys_default_safe(self):
        cap = generated_capability_from_metadata({})
        assert cap == Capability(False, False, frozenset(), False)


# ---------------------------------------------------------------------------
# conformance_report — the equality assertions (A6/A7/A8/A9)
# ---------------------------------------------------------------------------

class TestConformanceReport:
    def _cap(self, src=True, dst=False, modes=(), pg=False):
        return Capability(src, dst, frozenset(modes), pg)

    def test_matching_capability_passes(self):
        exp = self._cap(dst=True, modes=("append",))
        gen = self._cap(dst=True, modes=("append",))
        rep = conformance_report("widgetapi", exp, gen)
        assert rep.conformance_ok is True
        assert all(f.ok for f in rep.findings if f.severity in ("hard", "conformance"))

    def test_destination_overclaim_fails_conformance(self):
        # Docs are read-only, but the generator flagged it writable.
        exp = self._cap(dst=False)
        gen = self._cap(dst=True, modes=("append",))
        rep = conformance_report("widgetapi", exp, gen)
        assert rep.conformance_ok is False
        bad = [f for f in rep.findings if f.assertion == "supports_destination"]
        assert bad and bad[0].ok is False

    def test_source_mismatch_fails_conformance(self):
        exp = self._cap(src=True)
        gen = self._cap(src=False)
        rep = conformance_report("widgetapi", exp, gen)
        assert rep.conformance_ok is False

    def test_mode_overclaim_fails_conformance(self):
        # Generator advertises a mode the docs don't support.
        exp = self._cap(dst=True, modes=("append",))
        gen = self._cap(dst=True, modes=("append", "delete"))
        rep = conformance_report("widgetapi", exp, gen)
        modes_f = [f for f in rep.findings if f.assertion == "destination_modes"]
        assert modes_f and modes_f[0].ok is False
        assert rep.conformance_ok is False

    def test_dead_modes_are_advisory_not_conformance_failure(self):
        # upsert/delete are real per the docs but DEAD in the orchestrator
        # (mcp/client.go aliases upsert->import_data, no delete route).
        exp = self._cap(dst=True, modes=("append", "upsert", "delete"))
        gen = self._cap(dst=True, modes=("append", "upsert", "delete"))
        rep = conformance_report(
            "widgetapi", exp, gen, dead_modes={"upsert", "delete"},
        )
        # Conformance still passes (modes match the docs) ...
        assert rep.conformance_ok is True
        # ... but the dead modes are surfaced as advisory warnings.
        adv = rep.advisory_failures
        assert any(f.assertion == "dead_destination_mode" for f in adv)

    def test_missing_pagination_is_advisory_warn_not_failure(self):
        # Docs paginate but the connector emitted a single-page source: WARN,
        # do not flake the gate (A9/A10 are advisory).
        exp = self._cap(pg=True)
        gen = self._cap(pg=False)
        rep = conformance_report("widgetapi", exp, gen)
        assert rep.conformance_ok is True
        assert any(
            f.assertion == "pagination" and not f.ok for f in rep.advisory_failures
        )
