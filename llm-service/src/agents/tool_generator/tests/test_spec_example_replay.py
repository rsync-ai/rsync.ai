"""Generator-trust P3c: a spec's documented response examples are replayed
through the record reader a generated connector ships with, before it is saved.

A connector that reads 0 rows from an example that documents records would run,
report success and land nothing — the silent partial the trust plan exists to
stop. Covered here, without the fast path (``tests/test_generation_replays_
spec_examples.py`` drives that):

* capture — ``extract_response_examples`` keeps each GET's 2xx example, in
  every place OpenAPI puts one, trimmed and size-bounded, before slim drops them;
* ``resource_configs_from_code`` reads a generated connector's resource configs
  without running its code;
* ``judge`` — which outcome refuses (RPL001) and which only warns;
* the replay itself, in a child process, against the real
  ``shared/mcp-connectors/base_connector.py`` and against a copy that resolves a
  records key one way only — the bug class the dotted-key fix closed, so the
  check is shown to fail for the right reason.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

try:  # dual-convention import (rootdir=tool_generator vs rootdir=src)
    from agents import example_replay as replay
    from agents.architect_rest import build_rest_spec
    from agents.discoverer import build_contract_from_spec
    from generator.builder import ConnectorBuilder
    from utils import openapi_discovery as oad
except ImportError:
    from agents.tool_generator.agents import example_replay as replay
    from agents.tool_generator.agents.architect_rest import build_rest_spec
    from agents.tool_generator.agents.discoverer import build_contract_from_spec
    from agents.tool_generator.generator.builder import ConnectorBuilder
    from agents.tool_generator.utils import openapi_discovery as oad

BASE_CONNECTOR = Path(__file__).resolve().parents[5] / "shared" / "mcp-connectors" / "base_connector.py"

ARTISTS = [
    {"id": "a1", "name": "Nina", "updated_at": "2026-01-01T00:00:00Z"},
    {"id": "a2", "name": "Miles", "updated_at": "2026-01-02T00:00:00Z"},
]


def _openapi(paths: dict, **extra) -> dict:
    return {
        "openapi": "3.0.3",
        "info": {"title": "Music", "version": "1"},
        "servers": [{"url": "https://api.music.test/v1"}],
        "components": {"securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}, **extra},
        "security": [{"bearer": []}],
        "paths": paths,
    }


def _list_get(media: dict, op_id: str = "listArtists") -> dict:
    return {"get": {
        "operationId": op_id,
        "parameters": [
            {"name": "limit", "in": "query", "schema": {"type": "integer"}},
            {"name": "offset", "in": "query", "schema": {"type": "integer"}},
        ],
        "responses": {"200": {"description": "ok", "content": {"application/json": media}}},
    }}


_ARTIST = {"type": "object", "properties": {
    "id": {"type": "string"}, "name": {"type": "string"},
    "updated_at": {"type": "string", "format": "date-time"},
}}

# Records two levels down: the shape whose key generation writes as
# "artists.items", which the runtime once looked up as one literal key.
_NESTED = {"type": "object", "properties": {"artists": {"type": "object", "properties": {
    "items": {"type": "array", "items": _ARTIST},
    "next": {"type": "string", "nullable": True},
}}}}


def _nested_spec(example=None) -> dict:
    media = {"schema": _NESTED}
    media["example"] = example if example is not None else {"artists": {"items": ARTISTS, "next": None}}
    return _openapi({"/artists": _list_get(media)})


def _generate(openapi: dict):
    contract = asyncio.run(build_contract_from_spec(
        "music", openapi_spec=json.dumps(openapi), base_url=openapi["servers"][0]["url"]))
    assert contract is not None and contract.can_generate, getattr(contract, "refusal_reason", None)
    spec = build_rest_spec(contract)
    code = ConnectorBuilder().build(spec).code
    return contract, spec, code


def _one_key_base_connector(tmp_path: Path) -> Path:
    """A copy of base_connector.py whose records/cursor key is looked up as one
    literal key only — the runtime before the dotted-key fix."""
    path = tmp_path / "one_key" / "base_connector.py"
    path.parent.mkdir()
    path.write_text(BASE_CONNECTOR.read_text() + (
        "\n\ndef resolve_key_path(data, path):\n"
        "    if isinstance(data, dict) and path in data:\n"
        "        return data[path]\n"
        "    return _KEY_PATH_MISSING\n"
    ))
    return path


# ── capture ──────────────────────────────────────────────────────────────────

def test_a_media_type_example_is_kept_under_its_get():
    examples = oad.extract_response_examples(_nested_spec())
    assert examples == {"GET /artists": {"artists": {"items": ARTISTS, "next": None}}}


def test_a_named_example_is_followed_through_its_ref():
    spec = _openapi(
        {"/artists": _list_get({"schema": _NESTED, "examples": {"page": {"$ref": "#/components/examples/Page"}}})},
        examples={"Page": {"value": {"artists": {"items": ARTISTS[:1]}}}},
    )
    assert oad.extract_response_examples(spec)["GET /artists"] == {"artists": {"items": ARTISTS[:1]}}


def test_a_schema_example_is_kept_when_the_media_type_has_none():
    schema = dict(_NESTED, example={"artists": {"items": ARTISTS}})
    spec = _openapi({"/artists": _list_get({"schema": schema})})
    assert oad.extract_response_examples(spec)["GET /artists"] == {"artists": {"items": ARTISTS}}


def test_a_swagger2_example_is_kept():
    spec = {
        "swagger": "2.0", "info": {"title": "Music", "version": "1"}, "host": "api.music.test",
        "paths": {"/artists": {"get": {"responses": {"200": {
            "description": "ok", "schema": {"type": "array", "items": _ARTIST},
            "examples": {"application/json": ARTISTS},
        }}}}},
    }
    assert oad.extract_response_examples(spec) == {"GET /artists": ARTISTS}


def test_an_example_written_as_a_json_string_is_decoded():
    spec = _openapi({"/artists": _list_get({"schema": _NESTED, "example": json.dumps({"artists": {"items": ARTISTS}})})})
    assert oad.extract_response_examples(spec)["GET /artists"] == {"artists": {"items": ARTISTS}}


def test_only_object_and_array_examples_of_gets_are_kept():
    spec = _openapi({
        "/count": _list_get({"schema": {"type": "integer"}, "example": 7}, "count"),
        "/broken": _list_get({"schema": _NESTED, "example": "{not json"}, "broken"),
        "/artists": {"post": {"responses": {"201": {"description": "ok", "content": {
            "application/json": {"example": {"id": "a3"}}}}}}},
    })
    assert oad.extract_response_examples(spec) == {}


def test_an_example_is_trimmed():
    rows = [{"id": str(i), "bio": "x" * 1000} for i in range(10)]
    spec = _openapi({"/artists": _list_get({"schema": _NESTED, "example": {"artists": {"items": rows}}})})
    kept = oad.extract_response_examples(spec)["GET /artists"]["artists"]["items"]
    assert [r["id"] for r in kept] == ["0", "1", "2"]
    assert {len(r["bio"]) for r in kept} == {oad._EXAMPLE_STR_CHARS}


def test_an_oversized_entry_is_dropped_and_list_paths_go_first(monkeypatch):
    wide = {f"field_{i}": "x" * 200 for i in range(200)}  # ~45 KB after trimming
    spec = _openapi({
        "/artists/{id}": _list_get({"schema": _ARTIST, "example": ARTISTS[0]}, "getArtist"),
        "/wide": _list_get({"schema": {"type": "object"}, "example": wide}, "wide"),
        "/artists": _list_get({"schema": _NESTED, "example": {"artists": {"items": ARTISTS}}}),
    })
    assert set(oad.extract_response_examples(spec)) == {"GET /artists", "GET /artists/{id}"}

    # A total cap with room for one entry keeps the list GET, not the fetch-by-id.
    one = len(json.dumps({"artists": {"items": ARTISTS}}))
    monkeypatch.setattr(oad, "_EXAMPLE_TOTAL_MAX_BYTES", one)
    assert set(oad.extract_response_examples(spec)) == {"GET /artists"}


def test_the_examples_survive_parsing_although_slim_drops_them():
    result = oad.parse_openapi_spec(json.dumps(_nested_spec()))
    assert result.response_examples == {"GET /artists": {"artists": {"items": ARTISTS, "next": None}}}


def test_the_examples_ride_the_contract():
    contract, _, _ = _generate(_nested_spec())
    assert contract.metadata["openapi_response_examples"] == {
        "GET /artists": {"artists": {"items": ARTISTS, "next": None}}}


# ── reading a generated connector's resource configs ─────────────────────────

def test_the_resource_configs_are_read_from_generated_code_without_running_it():
    _, _, code = _generate(_nested_spec())
    configs = replay.resource_configs_from_code(code)
    assert configs["artists"]["endpoint"] == "/artists"
    assert configs["artists"]["response_data_key"] == "artists.items"
    assert configs["artists"]["id_field"] == "id"


@pytest.mark.parametrize("code", [
    "def broken(:",
    "class C:\n    def _get_resource_config(self, r):\n        resources = {'a': {'endpoint': f'/{r}'}}\n",
    "class C:\n    def other(self):\n        resources = {'a': {}}\n",
])
def test_code_without_a_literal_resource_config_reads_as_none(code):
    assert replay.resource_configs_from_code(code) == {}


# ── judging one resource ──────────────────────────────────────────────────────

_RC = {"endpoint": "/artists", "response_data_key": "artists.items", "id_field": "id",
       "pagination_type": "offset", "supports_incremental": False, "incremental_field": "updated_at"}


def _answer(**kw):
    base = {"ok": True, "rows": 2, "objects": 2, "keys": ["id", "name", "updated_at"], "cursor": False, "error": ""}
    return {**base, **kw}


def _codes(issues):
    return [(i.severity, i.code) for i in issues]


def test_documented_records_read_as_zero_rows_refuse():
    issues = replay.judge("artists", _RC, {"artists": {"items": ARTISTS}}, _answer(rows=0, objects=0, keys=[]))
    assert _codes(issues) == [("error", "RPL001")]
    assert "artists.items" in issues[0].message and issues[0].stage == "replay"


def test_a_documented_array_read_as_zero_rows_refuses():
    issues = replay.judge("artists", dict(_RC, response_data_key=""), ARTISTS, _answer(rows=0, objects=0, keys=[]))
    assert _codes(issues) == [("error", "RPL001")]


def test_records_under_a_key_the_config_does_not_name_only_warn():
    # The example's own layout may be the odd one out (a wrapper the API does not
    # send), so a key mismatch is a warning, not a refusal.
    issues = replay.judge("artists", dict(_RC, response_data_key="data"), {"artists": {"items": ARTISTS}},
                          _answer(rows=0, objects=0, keys=[]))
    assert _codes(issues) == [("warning", "RPL002")]
    assert "'artists.items'" in issues[0].message


def test_an_example_with_no_records_is_not_judged():
    assert replay.judge("artists", _RC, {"artists": {"items": []}}, _answer(rows=0, objects=0, keys=[])) == []


def test_a_read_that_fails_on_the_example_only_warns():
    issues = replay.judge("artists", _RC, {"artists": {"items": ARTISTS}}, _answer(ok=False, rows=0, error="boom"))
    assert _codes(issues) == [("warning", "RPL003")]


def test_rows_that_are_not_objects_warn():
    issues = replay.judge("artists", _RC, {"artists": {"items": ["a1", "a2"]}}, _answer(objects=0, keys=[]))
    assert _codes(issues) == [("warning", "RPL004")]


def test_rows_without_the_id_field_warn():
    issues = replay.judge("artists", _RC, {}, _answer(keys=["name"]))
    assert _codes(issues) == [("warning", "RPL005")]


def test_a_documented_cursor_the_read_misses_warns():
    rc = dict(_RC, pagination_type="cursor", cursor_path="artists.next", cursor_mode="response")
    example = {"artists": {"items": ARTISTS, "next": "page-2"}}
    assert _codes(replay.judge("artists", rc, example, _answer(cursor=False))) == [("warning", "RPL006")]
    assert replay.judge("artists", rc, example, _answer(cursor=True)) == []
    # last_item_id paging takes its cursor from the rows, not the body.
    assert replay.judge("artists", dict(rc, cursor_mode="last_item_id"), example, _answer()) == []


def test_rows_without_the_incremental_field_warn_only_when_incremental():
    answer = _answer(keys=["id", "name"])
    assert replay.judge("artists", _RC, {}, answer) == []
    rc = dict(_RC, supports_incremental=True)
    assert _codes(replay.judge("artists", rc, {}, answer)) == [("warning", "RPL007")]


# ── the replay, in a child process ────────────────────────────────────────────

def test_the_shipped_runtime_reads_a_dotted_records_key():
    contract, spec, code = _generate(_nested_spec())
    result = replay.replay_examples(
        code=code, examples=contract.metadata["openapi_response_examples"],
        base_connector=BASE_CONNECTOR, listable=[r.name for r in spec.resources if r.supports_list])
    assert result.ran, result.skip_reason
    assert result.resources_checked == 1
    assert result.issues == [] and result.passed


def test_a_runtime_that_reads_the_key_one_way_is_refused(tmp_path):
    # The red case: the same connector and example against the runtime before
    # the dotted-key fix reads 0 rows, and the replay refuses it.
    contract, spec, code = _generate(_nested_spec())
    result = replay.replay_examples(
        code=code, examples=contract.metadata["openapi_response_examples"],
        base_connector=_one_key_base_connector(tmp_path), listable=[r.name for r in spec.resources if r.supports_list])
    assert result.ran
    assert not result.passed
    assert _codes(result.issues) == [("error", "RPL001")]


def test_a_flat_records_key_reads_its_rows():
    flat = {"type": "object", "properties": {"data": {"type": "array", "items": _ARTIST}}}
    contract, spec, code = _generate(_openapi({"/artists": _list_get({"schema": flat, "example": {"data": ARTISTS}})}))
    result = replay.replay_examples(code=code, examples=contract.metadata["openapi_response_examples"],
                                    base_connector=BASE_CONNECTOR)
    assert result.ran and result.issues == [], result


@pytest.mark.parametrize("why, kwargs, reason", [
    ("no examples", {"examples": {}}, "documents no response example"),
    ("not listable", {"listable": []}, "no listable resource"),
    ("no runtime", {"base_connector": Path("/nonexistent/base_connector.py")}, "base_connector.py not found"),
    ("no runtime given", {"base_connector": None}, "base_connector.py not found"),
])
def test_a_replay_that_cannot_run_is_skipped_not_refused(why, kwargs, reason):
    contract, _, code = _generate(_nested_spec())
    args = {"code": code, "examples": contract.metadata["openapi_response_examples"], "base_connector": BASE_CONNECTOR}
    result = replay.replay_examples(**{**args, **kwargs})
    assert not result.ran and result.passed and reason in result.skip_reason, (why, result)


@pytest.mark.parametrize("body", ["raise SystemExit(3)\n", "import time\ntime.sleep(30)\n", "import sys\nsys.__stdout__.write('not json')\n"])
def test_a_child_that_fails_is_skipped_not_refused(tmp_path, body):
    broken = tmp_path / "base_connector.py"
    broken.write_text(body + "class ApiHandler:\n    pass\n")
    contract, _, code = _generate(_nested_spec())
    result = replay.replay_examples(code=code, examples=contract.metadata["openapi_response_examples"],
                                    base_connector=broken, timeout_s=2)
    assert not result.ran and result.passed, result


def test_the_child_sees_none_of_this_services_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("RSYNC_REPLAY_TEST_SECRET", "s3cret")
    probe = tmp_path / "base_connector.py"
    probe.write_text(
        "import os\n"
        "class _R:\n"
        "    def __init__(self):\n"
        "        self.success, self.errors, self.next_cursor = True, [], None\n"
        "        self.records = [{k: 1 for k in os.environ}]\n"
        "class ApiHandler:\n"
        "    def __init__(self, c):\n"
        "        pass\n"
        "    def export_resource(self, **kw):\n"
        "        return _R()\n"
    )
    answers = replay._run_child(probe, [{"resource": "r", "resource_config": {}, "example": [1],
                                         "max_records": 1}], timeout_s=10)
    assert answers is not None
    assert "RSYNC_REPLAY_TEST_SECRET" not in answers[0]["keys"]
    assert set(answers[0]["keys"]) <= {"PATH", "LC_CTYPE", "__CF_USER_TEXT_ENCODING"}, answers[0]["keys"]
