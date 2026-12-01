"""RED→GREEN regressions for the 2026-07-04 popular-connector cold-review round-2
DEFERRED defects F5 and F6 — both loss-of-data bugs that "gold + compiles" hid.

  F5 — single-entity read yields 0 rows. A GET whose 2xx body IS one record
       (Twilio ``/Balance.json`` → ``{"balance": ..., "currency": ...}``, Jira
       ``/myself``) carries no records array, so ``_extract_records`` finds no
       list and returns ``[]``. ``_infer_record_shape`` now flags such a
       single-object response with ``record_is_object`` so the runtime wraps the
       object as a one-row list. The flag is WITHHELD whenever any array is
       reachable (top level or one object-level down), so a real — if unparsed —
       collection is never mis-wrapped as its envelope.

  F6 — GraphQL discover_schema over-advertises columns export() never returns.
       ``connector_graphql.py.j2`` live-introspected the FULL return type, so it
       advertised every scalar of the node even though the generated
       query_template selects only a subset. A destination built from the wider
       schema silently drops the unselected columns. discover_schema must
       advertise ONLY the fields the query actually selects.
"""

from __future__ import annotations

import os
import sys

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

# Dual-convention import (rootdir=tool_generator vs rootdir=src) — see
# test_gen_qa_20260704_fixes.py for the rationale.
try:
    from utils.openapi_discovery import (  # noqa: E402
        _contains_records_array,
        _infer_record_shape,
        parse_endpoints,
    )
    from agents.architect_graphql import (  # noqa: E402
        _mask_string_literals,
        _selected_record_fields,
    )
except ModuleNotFoundError:  # rootdir=src (CI full lane)
    from agents.tool_generator.utils.openapi_discovery import (  # noqa: E402
        _contains_records_array,
        _infer_record_shape,
        parse_endpoints,
    )
    from agents.tool_generator.agents.architect_graphql import (  # noqa: E402
        _mask_string_literals,
        _selected_record_fields,
    )


def _resp(schema):
    return {"200": {"content": {"application/json": {"schema": schema}}}}


# ---------------------------------------------------------------------------
# F5 — single-object (record_is_object) detection in _infer_record_shape
# ---------------------------------------------------------------------------

def test_f5_single_entity_object_is_flagged():
    # Twilio /Balance.json shape: a lone entity, all scalar fields, no array.
    schema = {"type": "object", "properties": {
        "balance": {"type": "string"},
        "currency": {"type": "string"},
        "account_sid": {"type": "string"},
    }}
    out = _infer_record_shape({}, _resp(schema))
    assert out.get("record_is_object") is True
    # It must NOT invent a records key — the whole body is the record.
    assert not out.get("response_data_key")


def test_f5_collection_with_data_key_not_flagged():
    # A real collection resolves a data-key and must NOT be flagged single-object.
    schema = {"type": "object", "properties": {
        "data": {"type": "array", "items": {"properties": {"id": {}}}},
    }}
    out = _infer_record_shape({}, _resp(schema))
    assert out.get("response_data_key") == "data"
    assert "record_is_object" not in out


def test_f5_nested_array_envelope_not_flagged():
    # {"payload": {"widgets": [...]}} — "widgets" isn't a known data-key so the
    # array goes unnamed, but a nested array IS present. Wrapping the whole
    # object would emit the envelope as one bogus record, so it must NOT be
    # flagged single-object (stays 0-rows/auto-detect, never corrupted).
    schema = {"type": "object", "properties": {
        "payload": {"type": "object", "properties": {
            "widgets": {"type": "array", "items": {"properties": {"id": {}}}},
        }},
    }}
    out = _infer_record_shape({}, _resp(schema))
    assert "record_is_object" not in out


def test_f5_deeply_nested_array_envelope_not_flagged():
    # {"a": {"b": {"items": [...]}}} — the records array is 3 keys deep under
    # non-standard intermediate keys, so no data-key resolves. The runtime never
    # reaches it either, so flagging single-object would wrap the whole envelope as
    # ONE bogus row, burying the real records (silent corruption — worse than 0
    # rows). _contains_records_array must see the array at ANY depth and withhold.
    schema = {"type": "object", "properties": {
        "a": {"type": "object", "properties": {
            "b": {"type": "object", "properties": {
                "items": {"type": "array", "items": {"properties": {"id": {}}}},
            }},
        }},
    }}
    out = _infer_record_shape({}, _resp(schema))
    assert "record_is_object" not in out


