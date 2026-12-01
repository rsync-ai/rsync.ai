"""A generated REST connector asks for the path IDs its tables need, and lists a
table only once its IDs are set.

THE BUG (ClickUp on app.rsync.ai, 2026-10-04). ClickUp's tasks live under
``/v2/list/{list_id}/task`` and ``/v2/team/{team_Id}/task``. The generator made
``list_id``/``team_Id`` optional connection settings, so the form tucked them
under "Advanced settings" with the text "Path parameter 'list_id' used by
endpoint(s) like …". The connection test needs no ID, so the connection saved
without one; the table picker then offered all 40 tables, and every sync of an
ID-scoped table failed at run time with "Missing required path parameter".

Bug class: a table the connection cannot read is offered as if it could be, and
the setting that would make it readable is hidden. Fix, in the generator only:
  * each path ID is a ``ui_tier: "basic"`` field (shown up front, still
    optional — each ID is needed only by some tables) whose text names the
    tables that need it;
  * ``discover_schema`` leaves out a table whose endpoint has a ``{placeholder}``
    the connection config does not set, using the same rule as
    ``_make_request_v2`` (None or "" is missing).
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

try:  # dual-convention import (rootdir=tool_generator vs rootdir=src)
    from agents.architect_rest import _merge_path_param_fields
    from generator.builder import ConnectorBuilder
    from schemas.spec import (
        AuthConfig,
        AuthType,
        ConfigField,
        ConnectorCategory,
        ConnectorSpec,
        ParameterType,
        ResourceConfig,
        create_api_operations,
    )
except ModuleNotFoundError:  # rootdir=src (CI full lane)
    from agents.tool_generator.agents.architect_rest import _merge_path_param_fields
    from agents.tool_generator.generator.builder import ConnectorBuilder
    from agents.tool_generator.schemas.spec import (
        AuthConfig,
        AuthType,
        ConfigField,
        ConnectorCategory,
        ConnectorSpec,
        ParameterType,
        ResourceConfig,
        create_api_operations,
    )

_SHARED_CONNECTORS = Path(__file__).resolve().parents[5] / "shared" / "mcp-connectors"


def _res(name, endpoint):
    params = [s[1:-1] for s in endpoint.strip("/").split("/") if s.startswith("{")]
    return ResourceConfig(name=name, endpoint=endpoint, supports_list=True, path_params=params)


# ClickUp's shapes: two list-scoped tables, one team-scoped, one item route
# (terminal ID — never a connection setting), one table that needs no ID.
_CLICKUP = [
    _res("list_task", "/v2/list/{list_id}/task"),
    _res("list_comment", "/v2/list/{list_id}/comment"),
    _res("team_task", "/v2/team/{team_Id}/task"),
    _res("task", "/v2/task/{task_id}"),
    _res("team", "/v2/team"),
]


def _fields(resources, existing=()):
    return {f.name: f for f in _merge_path_param_fields(list(existing), resources)}


# ---------------------------------------------------------------------------
# 1. The form shows each path ID up front and says which tables need it
# ---------------------------------------------------------------------------

def test_path_id_is_a_basic_field_that_names_the_tables_needing_it():
    fields = _fields(_CLICKUP)
    assert set(fields) == {"list_id", "team_Id"}  # task_id is terminal: not a setting

    list_id = fields["list_id"]
    assert list_id.ui_tier == "basic"
    assert list_id.required is False  # optional: only some tables need it
    assert "list_task" in list_id.description and "list_comment" in list_id.description
    assert "team_task" not in list_id.description
    assert "Leave empty" in list_id.description
    assert "team_task" in fields["team_Id"].description


def test_a_long_table_list_is_capped():
    resources = [_res(f"space_t{i}", f"/v2/space/{{space_id}}/t{i}") for i in range(7)]
    desc = _fields(resources)["space_id"].description
    assert "space_t0" in desc and "space_t4" in desc
    assert "space_t5" not in desc and "and 2 more" in desc


def test_a_field_the_spec_already_declares_is_left_alone():
    declared = ConfigField(name="list_id", type=ParameterType.STRING, required=True,
                           description="declared by the vendor")
    fields = _fields(_CLICKUP, existing=[declared])
    assert fields["list_id"] is declared
    assert fields["list_id"].ui_tier is None


# ---------------------------------------------------------------------------
# 2. metadata.json carries ui_tier in both schema blocks the UI reads
# ---------------------------------------------------------------------------

def _spec(resources, config_fields):
    return ConnectorSpec(
        name="pid_up_front", display_name="Pid Up Front", version="1.0.0",
        description="path-id fixture",
        category=ConnectorCategory.API_SAAS,
        supports_source=True, supports_destination=False,
        base_url="https://api.test.com/api",
        auth=AuthConfig(type=AuthType.API_KEY, header_name="Authorization",
                        header_prefix="", env_var="MCP_API_KEY"),
        operations=create_api_operations(),
        resources=resources,
        # As dicts: under the CI lane's import convention architect_rest's
        # ConfigField is a different class object from this file's.
        config_fields=[f.model_dump() for f in config_fields],
    )


def test_metadata_emits_ui_tier_in_both_schemas():
    api_key = ConfigField(name="api_key", type=ParameterType.STRING, required=False, secret=True)
    fields = _merge_path_param_fields([api_key], _CLICKUP)
    meta = json.loads(ConnectorBuilder().build(_spec(_CLICKUP, fields)).metadata)
    for block in ("configuration_schema", "config_schema"):
        props = meta[block]["properties"]
        assert props["list_id"]["ui_tier"] == "basic", block
        assert props["team_Id"]["ui_tier"] == "basic", block
        assert "ui_tier" not in props["api_key"], block  # control: no tier, no key


# ---------------------------------------------------------------------------
# 3. The table picker lists a table only once its path IDs are set
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def connector_cls(tmp_path_factory):
    # Item-only routes reach the spec as a get-only resource with no
    # placeholder (#1386 S3), so "folder" here needs no ID either.
    folder = ResourceConfig(name="folder", endpoint="/v2/folder", supports_list=False,
                            supports_get=True)
    resources = [r for r in _CLICKUP if r.name != "task"] + [
        folder, _res("view_task", "/v2/team/{team_Id}/list/{list_id}/view")]
    code = ConnectorBuilder().build(_spec(resources, _merge_path_param_fields([], resources))).code
    path = tmp_path_factory.mktemp("pid_up_front") / "connector.py"
    path.write_text(code)
    sys.path.insert(0, str(_SHARED_CONNECTORS))  # base_connector, as in the image
    try:
        spec = importlib.util.spec_from_file_location("pid_up_front_connector", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(str(_SHARED_CONNECTORS))
    return mod.PidUpFrontConnector


def _discover(cls, config):
    conn = cls()
    probed = []
    conn.test_connection = lambda cfg: {"success": True}

    def _probe(method, endpoint, cfg, params=None, **kw):
        probed.append(endpoint)
        return {"success": False}

    conn._make_request = _probe
    out = conn.discover_schema({"config": dict(config)})
    assert out["success"] is True
    names = [t["name"] for t in out["tables"]]
    assert out["total_tables"] == len(names)
    return names, probed


def test_picker_hides_a_table_whose_path_id_is_unset(connector_cls):
    names, probed = _discover(connector_cls, {})
    # Control: tables that need no ID are always listed.
    assert {"team", "folder"} <= set(names)
    assert not {"list_task", "list_comment", "team_task", "view_task"} & set(names)
    assert not any("{" in e for e in probed), probed  # no doomed probe either


def test_picker_lists_the_table_once_its_path_id_is_set(connector_cls):
    names, probed = _discover(connector_cls, {"list_id": "901222911371"})
    assert {"list_task", "list_comment", "team"} <= set(names)
    assert "team_task" not in names
    assert "view_task" not in names  # needs team_Id too
    assert "/v2/list/{list_id}/task" in probed


def test_an_empty_path_id_counts_as_unset(connector_cls):
    names, _ = _discover(connector_cls, {"list_id": "", "team_Id": None})
    assert not {"list_task", "team_task"} & set(names)


def test_every_path_id_set_lists_every_table(connector_cls):
    names, _ = _discover(connector_cls, {"list_id": "1", "team_Id": "2"})
    assert {"list_task", "list_comment", "team_task", "view_task", "team"} <= set(names)


# ---------------------------------------------------------------------------
# 4. A hidden table says which setting it needs (found on app.rsync.ai,
#    2026-10-05: list_id blanked on a ClickUp connection whose pipeline syncs
#    list_task). The pipeline's discovery saw list_task gone and asked the user
#    to approve DROPPING its destination table, then failed the run as a silent
#    drop. The connector knew why it left the table out; now it says so, and
#    the run asks for the setting instead.
# ---------------------------------------------------------------------------

def _needing(cls, config):
    conn = cls()
    conn.test_connection = lambda cfg: {"success": True}
    conn._make_request = lambda *a, **kw: {"success": False}
    out = conn.discover_schema({"config": dict(config)})
    return {t["name"]: t["missing_settings"] for t in out["tables_needing_settings"]}


def test_a_hidden_table_names_the_settings_it_needs(connector_cls):
    needing = _needing(connector_cls, {})
    assert needing["list_task"] == ["list_id"]
    assert needing["team_task"] == ["team_Id"]
    assert needing["view_task"] == ["team_Id", "list_id"]
    assert "team" not in needing  # control: a table that needs no ID is listed, not here


def test_a_table_needs_only_the_settings_still_unset(connector_cls):
    needing = _needing(connector_cls, {"team_Id": "2"})
    assert needing["view_task"] == ["list_id"]
    assert "team_task" not in needing


def test_nothing_needs_a_setting_once_every_id_is_set(connector_cls):
    assert _needing(connector_cls, {"list_id": "1", "team_Id": "2"}) == {}


def test_a_sync_of_the_hidden_table_names_the_setting_it_needs(connector_cls):
    # The run reads this text to name the setting (orchestrator
    # executor/missing_config.go missingPathParamRe): keep the two in step.
    conn = connector_cls()
    out = conn.export({"config": {}, "table": "list_task"})
    assert out.get("success") is False
    assert "Missing required path parameter 'list_id'" in str(out.get("error")), out
