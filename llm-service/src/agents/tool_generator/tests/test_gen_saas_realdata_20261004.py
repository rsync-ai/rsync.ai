"""RED→GREEN regression for the 2026-10-04 real-SaaS round (ClickUp + HubSpot).

Found by generating ClickUp and HubSpot on app.rsync.ai and running the generated
connectors against free dev accounts seeded with known rows (ClickUp: 120 tasks in
one list). Every defect below made the connector return a WRONG answer on real
data while the generation itself reported success.

  S1  auth prefix guessed over the spec's own words: ClickUp's apiKey scheme sits
      in the Authorization header and its description documents the personal
      token as ``Authorization: pk_...`` (no scheme). The generator forced
      ``Bearer`` onto every empty Authorization prefix, so every call 401'd.
      Bug class: a spec that DOCUMENTS the header's exact shape is overridden by
      a default.

  S2  pagination facts guessed over the spec's own words: ClickUp's ``page``
      param says "Page to fetch (starts at 0)" and declares no page-size param.
      The generator emitted no page origin (runtime started at 1, skipping tasks
      1-100), invented an undeclared ``limit`` (so a 20-row page read as "the
      end"), and modelled a Unix-ms ``start`` (comment keyset) as an offset.
      Bug class: a pagination fact the spec states — page origin, absent size
      param, a timestamp-typed ``start`` — is replaced by an idiomatic default.
      Runtime half: shared/mcp-connectors/tests/test_page_numbering_and_end_flags.py.

  S3  capabilities claimed for routes the spec never declared: ClickUp's
      ``/v2/task/{task_id}`` (item-only) became ``list_task``, sub-path actions
      (``/v2/task/{task_id}/time``) were folded in as ``create_task``/``delete_task``
      on the parent, and the 132-row workspace task list was cut by the resource
      cap while GET-by-id-only resources were kept. Bug class: a tool's route is
      inferred from a neighbour instead of read from the spec — every verb must be
      a declared route of the right shape (collection vs item).
"""
from __future__ import annotations

import os
import sys

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

try:  # dual-convention import (rootdir=tool_generator vs rootdir=src)
    from agents.architect_rest import (
        _build_auth_config,
        _build_resources,
        _reconcile_auth_with_spec,
        _resource_from_spec_endpoints,
    )
    from generator.builder import ConnectorBuilder
    from schemas.contract import Dimension, Fact, FactSource, empty_contract
    from schemas.spec import (
        AuthConfig,
        AuthType,
        ConnectorCategory,
        ConnectorSpec,
        ResourceConfig,
        create_api_operations,
    )
    from utils.openapi_discovery import (
        _detect_spec_version,
        _infer_pagination,
        auth_schemes_by_type,
        parse_security_schemes,
    )
except ModuleNotFoundError:  # rootdir=src (CI full lane)
    from agents.tool_generator.agents.architect_rest import (
        _build_auth_config,
        _build_resources,
        _reconcile_auth_with_spec,
        _resource_from_spec_endpoints,
    )
    from agents.tool_generator.generator.builder import ConnectorBuilder
    from agents.tool_generator.schemas.contract import (
        Dimension,
        Fact,
        FactSource,
        empty_contract,
    )
    from agents.tool_generator.schemas.spec import (
        AuthConfig,
        AuthType,
        ConnectorCategory,
        ConnectorSpec,
        ResourceConfig,
        create_api_operations,
    )
    from agents.tool_generator.utils.openapi_discovery import (
        _detect_spec_version,
        _infer_pagination,
        auth_schemes_by_type,
        parse_security_schemes,
    )


# ===========================================================================
# S1 — a documented bare Authorization token is not forced to "Bearer"
# ===========================================================================

# Verbatim from ClickUp's published OpenAPI spec (components.securitySchemes).
_CLICKUP_DESCRIPTION = (
    "API token required for authentication. Two types of tokens are supported:\n"
    "**Personal API Key** Obtain from ClickUp's settings page under 'Apps' and add "
    "it to the header as `Authorization: pk_...`\n"
    "**OAuth2 Access Token** Generated through the OAuth2 flow and add it to the "
    "header as `Authorization: Bearer {access_token}`"
)


