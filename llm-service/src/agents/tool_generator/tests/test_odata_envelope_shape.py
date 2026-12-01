"""Generator-side regression for OData v4 (Microsoft Dataverse / Dynamics 365)
collection-envelope detection (tool-generator campaign, Dynamics 365 fix #2).

A Dataverse list page is
``{"@odata.context", "@odata.count", "@odata.nextLink", "value": [...]}`` — four
keys, but the ``@odata.*`` entries are envelope ANNOTATIONS, not payload fields.
``_infer_record_shape`` counted them toward the thin-wrapper heuristic
(``len(props) <= 3``), so a 4-key envelope (any list op that ALSO returns
``@odata.count``) missed every collection signal: ``response_data_key`` came out
``""`` and ``id_field`` fell back to ``"id"`` instead of the real primary key. A
3-key envelope (no ``@odata.count``) happened to pass by luck. Fix: discount
``@``-prefixed annotation keys from the count, and never treat an annotation as
the records array.
"""
from __future__ import annotations

import os
import sys

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

# Dual collection conventions (rootdir=tool_generator vs rootdir=src) — mirrors
# test_nasa_pagination_and_shape_fixes.py.
try:
    from utils.openapi_discovery import _infer_record_shape  # noqa: E402
except ModuleNotFoundError:  # rootdir=src (CI full lane)
    from agents.tool_generator.utils.openapi_discovery import (  # noqa: E402
        _infer_record_shape,
    )


def _resp(schema):
    return {"200": {"content": {"application/json": {"schema": schema}}}}


_ACCOUNT = {
    "type": "object",
    "properties": {
        "accountid": {"type": "string", "format": "uuid"},
        "name": {"type": "string"},
    },
}


def test_odata_envelope_with_count_detects_value_and_id():
    # The previously-broken 4-key case: @odata.count tips the envelope past the
    # thin-wrapper cap, so before the fix response_data_key came out "".
    out = _infer_record_shape({}, _resp({"type": "object", "properties": {
        "@odata.context": {"type": "string"},
        "@odata.count": {"type": "integer"},
        "@odata.nextLink": {"type": "string"},
        "value": {"type": "array", "items": _ACCOUNT},
    }}))
    assert out.get("response_data_key") == "value", f"got {out!r}"
    assert out.get("id_field") == "accountid", f"wrong id_field: {out!r}"
    assert not out.get("record_is_object"), f"collection wrongly flagged: {out!r}"


def test_odata_envelope_without_count_still_works():
    # 3-key envelope — worked before the fix; must stay working (no regression).
    out = _infer_record_shape({}, _resp({"type": "object", "properties": {
        "@odata.context": {"type": "string"},
        "@odata.nextLink": {"type": "string"},
        "value": {"type": "array", "items": _ACCOUNT},
    }}))
    assert out.get("response_data_key") == "value", f"got {out!r}"
    assert out.get("id_field") == "accountid", f"wrong id_field: {out!r}"


def test_wide_odata_envelope_detects_value():
    # Many annotations (context/count/deltaLink/nextLink) + one real array — still
    # a collection because the annotations are discounted from the count.
    out = _infer_record_shape({}, _resp({"type": "object", "properties": {
        "@odata.context": {"type": "string"},
        "@odata.count": {"type": "integer"},
        "@odata.deltaLink": {"type": "string"},
        "@odata.nextLink": {"type": "string"},
        "value": {"type": "array", "items": _ACCOUNT},
    }}))
    assert out.get("response_data_key") == "value", f"got {out!r}"


def test_odata_annotation_array_is_not_mistaken_for_records():
    # Defensive: a pathological @odata.* control annotation that is array-typed must
    # NOT be picked as the records array — it is skipped and the real `value` wins.
    out = _infer_record_shape({}, _resp({"type": "object", "properties": {
        "@odata.context": {"type": "string"},
        "@odata.extraneous": {"type": "array", "items": {"type": "string"}},
        "value": {"type": "array", "items": _ACCOUNT},
    }}))
    assert out.get("response_data_key") == "value", f"got {out!r}"
    assert out.get("id_field") == "accountid", f"got {out!r}"


def test_jsonld_graph_container_is_not_discounted():
    # Scope guard: the discount is @odata.-only — it must NOT touch JSON-LD, where
    # "@graph" IS the records container (not metadata). A linked-data collection
    # {"@context","@id","@graph":[...]} must still infer response_data_key="@graph"
    # + its id_field — proving we did not regress JSON-LD by discounting all "@".
    out = _infer_record_shape({}, _resp({"type": "object", "properties": {
        "@context": {"type": "string"},
        "@id": {"type": "string"},
        "@graph": {"type": "array", "items": _ACCOUNT},
    }}))
    assert out.get("response_data_key") == "@graph", f"got {out!r}"
    assert out.get("id_field") == "accountid", f"got {out!r}"


def test_single_entity_with_annotations_not_wrongly_collectionized():
    # Regression guard: a single OData ENTITY read (no @odata.count/@odata.nextLink,
    # no records array) must stay a single entity — the object IS the record.
    # Proves discounting annotations did NOT loosen single-entity detection.
    out = _infer_record_shape({}, _resp({"type": "object", "properties": {
        "@odata.context": {"type": "string"},
        "@odata.etag": {"type": "string"},
        "accountid": {"type": "string", "format": "uuid"},
        "name": {"type": "string"},
    }}))
    assert out.get("response_data_key", "") == "", f"single entity wrongly wrapped: {out!r}"
    assert out.get("record_is_object") is True, f"got {out!r}"
