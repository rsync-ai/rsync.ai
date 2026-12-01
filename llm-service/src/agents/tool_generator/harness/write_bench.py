"""
Destination bench: a generated REST connector used as a pipeline's
destination, driven by the sink port (:mod:`harness.sink_loop`) against a fake
API that accepts writes, and scored on what is in the API afterwards.

    cd llm-service/src/agents/tool_generator && PYTHONPATH=../../..:../.. python -m harness.write_bench

The connector comes from the spec-first path the source bench uses
(:func:`harness.bench.generate`), from a doc that documents create / get /
update / delete (``corpus_spec(..., doc_writes=True)``). The source rows look
like the Sample Data ``products`` table: ``product_id`` is the key.

Outcome, the first that applies (after a case's last run):

* ``CLOBBERED``      — the run changed a record that was in the API before it
                       and did not come from the source.
* ``DELETED``        — the run deleted a record in the API. Writing to an app
                       is reverse ETL: a run updates the records it wrote
                       before and deletes nothing, even a row the source no
                       longer has, Reload or not.
* ``DUPLICATES``     — a source row is in the API more than once.
* ``SILENT_PARTIAL`` — a source row is neither in the API nor reported failed.
* ``MISCOUNTED``     — the run's written count is not what landed.
* ``COMPLETE``       — every row once, nothing failed.
* ``PARTIAL_LOUD``   — the rows the API refused are reported failed (DLQ),
                       every other row landed once and was counted.
* ``LOUD_FAIL``      — nothing landed and the run says so.

What is not here: a response lost after the API committed the write (no
client can tell without an idempotency key the API honours), auth, and
CDC / object storage / warehouse destinations.

VERSION: 1.2.0
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .bench import Generated, generate
from .fake_api import FakeApi, serving
from .sink_loop import Sink, SinkRun
from .spec_corpus import corpus_spec

KEY = "product_id"
_CATEGORIES = ("Electronics", "Books", "Garden", "Toys")


def source_rows(n: int, bad: Sequence[int] = ()) -> List[Dict[str, Any]]:
    """Rows shaped like Sample Data ``products``; a row in ``bad`` has an
    empty ``name``, which the API refuses (ClickUp: a task needs a name)."""
    return [{KEY: i, "name": "" if i in bad else f"Product {i}",
             "category": _CATEGORIES[i % len(_CATEGORIES)], "price": round(9.5 + i, 2)}
            for i in range(1, n + 1)]


@dataclass(frozen=True)
class WriteCase:
    name: str
    rows: int = 10
    api: Dict[str, Any] = field(default_factory=dict)  # FakeApi write knobs
    runs: Tuple[str, ...] = ("full",)  # "full" | "reload", in order
    last_rows: Optional[int] = None  # the last run reads only rows 1..n (the rest deleted at the source)
    keyed: bool = True  # the pipeline knows the source key (key_fields)
    table: Optional[str] = None  # destination table; None = the connector's resource
    bad: Tuple[int, ...] = ()  # rows the API refuses
    expect: str = "COMPLETE"

    def make_api(self) -> FakeApi:
        return FakeApi(rows=0, writes=True, required=("name",), **self.api)


WRITE_CASES: List[WriteCase] = [
    # Controls: what works today.
    WriteCase("create_10"),
    WriteCase("create_10_keyless", keyed=False),
    WriteCase("429_on_write", api={"rate_limit_at": 3, "rate_limit_window_s": 5}),
    WriteCase("unknown_table", table="products", expect="LOUD_FAIL"),
    WriteCase("rerun_10_source_keyed", runs=("full", "full"), api={"id_from": KEY}),
    # One row the API refuses: the other nine should land once.
    WriteCase("bad_row_1_of_10", bad=(5,), expect="PARTIAL_LOUD"),
    # A write that fails once, transiently.
    WriteCase("503_once_on_write", api={"write_status_at": {3: 503}}),
    # One Kafka message of 1,300 rows against an API that answers instantly: one
    # request a row at the connector's own 10 req/s is 130 s, past the sink's
    # 120 s HTTP timeout; the time budget hands the rest back as pending.
    WriteCase("batch_1300_rows", rows=1300),
    # The same rows again; a re-run, and a Reload the gateway would refuse, after
    # row 10 was deleted at the source: row 10 stays in the app.
    WriteCase("rerun_10", runs=("full", "full")),
    WriteCase("rerun_10_keyless", runs=("full", "full"), keyed=False),
    WriteCase("rerun_10_gone_at_src", runs=("full", "full"), last_rows=9),
    WriteCase("reload_10", runs=("full", "reload"), last_rows=9),
    # An API with integer ids that already holds records 1–10.
    WriteCase("int_ids_existing", api={"id_style": "int", "seed": 10}),
]


@dataclass
class WriteScorecard:
    case: str
    expect: str
    source: int = 0
    objects: int = 0  # records in the API that came from the source
    distinct: int = 0
    written: int = 0  # what the last run's sink recorded
    dlq: int = 0
    attempts: int = 0
    outcome: str = ""
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.outcome == self.expect


def _crud() -> Generated:
    return generate("dest_crud", corpus_spec(FakeApi(rows=0), "clean", doc_writes=True))


def _caller(gen: Generated):
    c = gen.connector

    def call(tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
        # handle_request is what the MCP server's /mcp route runs; it turns a
        # raise into a JSON-RPC error with no result.
        return c.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                 "params": {"name": tool, "arguments": args}})

    return call


def outcome(api: FakeApi, source: List[Dict[str, Any]], last: SinkRun,
            failed_keys: set) -> Tuple[str, str, int, int]:
    """(outcome, detail, objects, distinct) for the API after the last run;
    ``source`` is what the last run read. A record the source no longer has
    is not an outcome: it stays in the app, and DELETED is the run that
    removed one."""
    mine = [r for r in api.records if str(r["id"]) not in api.seeded_ids and KEY in r]
    per_key = Counter(r[KEY] for r in mine)
    want = {r[KEY] for r in source}
    landed = {k for k in per_key if k in want}
    objects, distinct = len(mine), len(per_key)
    if api.touched_seeded:
        return "CLOBBERED", f"changed {len(api.touched_seeded)} records it did not create", objects, distinct
    if api.deleted:
        return "DELETED", f"deleted {len(api.deleted)} records in the API", objects, distinct
    dup = {k: n for k, n in per_key.items() if n > 1}
    if dup:
        return "DUPLICATES", f"{len(dup)} rows more than once, {objects} objects for {len(want)} rows", \
            objects, distinct
    silent = want - landed - failed_keys
    if silent:
        return "SILENT_PARTIAL", f"{len(silent)} rows neither landed nor reported failed", objects, distinct
    if last.written != len(landed):
        return "MISCOUNTED", f"recorded {last.written} written, {len(landed)} landed", objects, distinct
    if not failed_keys:
        return "COMPLETE", "", objects, distinct
    if landed:
        return "PARTIAL_LOUD", f"{len(failed_keys)} rows to the DLQ", objects, distinct
    return "LOUD_FAIL", (last.errors[0] if last.errors else "")[:120], objects, distinct


def run_write_case(case: WriteCase) -> WriteScorecard:
    gen = _crud()
    api = case.make_api()
    rows = source_rows(case.rows, case.bad)
    table = case.table or gen.resource
    keys = [KEY] if case.keyed else []
    card = WriteScorecard(case=case.name, expect=case.expect)
    last = SinkRun()
    with serving(api):
        sink = Sink(gen.connector.connector_type, _caller(gen), clock=lambda: api.now,
                    sleep=lambda s: setattr(api, "now", api.now + s))
        for i, mode in enumerate(case.runs):
            if i == len(case.runs) - 1 and case.last_rows is not None:
                rows = rows[:case.last_rows]
            last = sink.run([dict(r) for r in rows], table, keys, reload=(mode == "reload"))
    failed = {r[KEY] for b in last.batches for r in b.failed_rows}
    card.outcome, card.detail, card.objects, card.distinct = outcome(api, rows, last, failed)
    card.source, card.written, card.dlq = len(rows), last.written, last.dlq_rows
    card.attempts = max((b.attempts for b in last.batches), default=0)
    if last.errors and card.outcome not in ("COMPLETE", "LOUD_FAIL"):
        card.detail += f"; sink: {last.errors[0][:80]}"
    return card


def run_all(cases: Optional[List[WriteCase]] = None) -> List[WriteScorecard]:
    return [run_write_case(c) for c in (cases or WRITE_CASES)]


def render(cards: List[WriteScorecard]) -> str:
    head = f"{'case':<22} {'expect':<13} {'outcome':<14} {'src':>4} {'obj':>5} {'wrote':>5} {'dlq':>4} {'try':>3}  detail"
    lines = [head, "-" * len(head)]
    for c in cards:
        mark = "" if c.ok else "  ✗"
        lines.append(f"{c.case:<22} {c.expect:<13} {c.outcome:<14} {c.source:>4} {c.objects:>5} "
                     f"{c.written:>5} {c.dlq:>4} {c.attempts:>3}  {c.detail}{mark}")
    ok = sum(c.ok for c in cards)
    lines.append(f"\n{ok}/{len(cards)} as expected")
    return "\n".join(lines)


def main() -> None:
    import logging

    logging.disable(logging.WARNING)
    print(render(run_all()))


if __name__ == "__main__":
    main()