def _authorization_apikey_schemes(description=None):
    scheme = {"name": "Authorization", "type": "apiKey", "in": "header"}
    if description is not None:
        scheme["description"] = description
    spec = {
        "openapi": "3.0.0",
        "info": {"title": "t", "version": "1"},
        "paths": {},
        "components": {"securitySchemes": {"Authorization_Token": scheme}},
        "security": [{"Authorization_Token": []}],
    }
    return parse_security_schemes(spec, _detect_spec_version(spec))


def _prefix_for(description):
    by_type = auth_schemes_by_type(_authorization_apikey_schemes(description))
    _, header, prefix, _ = _reconcile_auth_with_spec(
        AuthType.API_KEY, "Authorization", "", None, by_type)
    assert header == "Authorization"
    return prefix


def test_s1_clickup_documented_bare_token_keeps_empty_prefix():
    assert _prefix_for(_CLICKUP_DESCRIPTION) == ""


def test_s1_placeholder_examples_count_as_bare():
    for desc in (
        "Send `Authorization: <YOUR_API_KEY>` on every request.",
        "Header: Authorization: {api_key}",
        'Use "Authorization: YOUR_TOKEN".',
    ):
        assert _prefix_for(desc) == "", desc


def test_s1_undocumented_or_bearer_documented_still_defaults_bearer():
    # SendGrid/Square shape: no description at all → the Bearer default stands.
    assert _prefix_for(None) == "Bearer"
    assert _prefix_for("Your API key.") == "Bearer"
    assert _prefix_for("Send `Authorization: Bearer <key>`.") == "Bearer"
    # Prose after the colon is not an example of the header value.
    assert _prefix_for("Authorization: the key from your settings page.") == "Bearer"


def test_s1_clickup_contract_end_to_end_emits_bare_auth():
    """The whole _build_auth_config path, default + supported method, from the
    real ClickUp scheme: neither may carry 'Bearer'."""
    c = empty_contract("clickup", "clickup")
    for dim, val in (
        (Dimension.PROTOCOL, "openapi"),
        (Dimension.BASE_URL, "https://api.clickup.com/api"),
        (Dimension.AUTH_TYPE, "api_key"),
    ):
        c.set_fact(Fact(dimension=dim, value=val, confidence=1.0,
                        source=FactSource.OPENAPI_SPEC))
    c.metadata["openapi_auth_schemes"] = auth_schemes_by_type(
        _authorization_apikey_schemes(_CLICKUP_DESCRIPTION))
    auth = _build_auth_config(c)
    assert auth.type == AuthType.API_KEY
    assert auth.header_name == "Authorization"
    assert auth.header_prefix == ""
    assert [m.header_prefix for m in auth.supported_methods] == [""]


# ===========================================================================
# S2 — pagination facts come from the spec, not from idiomatic defaults
# ===========================================================================

_SPEC = {"openapi": "3.1.0", "info": {"title": "t", "version": "1"}, "paths": {}}


def _q(name, schema=None, description=None):
    p = {"name": name, "in": "query", "schema": schema or {"type": "integer"}}
    if description is not None:
        p["description"] = description
    return p


def test_s2_clickup_page_param_is_zero_based_and_declares_no_size():
    # Verbatim from ClickUp GET /v2/list/{list_id}/task.
    hint = _infer_pagination(_SPEC, [
        _q("archived", {"type": "boolean"}),
        _q("page", {"contentEncoding": "int32", "type": "integer"},
           "Page to fetch (starts at 0)."),
    ])
    assert hint == {"pagination_type": "page", "pagination_param": "page",
                    "page_start": 0}


