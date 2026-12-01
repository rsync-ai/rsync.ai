"""
Destination bench in CI: a generated REST connector written to by the sink
port, against a fake API that accepts writes, scored on what is in the API
afterwards (see ``harness/write_bench.py``).

A case that fails today is a strict xfail naming its Known issue. When a fix
makes one pass, the XPASS fails the run: drop that case's entry from
``KNOWN_FAILURES`` in the same PR.

    cd llm-service/src/agents/tool_generator && python -m pytest tests/test_destination_bench.py -q
    cd llm-service/src/agents/tool_generator && PYTHONPATH=../../..:../.. python -m harness.write_bench   # the scorecard

Offline and on fake time, like the source bench.

VERSION: 1.0.0
"""

from __future__ import annotations

import logging
import os
import sys

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.append(_TOOLGEN)  # appended: see test_connector_bench.py

from harness import sink_loop  # noqa: E402
from harness.fake_api import BENCH_ORIGIN, FakeApi, serving  # noqa: E402
from harness.sink_loop import MAX_BATCH_ATTEMPTS, Sink, SinkRun, chunk  # noqa: E402
from harness.write_bench import (  # noqa: E402
    KEY, WRITE_CASES, _caller, _crud, outcome, render, run_write_case, source_rows)

# case → Known issue. Measured 2026-10-06 on main 3c4014f2: 5/12 as expected.
# The four Known issues it found (KI-API-DEST-PARTIAL-BATCH-RESENT,
# -BATCH-OUTLASTS-SINK-TIMEOUT, -UPSERT-NOT-IDEMPOTENT, -RELOAD-APPENDS) are
# resolved by the key map and per-row results; with "a run deletes nothing in
# the app" (reverse ETL), 13/13.
KNOWN_FAILURES: dict = {}


@pytest.fixture(autouse=True, scope="module")
def _quiet():
    logging.disable(logging.WARNING)
    yield
    logging.disable(logging.NOTSET)


def _params():
    for case in WRITE_CASES:
        marks = []
        if case.name in KNOWN_FAILURES:
            marks.append(pytest.mark.xfail(strict=True, reason=KNOWN_FAILURES[case.name]))
        yield pytest.param(case, id=case.name, marks=marks)


@pytest.mark.parametrize("case", list(_params()))
def test_case(case):
    card = run_write_case(case)
    assert card.ok, "\n" + render([card])


def test_known_failures_name_real_cases():
    assert set(KNOWN_FAILURES) <= {c.name for c in WRITE_CASES}


# --- controls: the fake API writes like a SaaS API -------------------------


def _url(api: FakeApi, rid=None) -> str:
    return BENCH_ORIGIN + api.path + (f"/{rid}" if rid is not None else "")


def test_fake_api_picks_the_id_and_ignores_a_client_id():
    api = FakeApi(rows=0, writes=True)
    status, rec, _ = api.handle("POST", _url(api), None, {"id": "mine", "name": "a"})
    assert status == 200 and rec["id"] == "srv_00001" and rec["name"] == "a"
    assert api.handle("GET", _url(api, "srv_00001"), None)[1]["name"] == "a"
    assert api.handle("PATCH", _url(api, "mine"), None, {"name": "b"})[0] == 404
    assert api.handle("PATCH", _url(api, "srv_00001"), None, {"name": "b"})[1]["name"] == "b"
    assert api.handle("DELETE", _url(api, "srv_00001"), None)[0] == 204 and api.records == []


def test_fake_api_refuses_a_create_without_a_required_field_and_lands_nothing():
    api = FakeApi(rows=0, writes=True, required=("name",))
    status, body, _ = api.handle("POST", _url(api), None, {"name": ""})
    assert status == 400 and body["ECODE"] == "INPUT_005" and api.records == []


def test_fake_api_write_fault_fires_once_and_lands_nothing():
    api = FakeApi(rows=0, writes=True, write_status_at={2: 503})
    got = [api.handle("POST", _url(api), None, {"name": str(i)})[0] for i in range(3)]
    assert got == [200, 503, 200] and len(api.records) == 2


def test_fake_api_records_a_write_to_a_record_it_did_not_create():
    api = FakeApi(rows=0, writes=True, id_style="int", seed=3)
    assert sorted(api.seeded_ids) == ["1", "2", "3"]
    api.handle("POST", _url(api), None, {"name": "new"})  # id 4
    api.handle("PATCH", _url(api, 4), None, {"name": "x"})
    assert api.touched_seeded == set()
    api.handle("PATCH", _url(api, 2), None, {"name": "x"})
    assert api.touched_seeded == {"2"}


