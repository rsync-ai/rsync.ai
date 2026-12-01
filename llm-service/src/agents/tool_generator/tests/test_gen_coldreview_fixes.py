"""RED→GREEN regressions for the 2026-07-02 asana/jira cold-review defects.

Three generator-level fixes, all driven from the real generated artifacts:

1. asana BLOCKER — a resource whose only route is an item path (`/teams/{team_gid}`)
   stored that item path as the *collection* endpoint, so get/update/delete
   (which append `f"/{record_id}"`) and create (POST to the endpoint) built
   `/teams/{team_gid}/<id>` / posted to `/teams/{team_gid}` with an UNBOUND
   `{team_gid}` → ValueError before any HTTP call. Fix: architect_rest collapses a
   trailing *id-like* terminal param to the collection. A trailing *selector*
   (`/me/top/{type}`, the #266 rescue) must be preserved.

2. jira pagination BLOCKER — Jira Cloud is offset-based (`startAt`/`maxResults`)
   but `_OFFSET_PARAMS` didn't list `startAt`, so `_infer_pagination` returned no
   type → architect defaulted to cursor/after → runtime cursor extraction found
   nothing → silent truncation to page 1. Fix: recognize `startAt`.

3. jira extraction MAJOR — single-object endpoints (`/myself`, `/user`,
   `/serverInfo`) were mis-read as collections: `_infer_record_shape` dived into a
   nested `applicationRoles.items` (Case 2b) or an incidental top-level
   `healthChecks` array (Case 2 fallback) → 0 rows / wrong records. Fix: only take
   a fallback/nested array when the response carries a collection signal (known
   data-key, paging metadata, or a thin wrapper); otherwise the object IS the
   record (response_data_key="").
"""

from __future__ import annotations

import os
import re
import sys

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

# The tool_generator suite is collected under two conventions in the same run:
# rootdir=tool_generator (``agents.*`` / ``utils.*``) and rootdir=src
# (``agents.tool_generator.*``). Under the full CI lane the ``agents`` package is
# already cached as ``src/agents`` before this file loads, so the bare
# ``agents.architect_rest`` form raises — fall back to the fully-qualified form.
# The sys.path insert above still resolves the modules' own top-level imports
# either way. (Mirrors test_auth_always_emit.py.)
try:
    from utils.openapi_discovery import _infer_pagination, _infer_record_shape  # noqa: E402
    from agents.architect_rest import _resource_from_spec_endpoints  # noqa: E402
except ModuleNotFoundError:  # rootdir=src (CI full lane): agents/utils == src/agents, src/utils
    from agents.tool_generator.utils.openapi_discovery import (  # noqa: E402
        _infer_pagination,
        _infer_record_shape,
    )
    from agents.tool_generator.agents.architect_rest import (  # noqa: E402
        _resource_from_spec_endpoints,
    )


# ---------------------------------------------------------------------------
# Fix 1 — architect_rest collapses a trailing id-like item param (asana)
# ---------------------------------------------------------------------------

def _grouping_key(path):
    cleaned = re.sub(r"\{[^/{}]+\}", "", path).rstrip("/")
    return cleaned or "/"


def _rc(resource_path, path):
    """Build a ResourceConfig from a single item/collection GET at `path`."""
    return _resource_from_spec_endpoints(resource_path, {"GET": {"path": path}})


def test_trailing_id_param_collapsed_to_collection():
    # asana: the only /teams route is GET /teams/{team_gid}; grouping key /teams.
    rc = _rc("/teams", "/teams/{team_gid}")
    assert rc is not None
    assert rc.endpoint == "/teams", (
        f"expected collection endpoint '/teams', got {rc.endpoint!r} — item ops would "
        f"build '{rc.endpoint}/<id>' with an unbound {{team_gid}}"
    )
    assert "team_gid" not in (rc.path_params or []), (
        f"trailing item id must be dropped from path_params, got {rc.path_params!r}"
    )


def test_camelcase_and_gid_id_params_are_id_like():
    for path, param, coll in (
        ("/pet/{petId}", "petId", "/pet"),
        ("/store/order/{orderId}", "orderId", "/store/order"),
        ("/custom_fields/{custom_field_gid}", "custom_field_gid", "/custom_fields"),
        ("/issue/{issueIdOrKey}", "issueIdOrKey", "/issue"),
    ):
        rc = _rc(_grouping_key(path), path)
        assert rc is not None and rc.endpoint == coll, f"{path}: got {rc.endpoint!r}"
        assert param not in (rc.path_params or [])


def test_interior_param_preserved_when_no_trailing_id():
    # /repos/{owner}/{repo}/commits — no trailing id; interior scoping params stay.
    rc = _rc("/repos/commits", "/repos/{owner}/{repo}/commits")
    assert rc is not None
    assert rc.endpoint == "/repos/{owner}/{repo}/commits"
    assert "owner" in rc.path_params and "repo" in rc.path_params