def test_s2_page_start_read_from_every_spec_fact():
    zero = (
        ({"type": "integer", "default": 0}, None),
        ({"type": "integer", "minimum": 0}, None),
        ({"type": "integer", "examples": [0]}, None),   # ClickUp /view/{id}/task
        ({"type": "integer", "example": 0}, None),
        ({"type": "integer"}, "Zero-based page index."),
        ({"type": "integer"}, "The page number, 0-indexed."),
    )
    for schema, desc in zero:
        assert _infer_pagination(_SPEC, [_q("page", schema, desc)])["page_start"] == 0, (schema, desc)
    one = (
        ({"type": "integer"}, None),                     # GitHub: nothing said → 1
        ({"type": "integer", "default": 1, "minimum": 0}, None),  # default wins
        ({"type": "integer", "minimum": 1}, None),
        ({"type": "integer"}, "Page number of the results to fetch."),
    )
    for schema, desc in one:
        assert _infer_pagination(_SPEC, [_q("page", schema, desc)])["page_start"] == 1, (schema, desc)


def test_s2_timestamp_start_is_not_an_offset():
    # ClickUp GET /v2/task/{task_id}/comment: `start` is a Unix-ms keyset value.
    hint = _infer_pagination(_SPEC, [
        _q("start", {"contentEncoding": "int32", "type": "integer"},
           "The Unix timestamp (in milliseconds) of the reference comment. "
           "Required for pagination. Must be used in combination with `start_id`."),
        _q("start_id", {"type": "string"}, "The Comment `id` of the reference comment."),
    ])
    assert hint.get("pagination_type") != "offset"
    assert _infer_pagination(
        _SPEC, [_q("start", {"type": "integer", "format": "date-time"})]
    ).get("pagination_type") != "offset"
    # A real index is still an offset (Jira startAt).
    jira = _infer_pagination(_SPEC, [
        _q("startAt", {"type": "integer", "format": "int64"},
           "The index of the first item to return in a page of results (page offset)."),
        _q("maxResults", {"type": "integer"}),
    ])
    assert jira == {"pagination_type": "offset", "pagination_param": "startAt",
                    "limit_param": "maxResults"}


def test_s2_declared_page_without_size_param_sends_no_invented_limit():
    rc = _resource_from_spec_endpoints("/v2/list/{list_id}/task", {"GET": {
        "path": "/v2/list/{list_id}/task",
        "pagination_hint": {"pagination_type": "page", "pagination_param": "page",
                            "page_start": 0},
    }})
    assert rc.pagination_type == "page" and rc.pagination_param == "page"
    assert rc.limit_param == ""
    assert rc.page_start == 0


def test_s2_page_start_reaches_the_generated_connector():
    spec = ConnectorSpec(
        name="s2_pages", display_name="S2 Pages", version="1.0.0",
        description="s2 page_start render fixture",
        category=ConnectorCategory.API_SAAS,
        supports_source=True, supports_destination=False,
        base_url="https://api.test.com/api",
        auth=AuthConfig(type=AuthType.API_KEY, header_name="Authorization",
                        header_prefix="", env_var="MCP_API_KEY"),
        operations=create_api_operations(),
        resources=[
            ResourceConfig(name="tasks", endpoint="/v2/list/{list_id}/task",
                           pagination_type="page", pagination_param="page",
                           limit_param="", page_start=0, supports_list=True),
            ResourceConfig(name="items", endpoint="/items",
                           pagination_type="page", pagination_param="page",
                           supports_list=True),
        ],
    )
    code = ConnectorBuilder().build(spec).code
    start = code.find("def _get_resource_config(")
    body = code[start:code.find("\n    def ", start + 10)]
    tasks = body[body.find('"tasks": {'):body.find('"items": {')]
    items = body[body.find('"items": {'):]
    assert '"page_start": 0,' in tasks, tasks
    assert '"limit_param": "",' in tasks, tasks
    assert '"page_start": 1,' in items, items


# ===========================================================================
# S3 — a resource claims a verb only when the spec declares the route the
# generated connector calls for it
# ===========================================================================
# The generated code calls fixed routes per verb: list → GET {endpoint},
# create → POST {endpoint}, get/update/delete → {endpoint}/{id}. ClickUp's
# generation listed /v2/folder, /v2/task, … (only GET /v2/folder/{folder_id}
# exists → every list 404'd), advertised create on /v2/task (folded from POST
# /v2/task/{task_id}/attachment, /merge, …), kept POST /v2/oauth/token as a
# resource, and let those phantoms push GET /v2/team/{team_Id}/task — the
# workspace's tasks — out of the 40-resource cap.

