"""
Unit tests — Track 2 deterministic pagination / record-shape inference.

Covers the spec-derived hints that let the architect set real pagination /
cursor / data-key / id_field instead of hardcoding "none"/"id":
  - _resolve_ref: local $ref follow, cycle guard, passthrough, bad ref
  - _infer_pagination: cursor > page > offset priority + limit param
  - _infer_id_field: id > *_id > x-primary-key > ""
  - _infer_record_shape: top-level array, object wrapper, meta cursor, $ref
  - parse_endpoints: collection GET gets hints; item-by-id GET + non-GET don't

VERSION: 1.0.0
"""

from __future__ import annotations

import os
import sys

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from utils.openapi_discovery import (
    parse_endpoints,
    _resolve_ref,
    _flatten_schema,
    _infer_pagination,
    _infer_id_field,
    _infer_record_shape,
    _is_top_level_collection,
)


# ---------------------------------------------------------------------------
# _resolve_ref
# ---------------------------------------------------------------------------

def test_resolve_ref_follows_local_ref():
    spec = {"components": {"schemas": {"Widget": {"type": "object", "properties": {"id": {}}}}}}
    out = _resolve_ref(spec, {"$ref": "#/components/schemas/Widget"})
    assert out["type"] == "object" and "id" in out["properties"]


def test_resolve_ref_passthrough_and_bad_ref():
    spec = {"components": {"schemas": {}}}
    assert _resolve_ref(spec, {"type": "string"}) == {"type": "string"}   # no $ref
    assert _resolve_ref(spec, {"$ref": "#/components/schemas/Missing"}) == {}
    assert _resolve_ref(spec, "notadict") == {}


def test_resolve_ref_cycle_guarded():
    spec = {"components": {"schemas": {"A": {"$ref": "#/components/schemas/A"}}}}
    assert _resolve_ref(spec, {"$ref": "#/components/schemas/A"}) == {}


# ---------------------------------------------------------------------------
# _infer_pagination
# ---------------------------------------------------------------------------

def test_infer_pagination_cursor_beats_offset():
    params = [
        {"name": "after", "in": "query"},
        {"name": "offset", "in": "query"},
        {"name": "limit", "in": "query"},
    ]
    out = _infer_pagination({}, params)
    assert out["pagination_type"] == "cursor"
    assert out["pagination_param"] == "after"
    assert out["limit_param"] == "limit"


def test_infer_pagination_page_and_offset():
    assert _infer_pagination({}, [{"name": "page", "in": "query"}])["pagination_type"] == "page"
    out = _infer_pagination({}, [{"name": "offset", "in": "query"}, {"name": "per_page", "in": "query"}])
    assert out["pagination_type"] == "offset"
    assert out["limit_param"] == "per_page"


def test_infer_pagination_empty_without_query_params():
    assert _infer_pagination({}, []) == {}
    assert _infer_pagination({}, [{"name": "X-Trace", "in": "header"}]) == {}


# ---------------------------------------------------------------------------
# _infer_id_field
# ---------------------------------------------------------------------------

def test_infer_id_field_priority():
    assert _infer_id_field({}, {"properties": {"id": {}, "name": {}}}) == "id"
    assert _infer_id_field({}, {"properties": {"order_id": {}, "name": {}}}) == "order_id"
    assert _infer_id_field({}, {"properties": {"sku": {"x-primary-key": True}}}) == "sku"
    assert _infer_id_field({}, {"properties": {"name": {}}}) == ""


# ---------------------------------------------------------------------------
# _infer_record_shape
# ---------------------------------------------------------------------------

def test_record_shape_top_level_array():
    schema = {"type": "array", "items": {"properties": {"id": {}}}}
    out = _infer_record_shape({}, {"200": {"content": {"application/json": {"schema": schema}}}})
    assert out["response_data_key"] == ""
    assert out["id_field"] == "id"


