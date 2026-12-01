"""
A generated REST connector used as a destination says what it can write, and
why it refused a write (P5 live, 2026-10-06):

- ``get_capabilities`` lists ``writable_resources`` — the resources a pipeline
  load can create records in. The orchestrator reads it before the sink starts
  (``executor/dest_writable_check.go``), so a run aimed at a resource the API
  cannot take writes fails before it reads the source, naming the ones it can.
- every write tool that refuses rows answers with an ``error`` string as well as
  its ``errors`` list. The sink read only ``error``, so a refused batch reached
  the run as ``dest error: <nil>`` (10 ClickUp tasks refused, no reason shown).
- ``upsert_data`` / ``delete_data`` address a record only by an id the API gave
  it: ``record_ids`` from the sink's key map, else the resource's own id field —
  never a ``key_fields`` column, which is the SOURCE's key. Each answers one
  result a row, and stops at ``time_budget_s`` with the rest "pending".

Bug class: a destination's answer the sink and the orchestrator cannot read.

    cd llm-service/src/agents/tool_generator && python -m pytest tests/test_api_destination_refusals.py -q

VERSION: 1.1.0
"""

from __future__ import annotations

import logging
import os
import sys

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.append(_TOOLGEN)  # appended: see test_connector_bench.py

from harness.bench import generate  # noqa: E402
from harness.fake_api import FakeApi, serving  # noqa: E402
from harness.spec_corpus import corpus_spec  # noqa: E402
from harness.write_bench import KEY, _caller, _crud, source_rows  # noqa: E402


@pytest.fixture(autouse=True, scope="module")
def _quiet():
    logging.disable(logging.WARNING)
    yield
    logging.disable(logging.NOTSET)


def _result(envelope):
    assert "result" in envelope, envelope
    return envelope["result"]


def test_get_capabilities_lists_the_resources_a_load_can_write():
    gen = _crud()
    caps = _result(_caller(gen)(f"{gen.connector.connector_type}_get_capabilities", {}))
    assert caps.get("writable_resources") == [gen.resource]


def test_a_connector_with_no_write_routes_lists_no_writable_resource():
    """The control: a spec that documents only the list route writes nowhere,
    so a check against it can fail for the right reason."""
    gen = generate("dest_readonly", corpus_spec(FakeApi(rows=0), "clean"))
    caps = _result(_caller(gen)(f"{gen.connector.connector_type}_get_capabilities", {}))
    assert gen.resource not in (caps.get("writable_resources") or [])


@pytest.mark.parametrize("tool,args", [
    ("import_data", {}),
    ("upsert_data", {}),  # keyless: every row POSTs
    ("upsert_data", {"key_fields": [KEY]}),  # keyed: the source key is no id, so it creates
])
def test_a_refused_write_says_why_in_error(tool, args):
    gen = _crud()
    api = FakeApi(rows=0, writes=True, required=("name",))
    rows = source_rows(3, bad=(1, 2, 3))  # every row has an empty name
    with serving(api):
        res = _result(_caller(gen)(f"{gen.connector.connector_type}_{tool}",
                                   {"config": {}, "data": rows, "table": gen.resource, **args}))
    assert res["success"] is False and api.records == []
    err = res.get("error")
    assert isinstance(err, str) and err.strip(), f"no error string in {res}"
    assert "3 of 3" in err, err
    assert res.get("errors"), "the per-row list stays for callers that read it"


def test_a_refused_delete_says_why_in_error():
    gen = _crud()
    with serving(FakeApi(rows=0, writes=True)):
        res = _result(_caller(gen)(f"{gen.connector.connector_type}_delete_data",
                                   {"config": {}, "data": [{"name": "no key"}], "table": gen.resource,
                                    "key_fields": [KEY]}))
    assert res["success"] is False
    assert "1 of 1" in (res.get("error") or ""), res
    assert "record missing id field 'id'" in res["error"], res
    assert res["results"] == [{"status": "failed", "error": "record missing id field 'id'", "retryable": False}]


def test_a_write_to_a_resource_that_takes_none_names_the_ones_that_do():
    gen = _crud()
    res = _result(_caller(gen)(f"{gen.connector.connector_type}_import_data",
                               {"config": {}, "data": source_rows(1), "table": "products"}))
    assert res["success"] is False
    assert "'products' is not writable" in res["error"] and gen.resource in res["error"], res


def _write(tool, api, **args):
    gen = _crud()
    with serving(api):
        return _result(_caller(gen)(f"{gen.connector.connector_type}_{tool}",
                                    {"config": {}, "table": gen.resource, **args}))


def test_upsert_by_record_ids_updates_mapped_rows_and_creates_the_rest():
    api = FakeApi(rows=0, writes=True)
    first = _write("upsert_data", api, data=source_rows(2), record_ids=["", ""])
    ids = [r["id"] for r in first["results"]]
    assert [r["status"] for r in first["results"]] == ["created", "created"] and all(ids)
    rows = source_rows(3)
    again = _write("upsert_data", api, data=rows, record_ids=[ids[0], ids[1], ""], key_fields=[KEY])
    assert [r["status"] for r in again["results"]] == ["updated", "updated", "created"]
    assert [r["id"] for r in again["results"]][:2] == ids
    assert len(api.records) == 3 and again["success"] is True and again["rows_upserted"] == 3


def test_upsert_creates_again_a_record_deleted_in_the_app():
    api = FakeApi(rows=0, writes=True)
    res = _write("upsert_data", api, data=source_rows(1), record_ids=["srv_99999"])
    assert res["results"][0]["status"] == "created" and res["results"][0]["id"] != "srv_99999"
    assert len(api.records) == 1


def test_upsert_says_which_refusals_a_resend_can_fix():
    api = FakeApi(rows=0, writes=True, required=("name",), write_status_at={2: 503})
    res = _write("upsert_data", api, data=source_rows(3, bad=(3,)), record_ids=["", "", ""])
    assert [(r["status"], r.get("retryable")) for r in res["results"]] == [
        ("created", None), ("failed", True), ("failed", False)]
    assert "2 of 3" in res["error"]


def test_upsert_refuses_record_ids_that_do_not_line_up_with_the_rows():
    api = FakeApi(rows=0, writes=True)
    res = _write("upsert_data", api, data=source_rows(2), record_ids=[""])
    assert res["success"] is False and "record_ids has 1 entries for 2 rows" in res["error"]
    assert api.records == []


@pytest.mark.parametrize("tool", ["upsert_data", "delete_data"])
def test_a_write_stops_at_its_time_budget_and_hands_the_rest_back(tool):
    api = FakeApi(rows=3, writes=True, write_latency_s=1.0)
    ids = [str(i) for i in api.ids] if tool == "delete_data" else ["", "", ""]
    data = [] if tool == "delete_data" else source_rows(3)
    res = _write(tool, api, data=data, record_ids=ids, time_budget_s=1.5)
    assert [r["status"] for r in res["results"]][2:] == ["pending"], res
    assert res["success"] is False and "1 of 3 rows not sent within the 1.5 s time budget" in res["error"]
    assert api._writes_seen == 2, "nothing is sent after the budget"


def test_delete_by_record_ids_counts_an_absent_record_as_deleted():
    api = FakeApi(rows=2, writes=True)
    first, second = (str(i) for i in api.ids)
    res = _write("delete_data", api, data=[], record_ids=[first, "srv_99999"])
    assert res["success"] is True and res["rows_deleted"] == 2
    assert [r["status"] for r in res["results"]] == ["deleted", "deleted"]
    assert [str(r["id"]) for r in api.records] == [second]
