"""RED→GREEN: a generated REST connector reads the whole table, or says it did not.

Found 2026-10-04 on app.rsync.ai: a generated ClickUp connector read 1,000 of a
1,250-task list and the run reported completed. The connector bench
(tests/test_connector_bench.py) scored the generator 7/20 on the same classes.
This file is the generator half; the runtime half is
shared/mcp-connectors/tests/test_bounded_read_resumes_without_loss.py and the
executor half backend-orchestrator/internal/agents/executor/batch_source_has_more_test.go.

  R1  Stripe-style keyset (``starting_after=<last id>`` + ``has_more``, no cursor
      field in the body) was generated as response-cursor paging: no cursor found,
      one page read. Bug class: the spec's paging param names the paging mode,
      and the generator ignored it.
  R2  A list whose spec documents no paging was read as one page, silently.
      Bug class: an absent fact read as "there is nothing more" instead of "not
      known" — the resource now carries ``paging_undocumented`` so the runtime
      probes and warns.
  R3  A spec documenting an ``updated_since`` filter and an ``updated_at`` field
      still gave a connector that re-read every row on every run: the spec-first
      architect never set ``supports_incremental``. Bug class: a capability the
      spec shows is left at its default.
  R4  The generated export took a 10-page cap and dropped where it stopped.
      Bug class: a cap with no resume position (the template now passes the
      caller's cursor and a per-call time budget to the runtime).
"""
from __future__ import annotations

import os
import sys

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

try:  # dual-convention import (rootdir=tool_generator vs rootdir=src)
    from agents.architect_rest import _resource_from_spec_endpoints
    from generator.builder import ConnectorBuilder
    from schemas.spec import (
        AuthConfig,
        AuthType,
        ConnectorCategory,
        ConnectorSpec,
        ResourceConfig,
        create_api_operations,
    )
    from utils.openapi_discovery import _infer_pagination, _infer_record_shape
except ModuleNotFoundError:  # rootdir=src (CI full lane)
    from agents.tool_generator.agents.architect_rest import _resource_from_spec_endpoints
    from agents.tool_generator.generator.builder import ConnectorBuilder
    from agents.tool_generator.schemas.spec import (
        AuthConfig,
        AuthType,
        ConnectorCategory,
        ConnectorSpec,
        ResourceConfig,
        create_api_operations,
    )
    from agents.tool_generator.utils.openapi_discovery import (
        _infer_pagination,
        _infer_record_shape,
    )

_SPEC = {"openapi": "3.0.3", "info": {"title": "t", "version": "1"}, "paths": {}}


def _q(name, typ="string"):
    return {"name": name, "in": "query", "schema": {"type": typ}}


def _list(items_props, extra_props=None):
    body = {"type": "object", "properties": {
        "data": {"type": "array", "items": {"type": "object", "properties": items_props}},
        **(extra_props or {})}}
    return {"200": {"description": "OK", "content": {"application/json": {"schema": body}}}}


def _rc(pag=None, rec=None, method="GET", path="/v1/items"):
    return _resource_from_spec_endpoints(path, {method: {
        "path": path, "pagination_hint": pag or {}, "record_hint": rec or {}}})


# --- R1: Stripe-style keyset -----------------------------------------------

def test_r1_starting_after_with_no_cursor_field_pages_by_the_last_record_id():
    pag = _infer_pagination(_SPEC, [_q("starting_after"), _q("limit", "integer")])
    rec = _infer_record_shape(_SPEC, _list({"id": {"type": "string"}},
                                           {"has_more": {"type": "boolean"}}))
    rc = _rc(pag, rec)
    assert rc.pagination_type == "cursor" and rc.pagination_param == "starting_after"
    assert rc.cursor_mode == "last_item_id"


def test_r1_a_documented_next_cursor_field_keeps_response_cursor_mode():
    rc = _rc({"pagination_type": "cursor", "pagination_param": "starting_after"},
             {"cursor_path": "next_cursor", "cursor_mode": "response"})
    assert rc.cursor_mode == "response"