def test_record_shape_object_wrapper_with_cursor_and_ref():
    spec = {"components": {"schemas": {
        "Widget": {"properties": {"id": {}}},
        "WidgetList": {"type": "object", "properties": {
            "data": {"type": "array", "items": {"$ref": "#/components/schemas/Widget"}},
            "meta": {"type": "object", "properties": {"next_cursor": {"type": "string"}}},
        }},
    }}}
    responses = {"200": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/WidgetList"}}}}}
    out = _infer_record_shape(spec, responses)
    assert out["response_data_key"] == "data"
    assert out["id_field"] == "id"
    assert out["cursor_path"] == "meta.next_cursor"
    assert out["cursor_mode"] == "response"


def test_record_shape_prefers_known_data_key_over_random_array():
    # An object with both a "results" wrapper and an unrelated array must pick "results".
    schema = {"type": "object", "properties": {
        "tags": {"type": "array", "items": {"type": "string"}},
        "results": {"type": "array", "items": {"properties": {"id": {}}}},
    }}
    out = _infer_record_shape({}, {"200": {"content": {"application/json": {"schema": schema}}}})
    assert out["response_data_key"] == "results"


# ---------------------------------------------------------------------------
# parse_endpoints — hints attach only to collection GETs
# ---------------------------------------------------------------------------

_SPEC = {
    "openapi": "3.0.0",
    "paths": {
        "/widgets": {"get": {
            "parameters": [{"name": "cursor", "in": "query"}, {"name": "limit", "in": "query"}],
            "responses": {"200": {"content": {"application/json": {"schema": {
                "type": "object", "properties": {
                    "data": {"type": "array", "items": {"properties": {"id": {}}}},
                }}}}}},
        }},
        # item-by-id GET: must NOT get hints (avoids embedded-array false positives)
        "/widgets/{id}": {"get": {"responses": {"200": {"content": {"application/json": {"schema": {
            "type": "object", "properties": {"photos": {"type": "array", "items": {}}}}}}}}}},
        # write endpoint: never gets hints
        "/widgets/create": {"post": {"responses": {"201": {}}}},
    },
}


def test_parse_endpoints_hints_only_on_collection_get():
    eps = {(e.path, e.method): e for e in parse_endpoints(_SPEC, "openapi3")}
    coll = eps[("/widgets", "GET")]
    assert coll.pagination_hint.get("pagination_type") == "cursor"
    assert coll.record_hint.get("response_data_key") == "data"

    item = eps[("/widgets/{id}", "GET")]
    assert item.pagination_hint == {} and item.record_hint == {}

    post = eps[("/widgets/create", "POST")]
    assert post.pagination_hint == {} and post.record_hint == {}


# ---------------------------------------------------------------------------
# Real-world hardening (Track-2 follow-up): allOf composition, nested single
# wrapper, _metadata container, string-offset token, marker pagination.
# Each case mirrors a defect found auditing real APIs (Asana / Spotify /
# SendGrid / Box).
# ---------------------------------------------------------------------------

def test_flatten_schema_merges_allof():
    spec = {"components": {"schemas": {
        "Base": {"type": "object", "properties": {"gid": {"type": "string"}}},
        "Task": {"allOf": [
            {"$ref": "#/components/schemas/Base"},
            {"type": "object", "properties": {"name": {"type": "string"}}},
        ]},
    }}}
    out = _flatten_schema(spec, {"$ref": "#/components/schemas/Task"})
    assert "gid" in out["properties"] and "name" in out["properties"]


def test_id_field_through_allof():
    # No plain `id`; PK `gid` lives in an allOf base (Asana) — must be found.
    spec = {"components": {"schemas": {
        "Base": {"properties": {"gid": {}, "resource_type": {}}},
        "Task": {"allOf": [{"$ref": "#/components/schemas/Base"}, {"properties": {"name": {}}}]},
    }}}
    assert _infer_id_field(spec, {"$ref": "#/components/schemas/Task"}) == "gid"


def test_record_shape_nested_single_wrapper():
    # Spotify shape: {"artists": {"items": [...], "cursors": {"after": ...}}}
    spec = {"components": {"schemas": {
        "Artist": {"properties": {"id": {}}},
        "CursorPaged": {"type": "object", "properties": {
            "items": {"type": "array", "items": {"$ref": "#/components/schemas/Artist"}},
            "cursors": {"type": "object", "properties": {"after": {"type": "string"}}},
        }},
        "Wrapper": {"type": "object", "properties": {
            "artists": {"$ref": "#/components/schemas/CursorPaged"},
        }},
    }}}
    responses = {"200": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Wrapper"}}}}}
    out = _infer_record_shape(spec, responses)
    assert out["response_data_key"] == "artists.items"
    assert out["cursor_path"] == "artists.cursors.after"
    assert out["cursor_mode"] == "response"
    assert out["id_field"] == "id"


def test_record_shape_metadata_container_cursor():
    # SendGrid shape: {"result": [...], "_metadata": {"next": "..."}}
    schema = {"type": "object", "properties": {
        "result": {"type": "array", "items": {"properties": {"id": {}}}},
        "_metadata": {"type": "object", "properties": {"next": {"type": "string"}}},
    }}
    out = _infer_record_shape({}, {"200": {"content": {"application/json": {"schema": schema}}}})
    assert out["response_data_key"] == "result"
    assert out["cursor_path"] == "_metadata.next"


def test_pagination_string_offset_is_cursor():
    # Asana: an `offset` param typed string is an opaque token, not numeric.
    params = [
        {"name": "offset", "in": "query", "schema": {"type": "string"}},
        {"name": "limit", "in": "query", "schema": {"type": "integer"}},
    ]
    out = _infer_pagination({}, params)
    assert out["pagination_type"] == "cursor"
    assert out["pagination_param"] == "offset"
    # numeric offset stays offset
    params2 = [{"name": "offset", "in": "query", "schema": {"type": "integer"}}]
    assert _infer_pagination({}, params2)["pagination_type"] == "offset"


def test_pagination_marker_is_cursor():
    # Box uses `marker` for cursor pagination.
    out = _infer_pagination({}, [{"name": "marker", "in": "query", "schema": {"type": "string"}}])
    assert out["pagination_type"] == "cursor"
    assert out["pagination_param"] == "marker"


def test_record_shape_offset_token_cursor_path_asana():
    # Asana response: {"data": [{gid}], "next_page": {"offset": "...", "uri": "..."}}
    spec = {"components": {"schemas": {
        "Base": {"properties": {"gid": {}}},
        "Task": {"allOf": [{"$ref": "#/components/schemas/Base"}, {"properties": {"name": {}}}]},
    }}}
    schema = {"type": "object", "properties": {
        "data": {"type": "array", "items": {"$ref": "#/components/schemas/Task"}},
        "next_page": {"type": "object", "properties": {"offset": {"type": "string"}, "uri": {"type": "string"}}},
    }}
    responses = {"200": {"content": {"application/json": {"schema": schema}}}}
    out = _infer_record_shape(spec, responses)
    assert out["response_data_key"] == "data"
    assert out["id_field"] == "gid"
    assert out["cursor_path"] == "next_page.offset"


# ---------------------------------------------------------------------------
# {param}-tail collection rescue (Track-2 follow-up): a GET whose path ends in
# a path parameter is normally fetch-by-id, but some real collections live on a
# {param} tail (Spotify /me/top/{type}, GitLab /projects/search/{query}). They
# are rescued ONLY with a two-factor signal — a pagination param AND a top-level
# collection response — so fetch-by-id GETs with loose limit/offset or embedded
# arrays are not mistaken for collections.
# ---------------------------------------------------------------------------

def test_is_top_level_collection_signal():
    # bare top-level array of records
    assert _is_top_level_collection({"response_data_key": "", "id_field": "id"})
    # known top-level data-key wrapper
    assert _is_top_level_collection({"response_data_key": "items"})
    assert _is_top_level_collection({"response_data_key": "entries"})
    # nested/dotted data-key is NOT a top-level collection (embedded sub-list)
    assert not _is_top_level_collection({"response_data_key": "item_collection.entries"})
    # empty data-key with no id_field → not a records array
    assert not _is_top_level_collection({"response_data_key": ""})
    # unknown bare key (any-array fallback on an item GET, e.g. Pet.photoUrls)
    assert not _is_top_level_collection({"response_data_key": "photoUrls"})
    assert not _is_top_level_collection({})


_PARAM_TAIL_SPEC = {
    "openapi": "3.0.0",
    "components": {"schemas": {
        "Track": {"properties": {"id": {}, "name": {}}},
        "Story": {"properties": {"gid": {}, "text": {}, "likes": {"type": "array", "items": {}}}},
    }},
    "paths": {
        # Spotify-style: /me/top/{type} — {type} is a category, not an item id;
        # paginated PagingObject wrapping `items`.
        "/me/top/{type}": {"get": {
            "parameters": [
                {"name": "type", "in": "path", "required": True, "schema": {"type": "string"}},
                {"name": "limit", "in": "query", "schema": {"type": "integer"}},
                {"name": "offset", "in": "query", "schema": {"type": "integer"}},
            ],
            "responses": {"200": {"content": {"application/json": {"schema": {
                "type": "object", "properties": {
                    "items": {"type": "array", "items": {"$ref": "#/components/schemas/Track"}},
                    "next": {"type": "string"}, "offset": {"type": "integer"},
                }}}}}},
        }},
        # GitLab-style: /projects/search/{query} — {query} is a search term;
        # bare top-level array response, page pagination.
        "/projects/search/{query}": {"get": {
            "parameters": [
                {"name": "query", "in": "path", "required": True, "schema": {"type": "string"}},
                {"name": "page", "in": "query", "schema": {"type": "integer"}},
                {"name": "per_page", "in": "query", "schema": {"type": "integer"}},
            ],
            "responses": {"200": {"content": {"application/json": {"schema": {
                "type": "array", "items": {"$ref": "#/components/schemas/Track"}}}}}},
        }},
        # Asana-style fetch-by-id that loosely carries limit/offset AND has an
        # embedded array (Story.likes) — must NOT be treated as a collection.
        "/stories/{story_gid}": {"get": {
            "parameters": [
                {"name": "story_gid", "in": "path", "required": True, "schema": {"type": "string"}},
                {"name": "limit", "in": "query", "schema": {"type": "integer"}},
                {"name": "offset", "in": "query", "schema": {"type": "string"}},
            ],
            "responses": {"200": {"content": {"application/json": {"schema": {
                "type": "object", "properties": {
                    "data": {"$ref": "#/components/schemas/Story"}}}}}}},
        }},
    },
}


def test_param_tail_collection_rescued_when_paginated_top_level():
    eps = {(e.path, e.method): e for e in parse_endpoints(_PARAM_TAIL_SPEC, "openapi3")}

    # Spotify /me/top/{type}: rescued — offset pagination + top-level `items`.
    me_top = eps[("/me/top/{type}", "GET")]
    assert me_top.pagination_hint.get("pagination_type") == "offset"
    assert me_top.record_hint.get("response_data_key") == "items"

    # GitLab /projects/search/{query}: rescued — page pagination + bare array.
    search = eps[("/projects/search/{query}", "GET")]
    assert search.pagination_hint.get("pagination_type") == "page"
    assert search.record_hint.get("response_data_key") == ""
    assert search.record_hint.get("id_field") == "id"


def test_param_tail_fetch_by_id_not_treated_as_collection():
    eps = {(e.path, e.method): e for e in parse_endpoints(_PARAM_TAIL_SPEC, "openapi3")}
    # /stories/{story_gid}: a single Story (data is an object, not array) with an
    # embedded `likes` array — loose limit/offset must NOT make it a collection.
    story = eps[("/stories/{story_gid}", "GET")]
    assert story.pagination_hint == {}
    assert story.record_hint == {}
