"""
The batch executor's per-table export loop, ported to Python for the bench.

A generated connector is only as good as what the pipeline lands, and what
lands is decided by two loops stacked on each other: the connector's own
``export`` (pages through the API) and the executor's loop around it (calls
``export`` again until it decides the table is done). The bench must run both,
so this module mirrors the Go loop step by step. Each step names the line it
copies; when the Go changes, change this with it.

backend-orchestrator/internal/agents/executor/executor.go:

* :3959        ``exportBatchSize := 10000`` (env ``EXECUTOR_TABLE_BATCH_ROWS``)
* :4788-4831   request params: table, format, limit, offset, use_keyset_paging,
               cursor (+ offset 0), since + 3 aliases, incremental_field
* :1512-1649   ``executeWithRetry``: 3 retries, 0.5 s backoff doubling to 5 s,
               only for a timeout / connection / rate limit / 408/429/5xx
               (``isTransientFailure``: "HTTP 503" or "status 503")
* :4833-4865   an error or ``success: false`` fails the table (loud)
* :4867-4907   rows from ``result.data``, then ``rows``, then ``records``
* :4908-4946   no rows ends the table
* :4949-4955   ``stats.watermark`` folds into the sweep watermark
* :4966-4984   ``readPageCursor`` + ``sourceHasMore``; a short page that says
               more rows follow with no cursor: fatal (SOURCE PAGING)
* :4986-4995   ``sourceWarnings`` — recorded once per table, shown on the run
* :5004-5030   a cursor that did not move: fatal on a short ``has_more`` page,
               otherwise it ends the table
* :5040-5085   the same full first page at offset > 0: fatal with no cursor
               (DATA-LOSS GUARD), otherwise stop
* :5330        ``advancePage`` — offset moves only when not keyset-paged
* :5442-5450   a page shorter than ``exportBatchSize`` ends the table, unless
               the connector says more rows follow (``pageEndsTable``)

backend-orchestrator/internal/mcp/client.go:

* :233-234     ``params["config"] = req.Config``
* :505-546     ``success: false`` → error (first ``errors[0]`` for the text);
               anything else is a success — an ``errors`` list beside
               ``success: true`` is dropped

Left out on purpose: transforms, staging, Kafka, checkpoints and the 200-batch
chunk hand-off (a resumed chunk starts where this loop would have gone on).

VERSION: 1.0.0
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

EXPORT_BATCH_SIZE = 10_000  # executor.go:3937
MAX_RETRIES = 3  # executor.go:43
INITIAL_BACKOFF_S = 0.5  # executor.go:44
MAX_BACKOFF_S = 5.0  # executor.go:45

_CLIENT_4XX = ("400", "401", "402", "403", "404", "405", "406", "409", "410", "415", "422")
_TRANSIENT_MARKERS = ("timeout", "connection", "network", "rate limit")
_TRANSIENT_CODES = ("408", "429", "500", "502", "503", "504")

# (success, error text, result) — what mcp.ExecuteResponse carries.
ExportCall = Callable[[Dict[str, Any]], Tuple[bool, str, Dict[str, Any]]]


def map_tool_result(result: Any) -> Tuple[bool, str, Dict[str, Any]]:
    """client.go:505-546 — how a ``tools/call`` result becomes Success/Error."""
    if not isinstance(result, dict):
        return True, "", {}
    if result.get("success") is False:
        msg = "Operation failed"
        if isinstance(result.get("error"), str):
            msg = result["error"]
        elif "error" not in result and isinstance(result.get("errors"), list) and result["errors"]:
            first = result["errors"][0]
            if isinstance(first, dict):
                if "status_code" in first:
                    msg = f"Operation failed (HTTP {first['status_code']})"
                if isinstance(first.get("error"), str) and first["error"]:
                    msg = first["error"]
                if isinstance(first.get("data"), str) and first["data"]:
                    msg = f"{msg}: {first['data'][:200]}"
        return False, msg, result
    return True, "", result


def _retryable(msg: str) -> bool:
    """executor.go:1599-1640 — the retry classification."""
    lower = msg.lower()
    for code in _CLIENT_4XX:
        if any(p + code in lower for p in ("http ", "status ", "status_code: ", "status: ")):
            return False
    if any(m in lower for m in ("unknown operation", "no such operation", "operation not found")):
        return False
    # isTransientFailure (executor.go:1512)
    if any(m in lower for m in _TRANSIENT_MARKERS):
        return True
    return any(p + code in lower for code in _TRANSIENT_CODES for p in ("http ", "status "))


def execute_with_retry(call: ExportCall, params: Dict[str, Any]) -> Tuple[bool, str, Dict[str, Any]]:
    """executor.go:1507 — retry a failed call while its error looks transient.
    Backoff has no jitter here so a bench run is repeatable."""
    backoff = INITIAL_BACKOFF_S
    ok, err, res = False, "", {}
    for i in range(MAX_RETRIES + 1):
        if i > 0:
            time.sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_S)
        ok, err, res = call(dict(params))
        if ok:
            return ok, err, res
        if not _retryable(err):
            break
    return ok, err, res


def _rows_of(res: Dict[str, Any]) -> List[Dict[str, Any]]:
    """executor.go:4845-4885."""
    if isinstance(res.get("result"), dict):
        res = res["result"]
    for key in ("data", "rows", "records"):
        rows = [r for r in (res.get(key) or []) if isinstance(r, dict)] if isinstance(res.get(key), list) else []
        if rows:
            return rows
    return []


def _read_page_cursor(res: Dict[str, Any]) -> Tuple[bool, Any]:
    """batch_page_cursor.go:30 ``readPageCursor`` → (offsetPaged, next)."""
    mode = str(res.get("paging_mode") or "").strip().lower()
    if mode == "offset":
        return True, None
    return False, res.get("next_cursor")


def _source_has_more(res: Dict[str, Any]) -> bool:
    """batch_page_cursor.go:118 ``sourceHasMore`` — top level or under ``stats``."""
    if res.get("has_more") is True:
        return True
    stats = res.get("stats")
    return isinstance(stats, dict) and stats.get("has_more") is True


def _source_warnings(res: Dict[str, Any]) -> List[str]:
    """batch_page_cursor.go:139 ``sourceWarnings``."""
    raw = res.get("warnings")
    if not isinstance(raw, list):
        return []
    return [w.strip() for w in raw if isinstance(w, str) and w.strip()]


def _go_json(v: Any) -> str:
    # encoding/json sorts map keys and writes no spaces.
    return json.dumps(v, sort_keys=True, separators=(",", ":"))


@dataclass
class TableRun:
    rows: List[Dict[str, Any]] = field(default_factory=list)
    calls: int = 0
    failed: Optional[str] = None  # set when the table failed loudly
    stopped: Optional[str] = None  # a guard ended the table early (a warning, not a failure)
    watermark: Optional[Dict[str, Any]] = None
    warnings: List[str] = field(default_factory=list)  # the run's source_warnings for this table


def run_table(call: ExportCall, table: str, *, since: str = "", incremental_field: str = "",
              batch_size: int = EXPORT_BATCH_SIZE, max_calls: int = 500) -> TableRun:
    run = TableRun()
    offset = 0
    cursor: Any = None
    prev_cursor_json = ""
    prev_first_row_sig = ""

    while True:
        if run.calls >= max_calls:
            run.failed = f"bench: no end of table after {max_calls} export calls"
            return run
        params: Dict[str, Any] = {  # executor.go:4766-4808
            "table": table, "format": "json", "limit": batch_size, "offset": offset,
            "use_keyset_paging": True,
        }
        if cursor is not None:
            params["cursor"] = cursor
            params["offset"] = 0
        if since:
            for k in ("since", "updated_since", "modified_since", "modified_after"):
                params[k] = since
        if incremental_field:
            params["incremental_field"] = incremental_field

        def counted(p: Dict[str, Any]) -> Tuple[bool, str, Dict[str, Any]]:
            run.calls += 1
            return call(p)

        ok, err, res = execute_with_retry(counted, params)
        if not ok:  # executor.go:4811-4843
            run.failed = err or "export failed"
            return run

        rows = _rows_of(res or {})
        if not rows:  # executor.go:4886
            return run

        if isinstance(res.get("result"), dict):
            res = res["result"]
        wm = (res.get("stats") or {}).get("watermark") if isinstance(res.get("stats"), dict) else None
        if isinstance(wm, dict) and wm:  # executor.go:4930, batch_sweep_watermark.go:50
            kept = run.watermark
            if not kept or str(wm.get("value") or "") > str(kept.get("value") or ""):
                run.watermark = dict(wm)

        offset_paged, nxt = _read_page_cursor(res)  # executor.go:4966-4984
        more = _source_has_more(res)
        if more and nxt is None and not offset_paged and len(rows) < batch_size:
            run.failed = (f"SOURCE PAGING: table {table} source connector reports more rows after "
                          f"{len(run.rows) + len(rows)} but returned no next_cursor to resume from")
            return run
        for w in _source_warnings(res):  # executor.go:4986-4995
            if w not in run.warnings:
                run.warnings.append(w)
        if offset_paged and cursor is not None:
            cursor, prev_cursor_json = None, ""
        if nxt is not None:
            nxt_json = _go_json(nxt)
            if prev_cursor_json and nxt_json == prev_cursor_json and more and len(rows) < batch_size:
                run.failed = (f"SOURCE PAGING: table {table} source connector reports more rows but "
                              f"its next_cursor did not advance — refusing to stop at {len(run.rows) + len(rows)} rows")
                return run
            if prev_cursor_json and nxt_json == prev_cursor_json and len(rows) == batch_size:
                run.stopped = "export cursor did not advance; stopping after current page"
                return run
            prev_cursor_json = nxt_json
            cursor = nxt

        sig = _go_json(rows[0])  # executor.go:5040-5085
        if offset > 0 and sig == prev_first_row_sig and len(rows) == batch_size:
            if cursor is None:
                run.failed = ("DATA-LOSS GUARD: source connector ignored OFFSET and exposed no "
                              f"usable keyset cursor — refusing to truncate at {len(run.rows)} rows")
                return run
            run.stopped = "export appears to ignore offset; stopping after first page"
            return run
        if not prev_first_row_sig:
            prev_first_row_sig = sig

        run.rows.extend(rows)
        if cursor is None:  # executor.go:5330 / batch_key_ordinal.go:47
            offset += len(rows)
        if len(rows) < batch_size and not more:  # executor.go:5442-5450 pageEndsTable
            return run