def test_fake_api_without_writes_refuses_them():
    api = FakeApi(rows=1)
    assert api.handle("POST", _url(api), None, {"name": "a"})[0] == 404
    assert api.handle("PATCH", _url(api, "it_00001"), None, {"name": "a"})[0] == 404


# --- controls: the sink port behaves like main.go --------------------------


class _Scripted:
    """A destination that answers each call from a script, on a fake clock.
    ``get_capabilities`` is answered from ``caps`` (no ``record_ids``: the
    batch path) and is not part of the script."""

    def __init__(self, answers, took_s=0.0, caps=None):
        self.answers, self.took_s, self.now, self.calls = list(answers), took_s, 0.0, []
        self.caps = caps if caps is not None else {"result": {"success": True}}
        self.cap_calls = 0

    def call(self, tool, args):
        if tool.endswith("_get_capabilities"):
            self.cap_calls += 1
            return self.caps
        self.calls.append((tool, dict(args)))
        self.now += self.took_s
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    def sink(self, config=None) -> Sink:
        return Sink("api", self.call, clock=lambda: self.now,
                    sleep=lambda s: setattr(self, "now", self.now + s), config=config)


_OK = {"result": {"success": True, "rows_upserted": 2}}
_ROWS = [{"id": 1}, {"id": 2}]


def test_sink_resends_the_same_batch_five_times_then_dlqs_with_zero_written():
    d = _Scripted([{"result": {"success": False, "rows_upserted": 1, "errors": ["HTTP 400"]}}])
    run = d.sink().run(_ROWS, "t", ["id"])
    assert MAX_BATCH_ATTEMPTS == 5 and len(d.calls) == 5
    assert all(args["data"] == _ROWS for _, args in d.calls), "the whole batch each time"
    b = run.batches[0]
    assert (b.attempts, b.written, b.dlq) == (5, 0, True), "a partial count is discarded"
    assert run.backoff_s == 2 + 4 + 6 + 8
    assert b.error == "dest error: HTTP 400", "the reason in errors reaches the run (was <nil>)"


def test_sink_stops_retrying_once_a_write_succeeds():
    d = _Scripted([{"result": {"success": False, "error": "HTTP 503"}}, _OK])
    b = d.sink().run(_ROWS, "t", ["id"]).batches[0]
    assert (b.attempts, b.written, b.dlq) == (2, 2, False)


def test_sink_times_out_a_slow_call_whose_rows_still_land():
    d = _Scripted([_OK], took_s=sink_loop.DEST_HTTP_TIMEOUT_S + 1)
    b = d.sink().run(_ROWS, "t", ["id"]).batches[0]
    assert b.dlq and len(d.calls) == 5 and "Timeout" in b.error
    assert _Scripted([_OK], took_s=sink_loop.DEST_HTTP_TIMEOUT_S).sink().run(_ROWS, "t", ["id"]).written == 2


def test_sink_refuses_a_success_without_a_count():
    d = _Scripted([{"result": {"success": True}}])
    b = d.sink().run(_ROWS, "t", ["id"]).batches[0]
    assert b.dlq and "write-count" in b.error


def test_sink_picks_the_tool_main_go_picks():
    d = _Scripted([_OK])
    d.sink().write(SinkRun(), _ROWS, "t", ["id"], {})
    d.sink().write(SinkRun(), _ROWS, "t", [], {})
    d.answers = [{"result": {"success": True, "rows_inserted": 2}}]
    d.sink(config={"cdc_write_mode": "append"}).write(SinkRun(), _ROWS, "t", [], {})
    (t1, a1), (t2, a2), (t3, a3) = d.calls
    assert (t1, a1["key_fields"], a1["primary_key_fields"]) == ("api_upsert_data", ["id"], ["id"])
    assert (t2, a2.get("synthetic_pk")) == ("api_upsert_data", True)
    assert (t3, "synthetic_pk" in a3) == ("api_import_data", False)


def test_sink_falls_back_to_import_data_only_on_a_missing_tool():
    d = _Scripted([{"jsonrpc": "2.0", "error": {"code": -32601, "message": "Method not found: x"}},
                   {"result": {"success": True, "rows_inserted": 2}}])
    assert d.sink().write(SinkRun(), _ROWS, "t", ["id"], {}) == 2
    assert [t for t, _ in d.calls] == ["api_upsert_data", "api_import_data"]
    for refusal in ("HTTP 400", "record 42 not found"):  # a row's 404 is not a missing tool
        d = _Scripted([{"result": {"success": False, "error": refusal}}])
        with pytest.raises(RuntimeError):
            d.sink().write(SinkRun(), _ROWS, "t", ["id"], {})
        assert [t for t, _ in d.calls] == ["api_upsert_data"], refusal


