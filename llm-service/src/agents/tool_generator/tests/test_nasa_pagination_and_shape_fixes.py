"""Generator-side regressions for the NASA APOD real-data E2E (tool-generator
campaign). Two spec-first accuracy fixes surfaced by generating from NASA's real
published OpenAPI (APIs.guru nasa.gov/apod) and running the full pipeline:

Finding C (architect_rest._resource_from_spec_endpoints) — when the list op
declares NO pagination params at all, the architect must NOT fabricate a
``limit`` query param. Injecting an undeclared ``limit=100`` makes strict APIs
reject the request (NASA APOD → HTTP 400 "incorrect field passed"). Since the
2026-10-04 real-SaaS round (test_gen_saas_realdata_20261004.py S2) the same holds
when pagination IS declared but no page-size param is: an invented ``limit`` made
ClickUp's 20-row page look like the last one.

Finding D (openapi_discovery._infer_record_shape) — a degenerate/opaque array
response (spec types the 2xx as an array but the item schema carries no shape:
NASA's items:{"x-thing":"ok"}) is untrustworthy: the endpoint may actually return
a SINGLE object. Flag ``record_is_object`` so the runtime wraps a bare-object 2xx
as one row instead of silently yielding 0 rows. A well-typed array is left alone.
"""
from __future__ import annotations

import os
import sys

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

# Dual collection conventions (rootdir=tool_generator vs rootdir=src) — mirrors
# test_gen_coldreview_fixes.py.
try:
    from utils.openapi_discovery import _infer_record_shape  # noqa: E402
    from agents.architect_rest import _resource_from_spec_endpoints  # noqa: E402
except ModuleNotFoundError:  # rootdir=src (CI full lane)
    from agents.tool_generator.utils.openapi_discovery import (  # noqa: E402
        _infer_record_shape,
    )
    from agents.tool_generator.agents.architect_rest import (  # noqa: E402
        _resource_from_spec_endpoints,
    )


def _resp(schema):
    return {"200": {"content": {"application/json": {"schema": schema}}}}


# --------------------------------------------------------------------------- #
# Finding C — undeclared limit is not fabricated; inferred pagination keeps it
# --------------------------------------------------------------------------- #
def test_no_pagination_declared_emits_empty_limit_param():
    # NASA /apod: GET declares no pagination params → pagination_hint is {}.
    rc = _resource_from_spec_endpoints("/apod", {"GET": {"path": "/apod"}})
    assert rc is not None
    assert rc.limit_param == "", f"expected empty limit_param, got {rc.limit_param!r}"
    # Pagination TYPE default is intentionally unchanged (cursor auto-discovery);
    # only the fabricated limit is suppressed.
    assert rc.pagination_type == "cursor"


def test_declared_offset_and_limit_keeps_limit_param():
    rc = _resource_from_spec_endpoints("/things", {"GET": {
        "path": "/things",
        "pagination_hint": {"pagination_type": "offset",
                            "pagination_param": "offset", "limit_param": "limit"},
    }})
    assert rc.pagination_type == "offset"
    assert rc.limit_param == "limit"


def test_declared_pagination_without_declared_limit_invents_no_limit():
    # Offset declared, no page-size param: the API's page size is its own, so no
    # `limit` is sent (was the idiomatic "limit" until 2026-10-04 — an API that
    # ignores it serves a shorter page, which the runtime read as the end).
    rc = _resource_from_spec_endpoints("/things", {"GET": {
        "path": "/things",
        "pagination_hint": {"pagination_type": "offset", "pagination_param": "offset"},
    }})
    assert rc.limit_param == ""


# --------------------------------------------------------------------------- #
# Finding D — opaque array flags record_is_object; well-typed array does not
# --------------------------------------------------------------------------- #
def test_opaque_array_response_flags_record_is_object():
    out = _infer_record_shape({}, _resp({"type": "array", "items": {"x-thing": "ok"}}))
    assert out.get("response_data_key", "") == ""
    assert out.get("record_is_object") is True, f"got {out!r}"


def test_well_typed_array_response_is_not_flagged():
    out = _infer_record_shape({}, _resp({
        "type": "array",
        "items": {"type": "object", "properties": {"id": {"type": "integer"}}},
    }))
    assert out.get("response_data_key", "") == ""
    assert not out.get("record_is_object"), f"should not flag a typed array: {out!r}"


def test_bare_object_single_entity_still_flagged():
    # Regression guard: the pre-existing single-entity path (Case 957) is intact.
    out = _infer_record_shape({}, _resp({
        "type": "object",
        "properties": {"balance": {"type": "string"}, "currency": {"type": "string"}},
    }))
    assert out.get("record_is_object") is True, f"got {out!r}"


def test_collection_wrapper_is_not_flagged():
    out = _infer_record_shape({}, _resp({
        "type": "object",
        "properties": {"results": {
            "type": "array",
            "items": {"type": "object", "properties": {"id": {"type": "integer"}}},
        }},
    }))
    assert out.get("response_data_key") == "results"
    assert not out.get("record_is_object"), f"got {out!r}"
