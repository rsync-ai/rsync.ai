"""A large spec is ranked whole before it is cut (KI-GENERATOR-500-OPERATION-CUTOFF).

THE BUG. The discoverer passed only an API spec's first 500 operations, in the
order the spec lists them, to the architect (``names[:500]``,
``endpoint_dicts[:500]``), and the orchestrator did the same for the researcher
(``parsed.endpoints[:500]``). The architect then ranked only those, so a spec
that lists read-only or admin groups first got a connector built from them, and
the run read as a success: a synthetic 6,000-operation spec gave 40 resources,
all from its first 45 of 1,000 groups.

THE CLASS. A list cut in document order before the ranking that decides what
is kept. Pinned here at both cuts: the discoverer's operations summary (what the
architect builds from) and the orchestrator's endpoint list (what the
researcher reads). Both now go through ``architect_rest.select_spec_endpoints``,
which groups and ranks every operation exactly as the architect does and keeps
only the top resources' endpoints.

The spec below lists 250 read-only groups first (500 operations) and 45
full-CRUD groups after them, each with a write-only action. The architect's
ranking prefers full-CRUD collections, so the connector must be built from the
CRUD groups. The read-only groups spell the workspace param ``{team_id}`` and
the CRUD groups ``{team_Id}``; the API-wide spelling (``team_id``) must win
even though only CRUD groups are passed on.
"""
from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agents.tool_generator.agents import architect_rest
from agents.tool_generator.agents import discoverer as disc
from agents.tool_generator.agents.architect_rest import (
    SPEC_SUMMARY_MAX_OPERATIONS,
    _MAX_RESOURCES,
    build_rest_spec,
    select_spec_endpoints,
)
from agents.tool_generator.agents.discoverer import build_contract_from_spec
from agents.tool_generator.agents.orchestrator import AgentOrchestrator

_READ_ONLY_GROUPS = 250  # 2 operations each, listed first
_CRUD_GROUPS = 45  # 6 operations each, listed after
_OPERATIONS = _READ_ONLY_GROUPS * 2 + _CRUD_GROUPS * 6
_SPEC_URL = "https://api.example.com/openapi.json"


def _op(op_id: str) -> dict:
    return {"operationId": op_id, "summary": op_id, "responses": {"200": {"description": "ok"}}}


def _spec(read_only: int = _READ_ONLY_GROUPS, crud: int = _CRUD_GROUPS) -> dict:
    paths: dict = {}
    for i in range(read_only):
        paths[f"/ws/{{team_id}}/early{i:03d}"] = {"get": _op(f"listEarly{i:03d}")}
        paths[f"/ws/{{team_id}}/early{i:03d}/{{early_id}}"] = {"get": _op(f"getEarly{i:03d}")}
    for i in range(crud):
        paths[f"/ws/{{team_Id}}/late{i:02d}"] = {
            "get": _op(f"listLate{i:02d}"),
            "post": _op(f"createLate{i:02d}"),
        }
        paths[f"/ws/{{team_Id}}/late{i:02d}/{{late_id}}"] = {
            "get": _op(f"getLate{i:02d}"),
            "patch": _op(f"updateLate{i:02d}"),
            "delete": _op(f"deleteLate{i:02d}"),
        }
        paths[f"/ws/{{team_Id}}/late{i:02d}/{{late_id}}/archive"] = {
            "post": _op(f"archiveLate{i:02d}"),
        }
    return {
        "openapi": "3.0.0",
        "info": {"title": "Widgets", "version": "1"},
        "servers": [{"url": "https://api.widgets.example.com"}],
        "paths": paths,
    }


def _build(spec: dict):
    contract = asyncio.run(build_contract_from_spec(
        "widgets", openapi_spec=json.dumps(spec), base_url="https://api.widgets.example.com",
    ))
    return contract, build_rest_spec(contract)


def _late_groups(paths) -> set:
    return {int(m.group(1)) for p in paths if (m := re.search(r"/late(\d\d)(?:/|$)", p))}


def test_the_connector_is_built_from_the_best_resources_not_the_first_listed():
    contract, spec = _build(_spec())
    names = {rc.name for rc in spec.resources}
    assert names == {f"ws_late{i:02d}" for i in range(_MAX_RESOURCES)}
    assert all(rc.supports_create and rc.supports_update and rc.supports_delete for rc in spec.resources)