def test_sink_drops_on_reload_only_when_the_destination_can_rebuild():
    can = _Scripted([{"result": {"success": True}}, _OK],
                    caps={"result": {"success": True, "supports_ddl": True,
                                     "capabilities": {"auto_create_destination_tables": True}}})
    assert can.sink().run(_ROWS, "t", ["id"], reload=True).reload_cleanup == "dropped"
    assert [t for t, _ in can.calls][:1] == ["api_drop_table"]
    cannot = _Scripted([_OK], caps={"result": {"success": True, "supports_ddl": True}})
    assert cannot.sink().run(_ROWS, "t", ["id"], reload=True).reload_cleanup == "skipped"
    assert "api_drop_table" not in [t for t, _ in cannot.calls]


def test_sink_probes_the_capabilities_once():
    d = _Scripted([_OK])
    sink = d.sink()
    sink.run(_ROWS, "t", ["id"])
    sink.run(_ROWS, "t", ["id"], reload=True)
    assert d.cap_calls == 1


def test_generated_connector_cannot_rebuild_and_writes_by_record_id():
    """The write cases rest on this: a generated REST connector advertises no
    DDL, so the sink never drops it, and says ``record_ids``, so the sink
    writes it row by row through the key map."""
    gen = _crud()
    run = SinkRun()
    sink = Sink(gen.connector.connector_type, _caller(gen), clock=lambda: 0.0, sleep=lambda s: None)
    assert sink._can_drop(run) is False and sink._by_record_ids(run) is True
    caps = run.calls[0]["answer"]["result"]
    assert caps["success"] is True and caps["supports_destination"] is True
    assert len(run.calls) == 1, "one probe answers both"


# --- controls: the per-row path (a destination that says record_ids) -------

_IDS = {"result": {"success": True, "record_ids": True}}


def _rows_answer(*statuses, **extra):
    """An upsert answer, one result a row: "c3" = created with id 3,
    "u3" = updated, "p" = pending, "f" / "fr" = failed / failed retryable."""
    results = []
    for s in statuses:
        if s[0] in "cu":
            results.append({"status": {"c": "created", "u": "updated"}[s[0]], "id": s[1:]})
        elif s == "p":
            results.append({"status": "pending"})
        else:
            results.append({"status": "failed", "error": f"HTTP {'503' if s == 'fr' else '400'}",
                            "retryable": s == "fr"})
    ok = all(r["status"] in ("created", "updated") for r in results)
    return {"result": {"success": ok, "rows_upserted": sum(s[0] in "cu" for s in statuses),
                       "results": results, **extra}}


_ROWS3 = [{"id": 1}, {"id": 2}, {"id": 3}]


def test_per_row_a_refused_row_goes_to_the_dlq_alone():
    d = _Scripted([_rows_answer("c1", "f", "c3")], caps=_IDS)
    b = d.sink().run(_ROWS3, "t", ["id"]).batches[0]
    assert len(d.calls) == 1, "a refused row is not re-sent"
    assert (b.written, [r["id"] for r in b.failed_rows]) == (2, [2])
    assert "1 of 3 rows failed: HTTP 400" in b.error


def test_per_row_pending_rows_are_sent_again_at_once_and_only_them():
    d = _Scripted([_rows_answer("c1", "p", "p"), _rows_answer("c2", "c3")], caps=_IDS)
    run = d.sink().run(_ROWS3, "t", ["id"])
    assert [a["data"] for _, a in d.calls] == [_ROWS3, _ROWS3[1:]]
    assert all(a["time_budget_s"] == sink_loop.API_WRITE_TIME_BUDGET_S for _, a in d.calls)
    assert run.backoff_s == 0 and run.written == 3 and not run.batches[0].dlq


def test_per_row_a_retryable_failure_waits_and_is_capped():
    d = _Scripted([_rows_answer("c1", "fr", "c3"), _rows_answer("fr")], caps=_IDS)
    b = (run := d.sink().run(_ROWS3, "t", ["id"])).batches[0]
    assert [len(a["data"]) for _, a in d.calls] == [3, 1, 1, 1, 1]
    assert run.backoff_s == 2 + 4 + 6 + 8 and (b.written, len(b.failed_rows)) == (2, 1)