# Route table of ClickUp's published OpenAPI spec (method + path only).
_CLICKUP_ROUTES = """
PUT DELETE /v2/checklist/{checklist_id}
POST /v2/checklist/{checklist_id}/checklist_item
PUT DELETE /v2/checklist/{checklist_id}/checklist_item/{checklist_item_id}
PUT DELETE /v2/comment/{comment_id}
GET POST /v2/comment/{comment_id}/reply
GET PUT DELETE /v2/folder/{folder_id}
GET /v2/folder/{folder_id}/field
POST DELETE /v2/folder/{folder_id}/guest/{guest_id}
GET POST /v2/folder/{folder_id}/list
POST /v2/folder/{folder_id}/list_template/{template_id}
PUT /v2/folder/{folder_id}/position
GET POST /v2/folder/{folder_id}/view
GET PUT DELETE /v2/goal/{goal_id}
POST /v2/goal/{goal_id}/key_result
GET /v2/group
PUT DELETE /v2/group/{group_id}
PUT DELETE /v2/key_result/{key_result_id}
GET PUT DELETE /v2/list/{list_id}
GET POST /v2/list/{list_id}/comment
GET /v2/list/{list_id}/field
POST DELETE /v2/list/{list_id}/guest/{guest_id}
GET /v2/list/{list_id}/member
GET POST /v2/list/{list_id}/task
POST DELETE /v2/list/{list_id}/task/{task_id}
POST /v2/list/{list_id}/taskTemplate/{template_id}
GET POST /v2/list/{list_id}/view
POST /v2/oauth/token
GET PUT DELETE /v2/space/{space_id}
GET /v2/space/{space_id}/field
GET POST /v2/space/{space_id}/folder
POST /v2/space/{space_id}/folder_template/{template_id}
GET POST /v2/space/{space_id}/list
POST /v2/space/{space_id}/list_template/{template_id}
GET POST /v2/space/{space_id}/tag
PUT DELETE /v2/space/{space_id}/tag/{tag_name}
GET POST /v2/space/{space_id}/view
GET /v2/task/bulk_time_in_status/task_ids
GET PUT DELETE /v2/task/{task_id}
POST /v2/task/{task_id}/attachment
POST /v2/task/{task_id}/checklist
GET POST /v2/task/{task_id}/comment
POST DELETE /v2/task/{task_id}/dependency
POST DELETE /v2/task/{task_id}/field/{field_id}
POST DELETE /v2/task/{task_id}/guest/{guest_id}
POST DELETE /v2/task/{task_id}/link/{links_to}
GET /v2/task/{task_id}/member
POST /v2/task/{task_id}/merge
POST DELETE /v2/task/{task_id}/tag/{tag_name}
GET POST /v2/task/{task_id}/time
PUT DELETE /v2/task/{task_id}/time/{interval_id}
GET /v2/task/{task_id}/time_in_status
GET /v2/team
GET /v2/team/{team_Id}/task
GET POST /v2/team/{team_Id}/time_entries
POST /v2/team/{team_Id}/time_entries/start
GET /v2/team/{team_id}/custom_item
GET /v2/team/{team_id}/customroles
GET /v2/team/{team_id}/field
GET /v2/team/{team_id}/folder_template
GET POST /v2/team/{team_id}/goal
POST /v2/team/{team_id}/group
POST /v2/team/{team_id}/guest
GET PUT DELETE /v2/team/{team_id}/guest/{guest_id}
GET /v2/team/{team_id}/list_template
GET /v2/team/{team_id}/plan
GET /v2/team/{team_id}/seats
GET /v2/team/{team_id}/shared
GET POST /v2/team/{team_id}/space
GET /v2/team/{team_id}/taskTemplate
GET /v2/team/{team_id}/time_entries/current
POST /v2/team/{team_id}/time_entries/stop
DELETE GET POST PUT /v2/team/{team_id}/time_entries/tags
GET DELETE PUT /v2/team/{team_id}/time_entries/{timer_id}
GET /v2/team/{team_id}/time_entries/{timer_id}/history
POST /v2/team/{team_id}/user
GET PUT DELETE /v2/team/{team_id}/user/{user_id}
GET POST /v2/team/{team_id}/view
GET POST /v2/team/{team_id}/webhook
GET /v2/user
GET PUT DELETE /v2/view/{view_id}
GET POST /v2/view/{view_id}/comment
GET /v2/view/{view_id}/task
PUT DELETE /v2/webhook/{webhook_id}
"""

