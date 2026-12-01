"""
OpenAPI documents that describe :class:`~harness.fake_api.FakeApi`, at five
levels of doc quality, and the bench's case list.

The generator only ever sees a spec; the fake API is the truth. A case pairs
one API with one way of documenting it, so a failure says whether the
generator could not cope with the doc or the runtime could not cope with the
API. Doc-quality levels (what real vendor specs get wrong):

* ``clean``        — every paging param, the response schema, the data key,
                     the cursor field and the ``updated_since`` filter.
* ``incomplete``   — the path and nothing else: no params, no response schema.
* ``inconsistent`` — the doc promises a bigger page than the server sends
                     (``limit`` max 100; the case sets ``page_cap`` 50).
* ``versioned``    — the server URL has no version; every path carries
                     ``/v2/`` itself.
* ``conflicting``  — the schema names one data key, the server answers
                     with another (``data`` vs ``results``).

VERSION: 1.0.0
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .fake_api import BENCH_ORIGIN, FakeApi

QUALITIES = ("clean", "incomplete", "inconsistent", "versioned", "conflicting")


def _item(api: FakeApi) -> Dict[str, Any]:
    """The record schema: an id, a name and the modification time, typed the
    way the API stamps it (an ISO date-time, or Unix ms in a string)."""
    updated: Dict[str, Any] = {"type": "string"}
    if api.updated_unit == "iso":
        updated["format"] = "date-time"
    return {"type": "object", "properties": {
        "id": {"type": "string"}, "name": {"type": "string"}, api.updated_field: updated}}


def _ms_filter(name: str) -> Dict[str, Any]:
    """A Unix-ms time filter, documented the way ClickUp documents its own."""
    what = name.rsplit("_", 1)[0].replace("_", " ")
    side = "less" if name.endswith("_lt") else "greater"
    return {**_int(name), "description": f"Filter by {what} {side} than Unix time in milliseconds."}


def _int(name: str, *, minimum: Optional[int] = None, maximum: Optional[int] = None,
         default: Optional[int] = None) -> Dict[str, Any]:
    schema: Dict[str, Any] = {"type": "integer"}
    if minimum is not None:
        schema["minimum"] = minimum
    if maximum is not None:
        schema["maximum"] = maximum
    if default is not None:
        schema["default"] = default
    return {"name": name, "in": "query", "required": False, "schema": schema}


def _str(name: str, where: str = "query", required: bool = False) -> Dict[str, Any]:
    return {"name": name, "in": where, "required": required, "schema": {"type": "string"}}


def _nest(dotted: str, leaf: Dict[str, Any]) -> Dict[str, Any]:
    """``{"meta.next_cursor": leaf}`` → nested object properties."""
    parts = dotted.split(".")
    node: Dict[str, Any] = leaf
    for p in reversed(parts):
        node = {"type": "object", "properties": {p: node}}
    return node


def _merge(a: Dict[str, Any], b: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(a)
    for k, v in (b.get("properties") or {}).items():
        props = out.setdefault("properties", {})
        props[k] = _merge(props[k], v) if k in props and isinstance(v, dict) and "properties" in v else v
    out.setdefault("type", "object")
    return out


def corpus_spec(api: FakeApi, quality: str = "clean", *, doc_data_key: Optional[str] = None,
                doc_page_max: Optional[int] = None, doc_writes: bool = False,
                doc_time_filters: Tuple[str, ...] = ()) -> Dict[str, Any]:
    """The OpenAPI 3 document for ``api`` at ``quality``.

    ``doc_data_key`` / ``doc_page_max`` are what the doc claims when it differs
    from the server (the ``conflicting`` / ``inconsistent`` levels).
    ``doc_writes`` also documents create / get / update / delete, as most
    vendor specs do — the routes that make the connector a destination too.
    ``doc_time_filters`` are other Unix-ms time filters the doc lists before
    the since filter (ClickUp: ``date_created_gt``, ``due_date_gt``…) — a
    filter on any time but the update time never returns an edit."""
    if quality not in QUALITIES:
        raise ValueError(f"unknown quality {quality!r}")

    # Split the API path into server URL + documented path.
    full = api.path
    if quality == "versioned":
        server, path = BENCH_ORIGIN, full
    else:
        first, _, rest = full.lstrip("/").partition("/")
        server, path = f"{BENCH_ORIGIN}/{first}", "/" + rest

    params: List[Dict[str, Any]] = []
    for placeholder in [seg[1:-1] for seg in path.split("/") if seg.startswith("{")]:
        params.append(_str(placeholder, where="path", required=True))

    response: Dict[str, Any] = {"description": "OK"}
    if quality != "incomplete":
        page_max = doc_page_max or api.page_cap
        if api.paging == "offset":
            params.append(_int(api.offset_name, minimum=0, default=0))
        elif api.paging in ("page", "link"):
            params.append(_int(api.page_name, minimum=api.page_start, default=api.page_start))
        elif api.paging == "cursor":
            params.append(_str(api.cursor_name))
        elif api.paging == "stripe":
            params.append(_str("starting_after"))
        if api.limit_name:
            params.append(_int(api.limit_name, minimum=1, maximum=page_max, default=api.default_page_size))
        params.extend(_ms_filter(n) for n in doc_time_filters)
        if api.since_name and api.updated_unit == "ms":
            params.append(_ms_filter(api.since_name))
        elif api.since_name:
            params.append({**_str(api.since_name), "description": "Only items updated after this time."})

        items = {"type": "array", "items": _item(api)}
        data_key = api.data_key if doc_data_key is None else doc_data_key
        if not data_key:
            body = items
        else:
            body = _nest(data_key, items)
            if api.paging == "cursor":
                body = _merge(body, _nest(api.cursor_key, {"type": "string", "nullable": True}))
            if api.paging == "stripe" or api.end_flag == "has_more":
                body = _merge(body, {"type": "object", "properties": {"has_more": {"type": "boolean"}}})
            if api.end_flag == "last_page":
                body = _merge(body, {"type": "object", "properties": {"last_page": {"type": "boolean"}}})
        response["content"] = {"application/json": {"schema": body}}

    paths: Dict[str, Any] = {path: {"get": {"operationId": "listItems", "summary": "List items",
                                            "parameters": params, "responses": {"200": response}}}}
    if doc_writes:
        one = {"200": {"description": "OK", "content": {"application/json": {"schema": _item(api)}}}}
        body = {"required": True, "content": {"application/json": {"schema": _item(api)}}}
        id_param = [p for p in params if p["in"] == "path"] + [_str("item_id", where="path", required=True)]
        paths[path]["post"] = {"operationId": "createItem", "summary": "Create an item",
                               "parameters": [p for p in params if p["in"] == "path"],
                               "requestBody": body, "responses": one}
        paths[path.rstrip("/") + "/{item_id}"] = {
            "get": {"operationId": "getItem", "summary": "Get an item", "parameters": id_param, "responses": one},
            "patch": {"operationId": "updateItem", "summary": "Update an item", "parameters": id_param,
                      "requestBody": body, "responses": one},
            "delete": {"operationId": "deleteItem", "summary": "Delete an item", "parameters": id_param,
                       "responses": {"204": {"description": "Deleted"}}},
        }

    return {
        "openapi": "3.0.3",
        "info": {"title": "Bench API", "version": "1.0.0"},
        "servers": [{"url": server}],
        "paths": paths,
    }


@dataclass(frozen=True)
class Case:
    """One API, one way of documenting it, and what a correct run looks like."""

    name: str
    api: Dict[str, Any]  # FakeApi kwargs
    quality: str = "clean"
    doc: Dict[str, Any] = field(default_factory=dict)  # corpus_spec overrides
    config: Dict[str, Any] = field(default_factory=dict)  # connection config
    expect: str = "COMPLETE"
    second_run: Optional[Tuple[int, int]] = None  # (rows updated, rows added)

    def make_api(self) -> FakeApi:
        return FakeApi(**self.api)


_BIG = 1250  # past 10 pages of 100 — ClickUp list 901222911371 holds 1,250
_SMALL = 250  # under 10 pages: today's caps cannot bite

CASES: List[Case] = [
    # Paging styles, 1,250 rows.
    Case("offset_1250", {"rows": _BIG, "paging": "offset"}),
    Case("page0_clickup_like_1250", {
        "rows": _BIG, "paging": "page", "page_start": 0, "limit_name": None, "data_key": "tasks",
        "end_flag": "last_page", "path": "/v2/items", "since_name": "date_updated_gt"}),
    Case("cursor_1250", {"rows": _BIG, "paging": "cursor", "cursor_key": "next_cursor"}),
    Case("stripe_1250", {"rows": _BIG, "paging": "stripe", "end_flag": "has_more"}),
    Case("link_1250", {"rows": _BIG, "paging": "link", "page_name": "page", "limit_name": "per_page",
                       "data_key": ""}),
    # Controls: small tables every style reads today.
    Case("offset_250", {"rows": _SMALL, "paging": "offset"}),
    Case("cursor_250", {"rows": _SMALL, "paging": "cursor"}),
    # Doc quality, on the offset API.
    Case("offset_250_incomplete_doc", {"rows": _SMALL, "paging": "offset"}, quality="incomplete"),
    Case("offset_250_inconsistent_doc", {"rows": _SMALL, "paging": "offset", "page_cap": 50},
         quality="inconsistent", doc={"doc_page_max": 100}),
    Case("offset_250_versioned_doc", {"rows": _SMALL, "paging": "offset", "path": "/v2/items"},
         quality="versioned"),
    Case("offset_250_conflicting_doc", {"rows": _SMALL, "paging": "offset", "data_key": "results"},
         quality="conflicting", doc={"doc_data_key": "data"}),
    # Faults.
    Case("offset_250_503_once", {"rows": _SMALL, "paging": "offset", "status_at": {3: 503}}),
    Case("cursor_250_503_once", {"rows": _SMALL, "paging": "cursor", "status_at": {3: 503}}),
    Case("offset_250_429_retry_after", {"rows": _SMALL, "paging": "offset", "rate_limit_at": 2,
                                        "rate_limit_window_s": 5}),
    Case("page0_250_429_ratelimit_reset", {
        "rows": _SMALL, "paging": "page", "page_start": 0, "limit_name": None, "data_key": "tasks",
        "end_flag": "last_page", "rate_limit_at": 2, "rate_limit_window_s": 60,
        "rate_limit_header": "X-RateLimit-Reset"}),
    Case("offset_250_503_persistent", {"rows": _SMALL, "paging": "offset", "fail_from": (3, 503)},
         expect="LOUD_FAIL"),
    # A path that needs an ID from the connection.
    Case("path_id_250", {"rows": _SMALL, "paging": "offset", "path": "/v1/lists/{list_id}/items",
                         "path_values": {"list_id": "L42"}}, config={"list_id": "L42"}),
    # Second run after 5 edits + 3 new rows.
    Case("offset_250_second_run", {"rows": _SMALL, "paging": "offset"}, second_run=(5, 3)),
    Case("cursor_250_second_run", {"rows": _SMALL, "paging": "cursor"}, second_run=(5, 3)),
    # The same, with the since filter named the way real APIs name it. ClickUp
    # tasks: `date_updated_gt` in Unix ms, a `date_updated` ms string on the
    # task, and four other time filters listed first.
    Case("page0_clickup_tasks_second_run", {
        "rows": _SMALL, "paging": "page", "page_start": 0, "limit_name": None, "data_key": "tasks",
        "end_flag": "last_page", "path": "/v2/list/{list_id}/task", "path_values": {"list_id": "L42"},
        "since_name": "date_updated_gt", "updated_field": "date_updated", "updated_unit": "ms"},
         config={"list_id": "L42"}, second_run=(5, 3),
         doc={"doc_time_filters": ("due_date_gt", "date_created_gt", "date_done_gt", "date_updated_lt")}),
    Case("offset_250_camel_since_second_run", {
        "rows": _SMALL, "paging": "offset", "since_name": "updatedAfter", "updated_field": "updatedAt"},
         second_run=(5, 3)),
    Case("offset_250_bracket_since_second_run", {
        "rows": _SMALL, "paging": "offset", "since_name": "updated_at[gte]"}, second_run=(5, 3)),
    # A doc that also documents create / update / delete: a source and a destination.
    Case("offset_250_crud_doc", {"rows": _SMALL, "paging": "offset"}, doc={"doc_writes": True}),
]