def test_per_row_the_map_turns_a_rerun_into_updates():
    d = _Scripted([_rows_answer("c11", "c12", "c13"), _rows_answer("u11", "u12", "u13")], caps=_IDS)
    sink = d.sink()
    sink.run(_ROWS3, "t", ["id"])
    sink.run(_ROWS3, "t", ["id"])
    assert [a["record_ids"] for _, a in d.calls] == [["", "", ""], ["11", "12", "13"]]
    assert "primary_key_fields" in d.calls[0][1], "the source key still travels, as a hint"


def test_per_row_a_reload_updates_in_place_and_deletes_nothing():
    """Reverse ETL: the gateway refuses a Reload into an API; one that still
    arrives updates the records it wrote before, drops nothing, and leaves the
    record of a row the source no longer has in the app and in the map."""
    d = _Scripted([_rows_answer("c11", "c12", "c13"), _rows_answer("u11", "u12")], caps=_IDS)
    sink = d.sink()
    sink.run(_ROWS3, "t", ["id"])
    run = sink.run(_ROWS3[:2], "t", ["id"], reload=True)
    assert [t for t, _ in d.calls] == ["api_upsert_data", "api_upsert_data"]
    assert d.calls[-1][1]["record_ids"] == ["11", "12"] and run.reload_cleanup == ""
    assert sorted(e["record_id"] for e in sink.key_map.values()) == ["11", "12", "13"]


def test_per_row_append_mode_keeps_import_data():
    d = _Scripted([{"result": {"success": True, "rows_inserted": 3}}], caps=_IDS)
    run = d.sink(config={"cdc_write_mode": "append"}).run(_ROWS3, "t", [])
    assert [t for t, _ in d.calls] == ["api_import_data"] and run.written == 3


def test_executor_packs_rows_into_750kb_messages():
    rows = [{"k": i, "pad": "x" * 1000} for i in range(2000)]
    msgs = chunk(rows)
    assert sum(len(m) for m in msgs) == 2000 and len(msgs) == 3
    assert chunk(source_rows(1300)) == [source_rows(1300)], "the 1,300-row case is one message"


# --- controls: the cases measure what they claim ---------------------------


def test_the_429_case_is_rate_limited_and_still_lands_once():
    case = next(c for c in WRITE_CASES if c.name == "429_on_write")
    gen, api = _crud(), case.make_api()
    with serving(api):
        run = Sink(gen.connector.connector_type, _caller(gen), clock=lambda: api.now,
                   sleep=lambda s: setattr(api, "now", api.now + s)).run(source_rows(10), gen.resource, [KEY])
    assert any(s >= 1 for s in api.slept), "no 429 wait: the control did not fire"
    assert run.written == 10 and len(api.records) == 10


def test_scorecard_names_each_way_a_write_can_go_wrong():
    src = source_rows(3)

    def api_with(*keys, touched=False):
        api = FakeApi(rows=0, writes=True, seed=1 if touched else 0)
        for k in keys:
            api.records.append({"id": f"srv_{len(api.records) + 1}", KEY: k})
        if touched:
            api.touched_seeded.add(next(iter(api.seeded_ids)))
        return api

    def run(written):
        return SinkRun(batches=[sink_loop.Batch(rows=3, attempts=1, written=written, dlq=False)])

    assert outcome(api_with(1, 2, 3), src, run(3), set())[0] == "COMPLETE"
    assert outcome(api_with(1, 2, 3, touched=True), src, run(3), set())[0] == "CLOBBERED"
    assert outcome(api_with(1, 2, 3, 3), src, run(3), set())[0] == "DUPLICATES"
    deleted = api_with(1, 2)
    deleted.deleted.append("srv_3")
    assert outcome(deleted, src[:2], run(2), set())[0] == "DELETED"
    assert outcome(api_with(1, 2, 3), src[:2], run(2), set())[0] == "COMPLETE", \
        "a record the source no longer has stays in the app"
    assert outcome(api_with(1, 2), src, run(2), set())[0] == "SILENT_PARTIAL"
    assert outcome(api_with(1, 2, 3), src, run(2), set())[0] == "MISCOUNTED"
    assert outcome(api_with(1, 2), src, run(2), {3})[0] == "PARTIAL_LOUD"
    assert outcome(api_with(), src, run(0), {1, 2, 3})[0] == "LOUD_FAIL"