def test_f5_contains_records_array_recurses_full_depth():
    # array 3 levels deep is still found (the fix: recurse, don't stop at depth 1).
    deep = {"a": {"type": "object", "properties": {
        "b": {"type": "object", "properties": {
            "items": {"type": "array", "items": {}},
        }},
    }}}
    assert _contains_records_array({}, deep) is True
    # a deep all-scalar object is genuinely single-entity → still False.
    scalars = {"a": {"type": "object", "properties": {
        "b": {"type": "object", "properties": {"x": {"type": "string"}}},
    }}}
    assert _contains_records_array({}, scalars) is False


def test_f5_bare_top_level_array_not_flagged():
    # A bare array is a collection, not a single entity.
    schema = {"type": "array", "items": {"properties": {"id": {}}}}
    out = _infer_record_shape({}, _resp(schema))
    assert out.get("response_data_key") == ""
    assert "record_is_object" not in out


def test_f5_contains_records_array_helper():
    # top-level array
    assert _contains_records_array({}, {"xs": {"type": "array", "items": {}}}) is True
    # nested array one level down
    assert _contains_records_array(
        {}, {"wrap": {"type": "object", "properties": {"xs": {"type": "array", "items": {}}}}}
    ) is True
    # all scalars → no records array
    assert _contains_records_array(
        {}, {"a": {"type": "string"}, "b": {"type": "integer"}}
    ) is False


def test_f5_flag_propagates_through_parse_endpoints():
    spec = {
        "openapi": "3.0.0",
        "paths": {
            # collection-style GET (not a {param} tail) returning a single entity
            "/account/balance": {"get": {"responses": _resp({
                "type": "object", "properties": {
                    "balance": {"type": "string"}, "currency": {"type": "string"},
                }})}},
        },
    }
    eps = {(e.path, e.method): e for e in parse_endpoints(spec, "openapi3")}
    bal = eps[("/account/balance", "GET")]
    assert bal.record_hint.get("record_is_object") is True


# ---------------------------------------------------------------------------
# F6 — record columns parsed from query_template (discover_schema/export parity)
# ---------------------------------------------------------------------------

def test_f6_relay_node_scalars():
    qt = (
        "query Products($first: Int, $after: String) {\n"
        "  products(first: $first, after: $after) {\n"
        "    edges { node { id title createdAt } }\n"
        "    pageInfo { hasNextPage endCursor }\n"
        "  }\n"
        "}"
    )
    # ONLY the node's fields — never edges/pageInfo/cursor scaffolding.
    assert _selected_record_fields(qt) == ["id", "title", "createdAt"]


def test_f6_relay_nested_object_kept_as_single_column():
    # A nested object under node is one JSON column — its sub-fields are NOT
    # expanded (they arrive nested in the record dict, not as top-level columns).
    qt = (
        "query Q($first: Int) { products(first: $first) { edges { node {\n"
        "  id title variants { edges { node { id sku } } }\n"
        "} } } }"
    )
    assert _selected_record_fields(qt) == ["id", "title", "variants"]


def test_f6_non_relay_root_field_selection():
    qt = "query GetViewer { viewer { id login name } }"
    assert _selected_record_fields(qt) == ["id", "login", "name"]


def test_f6_non_relay_nested_object_not_expanded():
    qt = "query GetOrder($id: ID!) { order(id: $id) { id name customer { id email } } }"
    assert _selected_record_fields(qt) == ["id", "name", "customer"]


def test_f6_alias_key_wins():
    qt = "query Q { widgets { edges { node { total: totalCount name } } } }"
    # The record key is the alias, not the underlying field.
    assert _selected_record_fields(qt) == ["total", "name"]


def test_f6_input_object_braces_in_args_ignored():
    # Braces inside argument lists (input objects) must not be mistaken for a
    # selection set.
    qt = 'query Q { search(filter: {status: "open"}) { edges { node { id } } } }'
    assert _selected_record_fields(qt) == ["id"]


def test_f6_scalar_or_unparseable_returns_empty():
    # No record selection to locate → [] so discover_schema falls back to full
    # introspection (never under-reports).
    assert _selected_record_fields("query Q { ping }") == []
    assert _selected_record_fields("") == []
    assert _selected_record_fields("not a query") == []


# --- F6 hardening (adversarial-review findings): the parser must NEVER return a
# WRONG non-empty list (that under-reports). For the Relay `nodes {}` shortcut it
# must extract the node fields; for constructs it can't resolve it must return []
# so discover_schema falls back to full introspection (safe over-report). ---

def test_f6_relay_nodes_shortcut_extracted():
    # Linear/GitHub `nodes {}` shortcut — the runtime supports it, so the parser
    # must extract the record fields, NOT the connection field 'nodes'.
    qt = "query GetTeams($first: Int) { teams(first: $first) { nodes { id name key } pageInfo { hasNextPage } } }"
    assert _selected_record_fields(qt) == ["id", "name", "key"]