_HUBSPOT_CONTACTS_ROUTES = """
GET POST /crm/v3/objects/contacts
POST /crm/v3/objects/contacts/batch/archive
POST /crm/v3/objects/contacts/batch/create
POST /crm/v3/objects/contacts/batch/read
POST /crm/v3/objects/contacts/batch/update
POST /crm/v3/objects/contacts/batch/upsert
POST /crm/v3/objects/contacts/gdpr-delete
POST /crm/v3/objects/contacts/merge
POST /crm/v3/objects/contacts/search
GET DELETE PATCH /crm/v3/objects/contacts/{contactId}
"""

_PETSTORE_ROUTES = """
POST PUT /pet
GET /pet/findByStatus
GET /pet/findByTags
GET POST DELETE /pet/{petId}
POST /pet/{petId}/uploadImage
GET /store/inventory
POST /store/order
GET DELETE /store/order/{orderId}
POST /user
POST /user/createWithList
GET /user/login
GET /user/logout
GET PUT DELETE /user/{username}
"""


def _routes(table):
    out = []
    for line in table.strip().splitlines():
        *methods, path = line.split()
        out.extend((m, path) for m in methods)
    return out


def _resources_for(routes, hints=True):
    import re as _re

    eps = []
    for method, path in routes:
        ep = {"path": path, "method": method}
        if hints and method == "GET" and not _re.search(r"/\{[^/{}]+\}$", path):
            ep["pagination_hint"] = {"pagination_type": "cursor", "pagination_param": "cursor"}
        eps.append(ep)
    c = empty_contract("s3", "s3")
    c.metadata["operations_summary"] = {"endpoints": eps}
    return {r.name: r for r in _build_resources(c)}, c


def _shape(path):
    import re as _re
    return _re.sub(r"\{[^/{}]+\}", "{}", path.rstrip("/"))


def _assert_every_verb_is_a_declared_route(resources, routes):
    """The class invariant: each claimed capability is a route in the spec."""
    declared = {(m, _shape(p)) for m, p in routes}
    for r in resources.values():
        coll, item = _shape(r.endpoint), _shape(r.endpoint) + "/{}"
        claims = []
        if r.supports_list:
            claims.append((r.list_method, coll))
        if r.supports_get:
            claims.append(("GET", item))
        if r.supports_create:
            claims.append(("POST", coll))
        if r.supports_update:
            claims.append((r.update_method, item))
        if r.supports_delete:
            claims.append(("DELETE", item))
        for claim in claims:
            assert claim in declared, f"{r.name}: {claim} is not a route the spec declares"


def test_s3_every_capability_is_a_declared_route():
    for table in (_CLICKUP_ROUTES, _HUBSPOT_CONTACTS_ROUTES, _PETSTORE_ROUTES):
        routes = _routes(table)
        resources, _ = _resources_for(routes)
        assert resources
        _assert_every_verb_is_a_declared_route(resources, routes)


def test_s3_item_only_route_is_get_by_id_not_a_list():
    resources, _ = _resources_for(_routes("""
GET PUT DELETE /v2/folder/{folder_id}
GET POST /v2/space/{space_id}/folder
"""))
    folder = resources["folder"]
    assert folder.endpoint == "/v2/folder"
    assert not folder.supports_list and folder.supports_get
    assert folder.supports_update and folder.supports_delete and not folder.supports_create
    space_folder = resources["space_folder"]
    assert space_folder.supports_list and space_folder.supports_create
    assert not space_folder.supports_get  # no GET /v2/space/{space_id}/folder/{id}


