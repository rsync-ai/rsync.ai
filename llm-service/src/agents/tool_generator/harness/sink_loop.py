"""
The write half of a pipeline run, ported from Go so the destination bench can
drive a generated connector the way production does — offline, on fake time.

Two pieces, each a line-for-line port (``file:line`` beside each rule):

* the executor's chunking — ``sendChunkedToKafka``
  (``backend-orchestrator/internal/agents/executor/executor.go:5870``): rows
  are packed greedily into ~750 KB Kafka messages;
* the sink's batch write — ``kafka-sink-worker/main.go``: one Kafka message is
  one write unit for an API destination (:5198), sent as one MCP ``tools/call``
  (:9469); a refused or count-less answer is an error (:9533, :9568), and an
  error re-sends the SAME whole batch up to ``maxBatchAttempts`` = 5 times
  (:4241, :5200, backoff :5238), then records a negative ack (rows written 0),
  sends the batch to the DLQ and commits past it (:5252).

The sink's HTTP client gives up after ``destHTTPTimeout`` (120 s, main.go:8289);
the connector does not — it keeps writing after the client has gone. The port
models that: a call whose fake-clock time passes 120 s still lands every row it
wrote, and the sink sees a timeout.

Reload: the sink drops the destination table first only when the destination
can rebuild it — ``get_capabilities`` says ``supports_ddl`` and
``auto_create_destination_tables`` (``reloadCanDropTable`` :8819,
``probeDDLSupport`` :8831, checked at :5097); otherwise it logs "reload cleanup
skipped … existing rows are kept" and appends (:5140).

A destination whose ``get_capabilities`` says ``record_ids`` (a generated REST
connector) is written row by row instead (``api_dest_rows.go``):

* the sink keeps a key map — source key → the id the API gave the record —
  in the platform table ``api_destination_records`` (migration 144); here, a
  dict that outlives each :meth:`Sink.run`;
* each row is sent with the id from the map (``record_ids``: update it) or
  none (create it), and a ``time_budget_s`` under the 120 s client timeout;
* the connector answers one result per row — created / updated (with the id),
  failed (with ``retryable``) or pending (not reached within the budget);
* pending rows are sent again at once; a retryable failure is sent again after
  a backoff, up to ``maxBatchAttempts`` rounds; a row that still failed goes
  to the DLQ ALONE, and the batch's ack counts the rows that landed;
* nothing is ever deleted: writing to an app is reverse ETL, where a run
  updates the records it wrote before. The gateway refuses a Reload into an
  API (``apiDestinationReloadRefusal``); one that still arrives updates in
  place too.

Not ported: CDC, object storage, warehouses (``load``), the schema-drift
reconcile, dedup keys and the executor's landed-row reconciliation.

VERSION: 1.2.0
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

MAX_BATCH_ATTEMPTS = 5  # main.go:4241
DEST_HTTP_TIMEOUT_S = 120.0  # destHTTPTimeout, main.go:8289
API_WRITE_TIME_BUDGET_S = DEST_HTTP_TIMEOUT_S / 2  # apiWriteTimeBudget, api_dest_rows.go: room for one slow row
CHUNK_TARGET_BYTES = 750 * 1024  # executor.go:5873
WRITE_COUNT_FIELDS = (  # destWriteCountFields, main.go:9639
    "rows_inserted", "rows_written", "rows_upserted", "rows_merged",
    "rows_loaded", "rows_affected", "rows_deleted",
)


def chunk(rows: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """``sendChunkedToKafka``'s greedy pack (executor.go:5880-5906): the row
    that crosses the target is the last one in its message."""
    out, start = [], 0
    while start < len(rows):
        end, est = start + 1, 0
        while end <= len(rows):
            est += len(json.dumps(rows[end - 1], separators=(",", ":"))) + 2
            if est >= CHUNK_TARGET_BYTES:
                break
            end += 1
        end = min(end, len(rows))
        out.append(rows[start:end])
        start = end
    return out


@dataclass
class Batch:
    rows: int
    attempts: int  # calls made for this message
    written: int  # the count the sink recorded (0 on a negative ack)
    dlq: bool  # rows of it went to the DLQ
    error: str = ""
    failed_rows: List[Dict[str, Any]] = field(default_factory=list)  # the rows sent to the DLQ


@dataclass
class SinkRun:
    batches: List[Batch] = field(default_factory=list)
    calls: List[Dict[str, Any]] = field(default_factory=list)  # tool, args, answer
    reload_cleanup: str = ""  # "dropped" | "skipped" | ""
    backoff_s: float = 0.0
    warnings: List[str] = field(default_factory=list)

    @property
    def written(self) -> int:
        return sum(b.written for b in self.batches)

    @property
    def dlq_rows(self) -> int:
        return sum(len(b.failed_rows) for b in self.batches)

    @property
    def errors(self) -> List[str]:
        return [b.error for b in self.batches if b.error]


def _truthy(v: Any) -> bool:
    return v is True or (isinstance(v, str) and v.strip().lower() in ("true", "1", "yes")) \
        or (isinstance(v, (int, float)) and not isinstance(v, bool) and v != 0)


class Sink:
    """One sink worker writing one table to one destination connector.

    ``call(tool, arguments)`` is the MCP round trip: it returns the JSON-RPC
    envelope (``{"result": …}`` or ``{"error": …}``). ``clock()`` reads the
    fake time, so a slow call can be timed and the backoff can be slept."""

    def __init__(self, dest_type: str, call: Callable[[str, Dict[str, Any]], Dict[str, Any]],
                 clock: Callable[[], float], sleep: Callable[[float], None],
                 config: Optional[Dict[str, Any]] = None) -> None:
        self.dest_type = dest_type
        self._call = call
        self._clock = clock
        self._sleep = sleep
        self.config = dict(config or {})
        self._caps: Optional[Dict[str, Any]] = None
        self._executions = 0
        # (table, source key) → {record_id, last_execution}: api_destination_records
        self.key_map: Dict[Tuple[str, str], Dict[str, str]] = {}

    # -- one MCP call, as writeToDestination makes it -----------------------

    def _rpc(self, run: SinkRun, tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = self._clock()
        envelope = self._call(tool, args)
        took = self._clock() - t0
        run.calls.append({"tool": tool, "rows": len(args.get("data") or []), "took_s": took,
                          "answer": envelope})
        if took > DEST_HTTP_TIMEOUT_S:
            # httpClient.Do fails (main.go:9483); the connector has run on.
            raise TimeoutError(f"Client.Timeout exceeded while awaiting headers ({took:.0f}s)")
        res = envelope.get("result") if isinstance(envelope.get("result"), dict) else envelope
        return res

    def _params(self, rows: List[Dict[str, Any]], table: str, key_fields: List[str],
                column_types: Dict[str, str]) -> Dict[str, Any]:
        params: Dict[str, Any] = {"config": dict(self.config), "data": rows, "table": table}  # :9348
        if key_fields:  # :9365
            params["key_fields"] = list(key_fields)
            params["primary_key_fields"] = list(key_fields)
        if column_types:  # :9380
            params["column_types"] = dict(column_types)
        return params

    def write(self, run: SinkRun, rows: List[Dict[str, Any]], table: str, key_fields: List[str],
              column_types: Dict[str, str]) -> int:
        """``writeToDestination`` for an API destination: returns the count the
        connector reported, or raises with the sink's error text."""
        params = self._params(rows, table, key_fields, column_types)
        tool = f"{self.dest_type}_import_data"  # :9445
        if key_fields:  # :9448
            tool = f"{self.dest_type}_upsert_data"
        elif not _truthy_append(self.config):  # :9459 — keyless, not append mode
            tool = f"{self.dest_type}_upsert_data"
            params["synthetic_pk"] = True
        res = self._rpc(run, tool, params)
        if res.get("success") is not True:
            import_tool = f"{self.dest_type}_import_data"
            if tool != import_tool and dest_tool_missing(res):  # writeToDestination's fallback
                res = self._rpc(run, import_tool, params)
            if res.get("success") is not True:
                raise RuntimeError(f"dest error: {dest_error_text(res)}")
        for k in WRITE_COUNT_FIELDS:  # :9556 extractDestRowCount
            if k in res:
                try:
                    n = int(res[k])
                except (TypeError, ValueError):
                    continue
                if n >= 0:
                    return n
        raise RuntimeError(f"dest response missing write-count field (any of {list(WRITE_COUNT_FIELDS)})")

    # -- capabilities, the reload cleanup and the per-message loop -----------

    def _capabilities(self, run: SinkRun) -> Dict[str, Any]:
        """``resolveDDLSupport`` (main.go:8855): one ``get_capabilities`` probe,
        kept once it gets a definitive answer."""
        if self._caps is None:
            try:
                res = self._rpc(run, f"{self.dest_type}_get_capabilities", {})
            except TimeoutError:
                return {}
            if not isinstance(res, dict) or "error" in res and "success" not in res:
                return {}
            caps = res.get("capabilities") if isinstance(res.get("capabilities"), dict) else {}
            self._caps = {**caps, **{k: v for k, v in res.items() if k != "capabilities"}}
        return self._caps

    def _can_drop(self, run: SinkRun) -> bool:
        """``reloadCanDropTable`` → ``probeDDLSupport`` (main.go:8819-8851)."""
        caps = self._capabilities(run)
        return _truthy(caps.get("supports_ddl")) and _truthy(caps.get("auto_create_destination_tables"))

    def _by_record_ids(self, run: SinkRun) -> bool:
        """``DDLSupport.recordIDs`` (api_dest_rows.go): the connector addresses
        records by the ids it gave them, and answers one result per row. Append
        mode keeps import_data — every row a new record, as the user asked."""
        return _truthy(self._capabilities(run).get("record_ids")) and not _truthy_append(self.config)

    def run(self, rows: List[Dict[str, Any]], table: str, key_fields: List[str],
            column_types: Optional[Dict[str, str]] = None, reload: bool = False,
            execution_id: Optional[str] = None) -> SinkRun:
        run = SinkRun()
        self._executions += 1
        execution = execution_id or f"exec-{self._executions}"
        by_ids = self._by_record_ids(run)
        if reload and not by_ids:  # main.go:5092-5140
            if self._can_drop(run):
                self._rpc(run, f"{self.dest_type}_drop_table", {"config": dict(self.config), "table": table})
                run.reload_cleanup = "dropped"
            else:
                run.reload_cleanup = "skipped"
        for message in chunk(rows):
            if by_ids:
                run.batches.append(self._write_rows(run, message, table, key_fields, column_types or {},
                                                    execution))
                continue
            err = ""
            written = 0
            attempt = 0
            for attempt in range(1, MAX_BATCH_ATTEMPTS + 1):  # :5200
                try:
                    written = self.write(run, message, table, key_fields, column_types or {})
                    err = ""
                    break
                except (RuntimeError, TimeoutError) as e:
                    err = str(e)
                    if attempt < MAX_BATCH_ATTEMPTS:  # :5234-5238 — same batch, backoff attempt*2s
                        run.backoff_s += attempt * 2
                        self._sleep(attempt * 2)
            if err:  # :5252 poison → negative ack (0) + DLQ + commit
                run.batches.append(Batch(rows=len(message), attempts=attempt, written=0, dlq=True, error=err,
                                         failed_rows=list(message)))
            else:
                run.batches.append(Batch(rows=len(message), attempts=attempt, written=written, dlq=False))
        return run

    # -- row by row, through the key map (api_dest_rows.go) -------------------

    @staticmethod
    def source_key(row: Dict[str, Any], key_fields: List[str]) -> str:
        """``apiSourceKey``: a hash of the key columns' values ("k:"), or of the
        whole row when the source has no key ("r:"), so the same row is the same
        record and the platform table holds no source value."""
        if key_fields:
            body, kind = json.dumps([row.get(k) for k in key_fields], separators=(",", ":"), default=str), "k:"
        else:
            body, kind = json.dumps(row, sort_keys=True, separators=(",", ":"), default=str), "r:"
        return kind + hashlib.sha256(body.encode()).hexdigest()

    def _send_rows(self, run: SinkRun, tool: str, keys: List[str],
                   params_for: Callable[[List[str]], Dict[str, Any]],
                   done: Callable[[str, Dict[str, Any]], None]) -> Tuple[Dict[str, str], int]:
        """``sendAPIRows``: send ``keys`` until each has a final answer. Returns
        the keys that failed (with the reason) and the calls made. A pending row
        is sent again at once; a round with a retryable failure, or with no row
        written, counts an attempt and backs off ``attempt*2`` s."""
        failed: Dict[str, str] = {}
        todo, attempt, calls = list(keys), 0, 0
        while todo:
            calls += 1
            reasons: Dict[str, str] = {}
            retry: List[str] = []
            progress = False
            try:
                res = self._rpc(run, tool, params_for(todo))
                results = res.get("results")
                if not isinstance(results, list) or len(results) != len(todo):
                    if res.get("success") is not True:
                        raise RuntimeError(f"dest error: {dest_error_text(res)}")
                    raise RuntimeError(f"dest response has {len(results) if isinstance(results, list) else 'no'}"
                                       f" per-row results for {len(todo)} rows")
            except (RuntimeError, TimeoutError) as e:
                retry, reasons = list(todo), {k: str(e) for k in todo}
            else:
                for k, r in zip(todo, results):
                    r = r if isinstance(r, dict) else {}
                    status = r.get("status")
                    if status in ("created", "updated", "deleted"):
                        progress = True
                        done(k, r)
                    elif status == "pending":
                        retry.append(k)
                        reasons[k] = f"not sent within the {API_WRITE_TIME_BUDGET_S:g} s time budget"
                    else:
                        reason = str(r.get("error") or "the destination refused the row and gave no reason")
                        if r.get("retryable") is True:
                            retry.append(k)
                            reasons[k] = reason
                        else:
                            failed[k] = reason
            todo = retry
            if not todo:
                break
            # Rows the budget did not reach are re-sent at once; anything else
            # waits, and a run of rounds that write nothing ends at the cap.
            if progress and all(reasons[k].startswith("not sent within") for k in todo):
                continue
            attempt += 1
            if attempt >= MAX_BATCH_ATTEMPTS:
                failed.update({k: reasons[k] for k in todo})
                break
            run.backoff_s += attempt * 2
            self._sleep(attempt * 2)
        return failed, calls

    def _write_rows(self, run: SinkRun, message: List[Dict[str, Any]], table: str, key_fields: List[str],
                    column_types: Dict[str, str], execution: str) -> Batch:
        """``writeAPIRows``: one Kafka message, each source row to its record."""
        keys = [self.source_key(r, key_fields) for r in message]
        last: Dict[str, Dict[str, Any]] = {}
        for r, k in zip(message, keys):
            last[k] = r  # a key twice in one message: its last row is the record
        for k in last:  # lookupAPIRecords stamps every key this run read
            if (table, k) in self.key_map:
                self.key_map[(table, k)]["last_execution"] = execution

        def params_for(todo: List[str]) -> Dict[str, Any]:
            params = self._params([last[k] for k in todo], table, key_fields, column_types)
            params["record_ids"] = [self.key_map.get((table, k), {}).get("record_id", "") for k in todo]
            params["time_budget_s"] = API_WRITE_TIME_BUDGET_S
            return params

        def done(k: str, r: Dict[str, Any]) -> None:
            rid = str(r.get("id") or "")
            if rid:
                self.key_map[(table, k)] = {"record_id": rid, "last_execution": execution}
            else:  # the next run cannot find it: it will be created again
                self.key_map.pop((table, k), None)
                run.warnings.append(f"{table}: the destination created a record and returned no id")

        failed, calls = self._send_rows(run, f"{self.dest_type}_upsert_data", list(last), params_for, done)
        failed_rows = [r for r, k in zip(message, keys) if k in failed]
        error = ""
        if failed:
            distinct = sorted(set(failed.values()))
            error = f"{len(failed_rows)} of {len(message)} rows failed: " + "; ".join(distinct[:3])
        return Batch(rows=len(message), attempts=calls, written=len(message) - len(failed_rows),
                     dlq=bool(failed_rows), error=error, failed_rows=failed_rows)