def test_r1_an_opaque_cursor_param_is_not_read_as_a_record_id():
    rc = _rc({"pagination_type": "cursor", "pagination_param": "cursor"})
    assert rc.cursor_mode == "response"


# --- R2: paging the spec does not document ---------------------------------

def test_r2_a_list_with_no_paging_in_its_spec_is_marked_for_probing():
    rc = _rc()
    assert rc.supports_list and rc.paging_undocumented


def test_r2_documented_paging_or_a_cursor_field_is_not_probed():
    assert not _rc({"pagination_type": "offset", "pagination_param": "offset"}).paging_undocumented
    assert not _rc(rec={"cursor_path": "meta.next", "cursor_mode": "response"}).paging_undocumented


def test_r2_a_single_record_read_or_a_post_list_is_not_probed():
    assert not _rc(rec={"record_is_object": True}).paging_undocumented
    # POST list paging goes in the body, which a probe does not set.
    assert not _rc(method="POST", path="/documents.list").paging_undocumented


# --- R3: incremental needs both halves -------------------------------------

def test_r3_a_since_filter_and_an_updated_field_make_the_resource_incremental():
    pag = _infer_pagination(_SPEC, [_q("offset", "integer"), _q("updated_since")])
    rec = _infer_record_shape(_SPEC, _list({"id": {"type": "string"},
                                            "updatedAt": {"type": "string"}}))
    assert pag["incremental_param"] == "updated_since" and rec["updated_field"] == "updatedAt"
    rc = _rc(pag, rec)
    assert rc.supports_incremental
    assert (rc.incremental_param, rc.incremental_field) == ("updated_since", "updatedAt")


def test_r3_either_half_alone_is_not_incremental():
    filt = {"pagination_type": "offset", "pagination_param": "offset", "incremental_param": "since"}
    field = {"updated_field": "updated_at"}
    assert not _rc(filt).supports_incremental
    assert not _rc({"pagination_type": "offset", "pagination_param": "offset"}, field).supports_incremental


def test_r3_a_created_since_filter_never_returns_an_edit_so_it_is_not_incremental():
    pag = _infer_pagination(_SPEC, [_q("offset", "integer"), _q("created_since")])
    assert "incremental_param" not in pag


# Every update-time lower bound, however the API spells it (ClickUp's is
# `date_updated_gt`: generated connectors re-read all 1,250 tasks every run).
_SINCE_NAMES = ("date_updated_gt", "date_updated_gte", "updatedAfter", "modifiedSince",
                "updated_at[gte]", "filter[updated_at][gt]", "updated.from", "lastModifiedAfter",
                "updatedAtMin", "changed_since")
# ClickUp lists these beside `date_updated_gt`: upper bounds and other times.
_NOT_SINCE = ("date_updated_lt", "updated_before", "updated_at_max", "date_created_gt",
              "due_date_gt", "date_done_gt", "date_closed_gt", "created[gte]", "updated_by")


@pytest.mark.parametrize("name", _SINCE_NAMES)
def test_r3_a_since_filter_named_any_way_is_found(name):
    assert _infer_pagination(_SPEC, [_q("page", "integer"), _q(name, "integer")])["incremental_param"] == name


@pytest.mark.parametrize("name", _NOT_SINCE)
def test_r3_an_upper_bound_or_another_time_is_not_a_since_filter(name):
    assert "incremental_param" not in _infer_pagination(_SPEC, [_q("page", "integer"), _q(name, "integer")])


def test_r3_clickup_tasks_pick_date_updated_gt_among_its_time_filters():
    names = ("due_date_gt", "due_date_lt", "date_created_gt", "date_created_lt",
             "date_updated_gt", "date_updated_lt", "date_done_gt", "date_done_lt")
    pag = _infer_pagination(_SPEC, [_q("page", "integer")] + [_q(n, "integer") for n in names])
    assert pag["incremental_param"] == "date_updated_gt"