def test_f6_wrapped_nodes_shortcut_extracted():
    qt = "query Q { viewer { organizations { nodes { id login } } } }"
    assert _selected_record_fields(qt) == ["id", "login"]


def test_f6_fragment_spread_falls_back_to_empty():
    # A fragment spread can't be statically enumerated → [] (full introspection).
    qt = "query Q { things(first: 5) { edges { node { id ...ThingFields title } } } }"
    assert _selected_record_fields(qt) == []


def test_f6_inline_fragment_falls_back_to_empty():
    qt = "query Q { search(first: 5) { edges { node { __typename ... on Repository { id name } } } } }"
    assert _selected_record_fields(qt) == []


def test_f6_directive_skipped_precisely():
    # A field directive is transparent — it doesn't change the selected columns.
    qt = "query Q { widgets { edges { node { id title @include(if: $x) createdAt } } } }"
    assert _selected_record_fields(qt) == ["id", "title", "createdAt"]


def test_f6_comment_with_stray_brace_skipped_precisely():
    # A '#' comment (even one containing a stray brace) must not corrupt brace
    # matching NOR inject a phantom column — it's skipped to end-of-line.
    qt = "query Q { widgets { edges { node { id # trailing } brace\n title createdAt } } } }"
    assert _selected_record_fields(qt) == ["id", "title", "createdAt"]


def test_f6_hash_inside_arg_string_is_not_a_comment():
    # A '#' inside a "…" argument value is a literal, not a comment: extraction
    # must proceed precisely (photos is one nested object column), not corrupt.
    qt = 'query Q { widgets { edges { node { id photos(size: "#large") { url } } } } }'
    assert _selected_record_fields(qt) == ["id", "photos"]


def test_f6_node_decoy_in_arg_string_ignored():
    # `nodes { hidden }` inside a "…" argument value is a literal, NOT a selection
    # set. The masker must neutralize it so the real record node wins.
    qt = 'query Search { search(query: "nodes { hidden }", first: 10) { edges { node { id name } } } }'
    assert _selected_record_fields(qt) == ["id", "name"]


def test_f6_node_decoy_in_block_string_ignored():
    qt = (
        'query X { items(filter: """some { node { fake } } text""") '
        "{ edges { node { id realField } } } }"
    )
    assert _selected_record_fields(qt) == ["id", "realField"]


def test_f6_fragment_spread_in_arg_string_not_a_real_spread():
    # A `...` inside a string arg must not trigger the fragment fallback: the real
    # record selection is statically enumerable, so return its fields.
    qt = 'query Q { widgets(filter: "a...b") { edges { node { id title } } } }'
    assert _selected_record_fields(qt) == ["id", "title"]


def test_f6_escaped_quote_in_arg_string_does_not_break_masking():
    # An escaped quote inside the arg must not end the string early and leak the
    # decoy `node {` that follows.
    qt = 'query Q { search(q: "say \\"nodes { x }\\" now") { edges { node { id } } } }'
    assert _selected_record_fields(qt) == ["id"]


def test_f6_mask_string_literals_preserves_length():
    src = 'a(x: "b { c }") { d }'
    masked = _mask_string_literals(src)
    assert len(masked) == len(src)
    assert "{" not in masked.split(")")[0]  # brace inside the arg string is gone
    assert masked.endswith("{ d }")  # real selection set untouched


# ---------------------------------------------------------------------------
# F5 plumbing — RestResourceSpec (curated-vendor path) must carry record_is_object
# so session_fast_path's serialization doesn't AttributeError.
# ---------------------------------------------------------------------------

def test_f5_rest_resource_spec_has_record_is_object():
    try:
        from utils.vendor_registry import RestResourceSpec, _parse_rest_resources
    except ModuleNotFoundError:
        from agents.tool_generator.utils.vendor_registry import (
            RestResourceSpec, _parse_rest_resources,
        )
    # Default present (the crash was: attribute missing on the frozen dataclass).
    assert RestResourceSpec(name="x", endpoint="/x").record_is_object is False
    # Curated YAML entry can opt in.
    parsed = _parse_rest_resources([
        {"name": "balance", "endpoint": "/balance", "record_is_object": True},
        {"name": "customers", "endpoint": "/customers"},
    ])
    by = {r.name: r for r in parsed}
    assert by["balance"].record_is_object is True
    assert by["customers"].record_is_object is False


# --- F5 cursor-gate: an object with a next-cursor field but no array is a (empty)
# paging envelope, NOT a single entity — must not be wrapped. ---

def test_f5_cursor_envelope_not_flagged_single_object():
    schema = {"type": "object", "properties": {
        "next_cursor": {"type": "string"},
    }}
    out = _infer_record_shape({}, _resp(schema))
    assert "record_is_object" not in out