def test_only_the_kept_resources_endpoints_ride_the_session_and_the_real_total_is_kept():
    contract, _ = _build(_spec())
    summary = contract.metadata["operations_summary"]
    assert summary["total"] == _OPERATIONS
    paths = [ep["path"] for ep in summary["endpoints"]]
    # 40 kept groups × 6 operations, the write-only archive action included.
    assert len(paths) == _MAX_RESOURCES * 6
    assert _late_groups(paths) == set(range(_MAX_RESOURCES))
    assert not any("/early" in p for p in paths)
    assert sum(p.endswith("/archive") for p in paths) == _MAX_RESOURCES
    assert summary["names"] == [ep["operation_id"] for ep in summary["endpoints"]]
    assert len(summary["resources_dropped"]) == _READ_ONLY_GROUPS + _CRUD_GROUPS - _MAX_RESOURCES


def test_each_path_param_keeps_its_api_wide_spelling():
    contract, spec = _build(_spec())
    # team_id (500 uses) beats team_Id (270) across the WHOLE spec, though only
    # team_Id routes are passed on: the generated code binds a placeholder by
    # exact name from the connection config.
    for ep in contract.metadata["operations_summary"]["endpoints"]:
        assert "{team_id}" in ep["path"], ep["path"]
    for rc in spec.resources:
        assert "{team_id}" in rc.endpoint and "{team_Id}" not in rc.endpoint, rc.endpoint


def test_the_user_is_told_how_many_resources_and_operations_were_considered():
    _, spec = _build(_spec())
    original = _READ_ONLY_GROUPS + _CRUD_GROUPS
    assert spec.metadata["resource_cap_original_count"] == original
    assert len(spec.metadata["resource_cap_dropped"]) == original - _MAX_RESOURCES
    assert "ws_late40" in spec.metadata["resource_cap_dropped"]
    warning = next(w for w in spec.qa_warnings or [] if w.startswith("Included "))
    assert f"Included {_MAX_RESOURCES} of {original} resources" in warning
    assert f"ranked across all {_OPERATIONS} operations in the spec" in warning


def test_the_cut_builds_exactly_what_ranking_the_whole_spec_builds(monkeypatch):
    contract, cut = _build(_spec())
    monkeypatch.setattr(architect_rest, "SPEC_SUMMARY_MAX_OPERATIONS", 10**9)
    whole_contract, whole = _build(_spec())
    assert len(whole_contract.metadata["operations_summary"]["endpoints"]) == _OPERATIONS
    by_name = lambda s: {rc.name: rc.model_dump() for rc in s.resources}  # noqa: E731
    assert by_name(cut) == by_name(whole)
    assert cut.metadata == whole.metadata
    assert cut.qa_warnings == whole.qa_warnings


def test_a_spec_within_the_limit_is_passed_on_whole_in_spec_order():
    spec = _spec(read_only=100, crud=10)  # 260 operations
    contract, _ = _build(spec)
    summary = contract.metadata["operations_summary"]
    assert summary["total"] == 260 <= SPEC_SUMMARY_MAX_OPERATIONS
    assert len(summary["endpoints"]) == 260
    assert "resources_dropped" not in summary
    endpoints = [{"path": "/a", "method": "GET"}, {"path": "/b", "method": "GET"}]
    out, dropped = select_spec_endpoints(endpoints)
    assert out == endpoints and out is not endpoints and dropped == []


@pytest.mark.asyncio
async def test_the_researcher_reads_the_best_resources_not_the_first_listed(monkeypatch):
    monkeypatch.setattr(disc, "_fetch_spec_body", AsyncMock(return_value=json.dumps(_spec())))
    ctx = SimpleNamespace(docs_url=_SPEC_URL, api_name="widgets", documentation_result=None)
    logged: list = []
    fake_self = SimpleNamespace(log=lambda msg, level="info", **_: logged.append(msg))
    await AgentOrchestrator._augment_endpoints_from_openapi_url(fake_self, ctx)
    paths = [ep["path"] for ep in ctx.documentation_result.api_endpoints]
    assert len(paths) == _MAX_RESOURCES * 6
    assert _late_groups(paths) == set(range(_MAX_RESOURCES))
    assert not any("/early" in p for p in paths)
    assert f"## Endpoints ({_MAX_RESOURCES * 6} of {_OPERATIONS} total" in ctx.documentation_result.documentation
    assert any(f"kept {_MAX_RESOURCES * 6} of {_OPERATIONS} endpoints" in m for m in logged)