# Found 2026-10-06 on app.rsync.ai: t-github, generated from GitHub's spec, made
# `/repositories` incremental on `since` -- there an integer "A repository ID.
# Only return repositories with an ID greater than this ID.", a keyset position,
# not a time. Fed an updated_at watermark it returns nothing. A `since` that is
# an ID is not a since filter; a time `since` (GitHub `/issues`) still is.

def _described(name, typ, description, fmt=None):
    sch = {"type": typ, **({"format": fmt} if fmt else {})}
    return {"name": name, "in": "query", "description": description, "schema": sch}


def test_r3_a_since_that_is_a_record_id_is_not_a_since_filter():
    since = _described("since", "integer",
                       "A repository ID. Only return repositories with an ID greater than this ID.")
    assert "incremental_param" not in _infer_pagination(_SPEC, [since])


def test_r3_an_id_named_by_the_pattern_is_not_a_since_filter_either():
    p = _described("updated_after", "integer", "Only records whose id is above this one.")
    q = _described("modifiedFrom", "integer", "Return items after this identifier.")
    assert "incremental_param" not in _infer_pagination(_SPEC, [p])
    assert "incremental_param" not in _infer_pagination(_SPEC, [q])


def test_r3_a_time_since_stays_a_since_filter():
    iso = _described("since", "string", "Only show results that were last updated after the given time. "
                     "This is a timestamp in ISO 8601 format: YYYY-MM-DDTHH:MM:SSZ.", "date-time")
    ms = _described("date_updated_gt", "integer", "Filter by date updated greater than Unix time in milliseconds.")
    assert _infer_pagination(_SPEC, [iso])["incremental_param"] == "since"
    assert _infer_pagination(_SPEC, [ms])["incremental_param"] == "date_updated_gt"


# --- R2 + R3 + R4 reach the generated connector ----------------------------

def _generated(resource):
    spec = ConnectorSpec(
        name="reads_to_end", display_name="Reads To End", version="1.0.0",
        description="reads-to-end render fixture",
        category=ConnectorCategory.API_SAAS,
        supports_source=True, supports_destination=False,
        base_url="https://api.test.com",
        auth=AuthConfig(type=AuthType.API_KEY, header_name="Authorization",
                        header_prefix="Bearer", env_var="MCP_API_KEY"),
        operations=create_api_operations(),
        resources=[resource],
    )
    return ConnectorBuilder().build(spec).code


def test_r2_r3_the_resource_config_carries_probing_and_incremental():
    code = _generated(ResourceConfig(
        name="items", endpoint="/v1/items", supports_list=True,
        pagination_type="cursor", pagination_param="after", paging_undocumented=True,
        supports_incremental=True, incremental_param="modified_since", incremental_field="modifiedAt"))
    start = code.find("def _get_resource_config(")
    body = code[start:code.find("\n    def ", start + 10)]
    assert '"paging_undocumented": True,' in body, body
    assert '"supports_incremental": true' in body.lower(), body
    assert '"incremental_param": "modified_since",' in body, body
    assert '"incremental_field": "modifiedAt",' in body, body


def test_r4_export_hands_the_runtime_its_resume_cursor_and_time_budget():
    code = _generated(ResourceConfig(name="items", endpoint="/v1/items", supports_list=True,
                                     pagination_type="offset", pagination_param="offset"))
    assert "API_MAX_PAGES_PER_CALL = 100" in code and "API_TIME_BUDGET_S = 20" in code
    export = code[code.find("self._api_handler.export_resource("):]
    export = export[:export.find(")\n")]
    assert "resume_cursor=cursor" in export and "time_budget_s=time_budget_s" in export, export
    # The cursor goes to the runtime as a position. Put straight into the query
    # params it was re-sent on every page, so each page re-read the first one.
    assert "query_params[pagination_param] = cursor" not in code