def _truthy_append(cfg: Dict[str, Any]) -> bool:
    """``cdcAppendMode`` (main.go:3012)."""
    return str(cfg.get("cdc_write_mode") or "").strip().lower() in \
        ("append", "append_only", "append-only", "history", "insert")


def _error_item_text(item: Dict[str, Any]) -> str:
    """``errorItemText`` (dest_error_text.go)."""
    for k in ("message", "error", "detail"):
        v = item.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def dest_error_text(res: Dict[str, Any]) -> str:
    """``destErrorText`` (dest_error_text.go): the reason from an ``error``
    string, a JSON-RPC ``error`` object, or an ``errors`` list."""
    e = res.get("error")
    if isinstance(e, str):
        if e.strip():
            return e
    elif isinstance(e, dict):
        if _error_item_text(e):
            return _error_item_text(e)
    elif e is not None:
        return str(e)
    items = res.get("errors")
    if isinstance(items, list) and items:
        distinct: List[str] = []
        for item in items:
            msg = item.strip() if isinstance(item, str) else (
                _error_item_text(item) if isinstance(item, dict) else str(item))
            if msg and msg not in distinct:
                distinct.append(msg)
        if len(distinct) > 3:
            distinct = distinct[:3] + ["…"]
        if distinct:
            return distinct[0] if len(items) == 1 else f"{len(items)} errors: {'; '.join(distinct)}"
    msg = res.get("message")
    if isinstance(msg, str) and msg.strip():
        return msg
    return "the destination refused the write and gave no reason"


def dest_tool_missing(res: Dict[str, Any]) -> bool:
    """``destToolMissing`` (dest_error_text.go): only a reply that says the
    TOOL is missing falls back to import_data."""
    msg = dest_error_text(res).lower()
    return "unknown tool" in msg or "tool not found" in msg or "method not found" in msg