def test_interior_params_kept_but_trailing_id_collapsed():
    # Interior scoping params ({owner}/{repo}) are kept; only the trailing
    # id-like item param ({comment_id}) is collapsed to the collection.
    rc = _rc("/repos/comments", "/repos/{owner}/{repo}/comments/{comment_id}")
    assert rc is not None
    assert rc.endpoint == "/repos/{owner}/{repo}/comments"
    assert "owner" in rc.path_params and "repo" in rc.path_params
    assert "comment_id" not in (rc.path_params or [])


def test_trailing_selector_param_preserved_266_rescue():
    # Spotify /me/top/{type} — {type} is a required SELECTOR, not an id: keep it.
    rc = _rc("/me/top", "/me/top/{type}")
    assert rc is not None
    assert rc.endpoint == "/me/top/{type}", (
        f"trailing non-id selector must be preserved (#266), got {rc.endpoint!r}"
    )
    assert "type" in (rc.path_params or [])


# ---------------------------------------------------------------------------
# Fix 2 — jira offset pagination detected from startAt (openapi_discovery)
# ---------------------------------------------------------------------------

def test_infer_pagination_jira_startat_is_offset():
    params = [
        {"name": "startAt", "in": "query", "schema": {"type": "integer"}},
        {"name": "maxResults", "in": "query", "schema": {"type": "integer"}},
    ]
    out = _infer_pagination({}, params)
    assert out.get("pagination_type") == "offset", f"got {out!r}"
    assert out.get("pagination_param") == "startAt"
    assert out.get("limit_param") == "maxResults"


# ---------------------------------------------------------------------------
# Fix 3 — single-object endpoints are not mis-read as collections
# ---------------------------------------------------------------------------

def _resp(schema):
    return {"200": {"content": {"application/json": {"schema": schema}}}}


def test_entity_with_nested_paginated_subobject_is_not_a_collection():
    # jira /myself: a user object that happens to contain a paginated
    # applicationRoles sub-object. Must NOT extract applicationRoles.items.
    schema = {
        "type": "object",
        "properties": {
            "accountId": {"type": "string"},
            "emailAddress": {"type": "string"},
            "displayName": {"type": "string"},
            "active": {"type": "boolean"},
            "applicationRoles": {
                "type": "object",
                "properties": {
                    "size": {"type": "integer"},
                    "items": {"type": "array", "items": {"properties": {"key": {}}}},
                },
            },
        },
    }
    out = _infer_record_shape({}, _resp(schema))
    assert out.get("response_data_key", "") == "", (
        f"single user entity must be the record itself, got data_key="
        f"{out.get('response_data_key')!r}"
    )


def test_entity_with_incidental_toplevel_array_is_not_a_collection():
    # jira /serverInfo: a serverInfo object with an incidental healthChecks array
    # and no paging metadata. Must NOT extract healthChecks.
    schema = {
        "type": "object",
        "properties": {
            "baseUrl": {"type": "string"},
            "version": {"type": "string"},
            "deploymentType": {"type": "string"},
            "buildNumber": {"type": "integer"},
            "serverTitle": {"type": "string"},
            "healthChecks": {"type": "array", "items": {"properties": {"name": {}}}},
        },
    }
    out = _infer_record_shape({}, _resp(schema))
    assert out.get("response_data_key", "") == "", (
        f"serverInfo entity must be the record itself, got data_key="
        f"{out.get('response_data_key')!r}"
    )


def test_real_collection_with_paging_meta_still_extracts():
    # jira /search: {issues:[...], startAt, maxResults, total} — a genuine paginated
    # collection with a NON-standard data key. Paging metadata is the signal.
    schema = {
        "type": "object",
        "properties": {
            "startAt": {"type": "integer"},
            "maxResults": {"type": "integer"},
            "total": {"type": "integer"},
            "issues": {"type": "array", "items": {"properties": {"id": {}}}},
        },
    }
    out = _infer_record_shape({}, _resp(schema))
    assert out.get("response_data_key") == "issues", f"got {out!r}"


def test_thin_wrapper_nested_collection_still_extracts():
    # Spotify /me/following: {"artists": {"items": [...], "cursors": {...}}} — a thin
    # single-key wrapper. Must still descend into artists.items.
    schema = {
        "type": "object",
        "properties": {
            "artists": {
                "type": "object",
                "properties": {
                    "items": {"type": "array", "items": {"properties": {"id": {}}}},
                    "cursors": {"type": "object", "properties": {"after": {"type": "string"}}},
                },
            },
        },
    }
    out = _infer_record_shape({}, _resp(schema))
    assert out.get("response_data_key") == "artists.items", f"got {out!r}"
