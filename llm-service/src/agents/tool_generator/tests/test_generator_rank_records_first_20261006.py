"""The resources kept from a large spec are the ones that hold records.

Found 2026-10-06 regenerating ``t-github`` from GitHub's own OpenAPI spec
(1,232 operations, 40 resources kept). The cut kept ``/zen`` (one string),
``/emojis`` (a name -> URL map), ``/octocat``, ``/meta``, ``/versions`` and
``/rate_limit``, and of the per-repo collections only ``hooks`` and
``labels``: no issues, pulls or commits. Each namespace got one slot per
round-robin round, and within ``repos`` the order was CRUD first, so admin
objects (hooks, rulesets, runners) beat the read-only record lists.

THE CLASS. A cut that ranks on what an endpoint lets you do (list, CRUD)
and not on what it returns, so a scalar or a map outranks a list of records.
Now the rank is: list -> records shape (the spec's response is a list of
objects) -> how many GET routes sit under it -> CRUD -> depth -> name, and
the cut gives each namespace one slot, then fills by rank across them.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from agents.tool_generator.agents import architect_rest
from agents.tool_generator.agents.architect_rest import build_rest_spec
from agents.tool_generator.agents.discoverer import build_contract_from_spec

_REPO = "/repos/{owner}/{repo}"


def _resp(schema: dict) -> dict:
    return {"200": {"description": "ok", "content": {"application/json": {"schema": schema}}}}


def _op(op_id: str, schema: dict | None = None) -> dict:
    out = {"operationId": op_id, "summary": op_id}
    out["responses"] = _resp(schema) if schema else {"200": {"description": "ok"}}
    return out


_RECORD = {"type": "object", "properties": {"id": {"type": "integer"}, "updated_at": {"type": "string", "format": "date-time"}}}
_RECORDS = {"type": "array", "items": _RECORD}


def _github_shaped() -> dict:
    paths: dict = {
        # Not records: one string, a map, a list of strings.
        "/zen": {"get": _op("meta/get-zen", {"type": "string"})},
        "/octocat": {"get": _op("meta/get-octocat", {"type": "string"})},
        "/emojis": {"get": _op("emojis/get", {"type": "object", "additionalProperties": {"type": "string"}})},
        "/versions": {"get": _op("meta/get-all-versions", {"type": "array", "items": {"type": "string"}})},
    }
    # Read-only record lists, each with routes under it.
    for name, key in (("issues", "issue_number"), ("pulls", "pull_number"), ("commits", "ref")):
        paths[f"{_REPO}/{name}"] = {"get": _op(f"repos/list-{name}", _RECORDS)}
        paths[f"{_REPO}/{name}/{{{key}}}"] = {"get": _op(f"repos/get-{name}", _RECORD)}
        paths[f"{_REPO}/{name}/{{{key}}}/comments"] = {"get": _op(f"repos/list-{name}-comments", _RECORDS)}
    # Admin objects with full CRUD and nothing to read under them.
    for name, key in (("hooks", "hook_id"), ("labels", "name"), ("rulesets", "ruleset_id")):
        paths[f"{_REPO}/{name}"] = {"get": _op(f"repos/list-{name}", _RECORDS), "post": _op(f"repos/create-{name}")}
        paths[f"{_REPO}/{name}/{{{key}}}"] = {
            "get": _op(f"repos/get-{name}", _RECORD),
            "patch": _op(f"repos/update-{name}"),
            "delete": _op(f"repos/delete-{name}"),
        }
    paths["/gists"] = {"get": _op("gists/list", _RECORDS)}
    return {
        "openapi": "3.0.0",
        "info": {"title": "GitHub-shaped", "version": "1"},
        "servers": [{"url": "https://api.github.example"}],
        "paths": paths,
    }


def _kept(monkeypatch, cap: int) -> list[str]:
    monkeypatch.setattr(architect_rest, "_MAX_RESOURCES", cap)
    contract = asyncio.run(build_contract_from_spec(
        "t-shaped", openapi_spec=json.dumps(_github_shaped()), base_url="https://api.github.example",
    ))
    return [rc.endpoint for rc in build_rest_spec(contract).resources]


@pytest.mark.parametrize("cap", [5, 6])
def test_record_lists_are_kept_ahead_of_scalars_maps_and_admin_objects(monkeypatch, cap):
    kept = _kept(monkeypatch, cap)
    assert len(kept) == cap
    for name in ("issues", "pulls", "commits"):
        assert f"{_REPO}/{name}" in kept, kept
    for path in ("/zen", "/octocat", "/emojis", "/versions"):
        assert path not in kept, kept


def test_with_room_for_everything_nothing_is_dropped(monkeypatch):
    kept = _kept(monkeypatch, 100)
    assert {"/zen", "/emojis", f"{_REPO}/issues", f"{_REPO}/hooks"} <= set(kept)