@pytest.mark.parametrize("hints", [True, False])
def test_s3_collection_get_wins_over_an_item_get_listed_first(hints):
    # Without pagination hints the old tie-break was "first seen" → the item GET.
    resources, _ = _resources_for(_routes("""
GET DELETE PUT /v2/team/{team_id}/time_entries/{timer_id}
GET POST /v2/team/{team_id}/time_entries
"""), hints=hints)
    te = resources["team_time_entries"]
    assert te.endpoint == "/v2/team/{team_id}/time_entries"
    assert te.supports_list and te.supports_get and te.supports_create
    assert te.supports_update and te.supports_delete


def test_s3_sub_path_actions_do_not_become_parent_writes():
    resources, _ = _resources_for(_routes("""
GET PUT DELETE /v2/task/{task_id}
POST /v2/task/{task_id}/attachment
POST /v2/task/{task_id}/merge
GET POST /v2/list/{list_id}/task
"""))
    assert not resources["task"].supports_create  # no POST /v2/task
    assert resources["list_task"].supports_create
    assert set(resources) == {"task", "list_task"}


def test_s3_write_only_sub_collection_keeps_its_own_routes():
    # No readable ancestor: checklist items are a write collection of their own,
    # not a create on /v2/checklist (which the spec does not declare).
    resources, _ = _resources_for(_routes("""
PUT DELETE /v2/checklist/{checklist_id}
POST /v2/checklist/{checklist_id}/checklist_item
PUT DELETE /v2/checklist/{checklist_id}/checklist_item/{checklist_item_id}
"""))
    assert not resources["checklist"].supports_create
    item = resources["checklist_checklist_item"]
    assert item.endpoint == "/v2/checklist/{checklist_id}/checklist_item"
    assert item.supports_create and item.supports_update and item.supports_delete


def test_s3_collection_level_put_delete_are_not_item_writes():
    resources, _ = _resources_for(_routes(
        "DELETE GET POST PUT /v2/team/{team_id}/time_entries/tags"))
    tags = resources["team_time_entries_tags"]
    assert tags.supports_list and tags.supports_create
    assert not (tags.supports_update or tags.supports_delete or tags.supports_get)


def test_s3_versioned_auth_route_is_not_a_resource():
    resources, _ = _resources_for(_routes("""
POST /v2/oauth/token
GET /v2/team
"""))
    assert set(resources) == {"team"}


def test_s3_path_param_spelling_is_one_per_api():
    resources, _ = _resources_for(_routes("""
GET /v2/team/{team_Id}/task
GET /v2/team/{team_id}/space
GET /v2/team/{team_id}/goal
"""))
    assert resources["team_task"].endpoint == "/v2/team/{team_id}/task"
    assert resources["team_task"].path_params == ["team_id"]


def test_s3_cap_keeps_every_list_before_any_get_only_resource(monkeypatch):
    try:
        import agents.architect_rest as ar
    except ModuleNotFoundError:
        import agents.tool_generator.agents.architect_rest as ar
    monkeypatch.setattr(ar, "_MAX_RESOURCES", 4)
    resources, c = _resources_for(_routes("""
GET /v2/team/{team_id}/task
GET /v2/team/{team_id}/space
GET /v2/team/{team_id}/plan
GET PUT DELETE /v2/folder/{folder_id}
GET PUT DELETE /v2/goal/{goal_id}
GET PUT DELETE /v2/view/{view_id}
"""))
    assert {"team_task", "team_space", "team_plan"} <= set(resources)
    assert len(resources) == 4
    assert len(c.metadata["resource_cap_dropped"]) == 2


def test_s3_clickup_keeps_the_workspace_task_list():
    resources, _ = _resources_for(_routes(_CLICKUP_ROUTES))
    for name in ("team_task", "team_space", "list_task", "space_folder", "space_list"):
        assert name in resources and resources[name].supports_list, name
    assert "oauth_token" not in resources
