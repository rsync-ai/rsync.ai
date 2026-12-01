"""
In-process fake REST API with a known set of rows, for the connector bench.

A generated connector talks to it through the real ``requests`` stack:
:func:`serving` replaces only the transport (``HTTPAdapter.send``), so the
connector's own paging, retry and SSRF code all run unchanged, whichever
``requests`` entry point it uses. Nothing leaves the process: a request to any
host other than :data:`BENCH_HOST` raises, no name is resolved and no socket
connects.

Each knob copies something a real API does:

* ``paging`` — ``offset`` (``?offset=&limit=``), ``page`` (``?page=&per_page=``,
  numbered from ``page_start``; ClickUp counts from 0), ``cursor`` (an opaque
  token in the body at ``cursor_key``), ``stripe`` (``?starting_after=<id>`` +
  ``has_more``), ``link`` (an RFC 8288 ``Link: <…>; rel="next"`` header, GitHub).
* ``page_cap`` — the most rows the server sends per page, whatever was asked.
* ``limit_name=None`` — the API takes no page size (ClickUp tasks: always 100).
* ``end_flag`` — ``has_more`` / ``last_page`` in the body, or None.
* ``data_key`` — where the rows sit (``""`` = a bare top-level array).
* ``status_at`` — answer the Nth list request with an HTTP status, once.
* ``fail_from`` — answer every list request from the Nth on with a status.
* ``rate_limit_at`` — from the Nth request, 429 until ``rate_limit_window_s``
  of fake time has passed, announced by ``Retry-After`` or by ClickUp's
  ``X-RateLimit-Reset`` (epoch seconds).

Writes (``writes=True``, for the destination bench): ``POST`` on the list path
creates a record under an id the server picks — as every SaaS API does, so a
client-sent ``id`` is ignored — and ``GET`` / ``PUT`` / ``PATCH`` / ``DELETE``
on ``<path>/<id>`` read, change and remove one.

* ``id_style`` — ``srv`` (``srv_00001``, never equal to a source key) or
  ``int`` (1, 2, 3 …: Pipedrive, Freshdesk, Zendesk).
* ``id_from`` — the API takes a new record's id from this body field instead
  (an API keyed by the caller's own id, like an ``external_id`` upsert route).
* ``seed`` — records already in the API before the run, not from the source.
  A write to one is recorded in :attr:`FakeApi.touched_seeded`.
* ``required`` — fields a create must carry, non-empty; a create without one
  is a 400 and lands nothing (ClickUp: a task needs a ``name``).
* ``write_status_at`` — answer the Nth write request with an HTTP status,
  once, landing nothing.
* ``write_latency_s`` — fake seconds each write takes (a slow API).

Time is fake: :func:`serving` replaces ``time.time`` and ``time.sleep`` with a
clock that only moves when the connector sleeps, so a 60-second rate-limit
window costs nothing and the waits are recorded in :attr:`FakeApi.slept`.

VERSION: 1.2.0
"""

from __future__ import annotations

import base64
import json
import socket
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Tuple
from unittest import mock
from urllib.parse import parse_qsl, urlencode, urlparse

BENCH_HOST = "api.bench.test"
BENCH_ORIGIN = f"https://{BENCH_HOST}"

_EPOCH = 1_767_225_600  # 2026-01-01T00:00:00Z, the fake clock's start


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _put(body: Dict[str, Any], dotted: str, value: Any) -> None:
    """Set ``value`` at a dot-path (``meta.next_cursor``) inside ``body``."""
    parts = dotted.split(".")
    node = body
    for p in parts[:-1]:
        node = node.setdefault(p, {})
    node[parts[-1]] = value


def _token(n: int) -> str:
    return base64.urlsafe_b64encode(f"o:{n}".encode()).decode()


def _untoken(tok: str) -> int:
    return int(base64.urlsafe_b64decode(tok.encode()).decode().split(":", 1)[1])


@dataclass
class FakeApi:
    rows: int = 1250
    paging: str = "offset"  # offset | page | cursor | stripe | link
    page_cap: int = 100
    default_page_size: int = 100
    data_key: str = "data"
    cursor_key: str = "next_cursor"
    end_flag: Optional[str] = None  # has_more | last_page | None
    path: str = "/v1/items"  # may hold one {placeholder}
    path_values: Dict[str, str] = field(default_factory=dict)
    offset_name: str = "offset"
    page_name: str = "page"
    page_start: int = 1
    cursor_name: str = "cursor"
    limit_name: Optional[str] = "limit"
    since_name: Optional[str] = "updated_since"
    updated_field: str = "updated_at"  # the record's modification time
    updated_unit: str = "iso"  # iso | ms (ClickUp: Unix milliseconds as a string)
    status_at: Dict[int, int] = field(default_factory=dict)
    fail_from: Optional[Tuple[int, int]] = None  # (request number, status)
    rate_limit_at: Optional[int] = None
    rate_limit_window_s: float = 60.0
    rate_limit_header: str = "Retry-After"  # or X-RateLimit-Reset
    writes: bool = False
    id_style: str = "srv"  # srv | int
    id_from: Optional[str] = None
    seed: int = 0
    required: Tuple[str, ...] = ()
    write_status_at: Dict[int, int] = field(default_factory=dict)
    write_latency_s: float = 0.0

    # Run state (reset by the bench between runs, not by the caller).
    records: List[Dict[str, Any]] = field(default_factory=list, init=False)
    requests: List[Dict[str, Any]] = field(default_factory=list, init=False)
    slept: List[float] = field(default_factory=list, init=False)
    now: float = field(default=float(_EPOCH), init=False)
    _served_once: set = field(default_factory=set, init=False)
    _limited_until: Optional[float] = field(default=None, init=False)
    created: int = field(default=0, init=False)
    seeded_ids: set = field(default_factory=set, init=False)
    touched_seeded: set = field(default_factory=set, init=False)
    deleted: List[str] = field(default_factory=list, init=False)  # ids a DELETE removed
    _writes_seen: int = field(default=0, init=False)
    _write_failed_once: set = field(default_factory=set, init=False)

    def __post_init__(self) -> None:
        self.records = [self._row(i) for i in range(1, self.rows + 1)]
        for i in range(1, self.seed + 1):
            rec = {"id": self._new_id(), "name": f"existing {i}"}
            self.records.append(rec)
            self.seeded_ids.add(str(rec["id"]))

    # -- the data ---------------------------------------------------------

    def _row(self, i: int) -> Dict[str, Any]:
        return {"id": f"it_{i:05d}", "name": f"item {i}", self.updated_field: self._stamp(_EPOCH - 86_400 + i)}

    def _stamp(self, ts: float) -> str:
        return str(int(ts * 1000)) if self.updated_unit == "ms" else _iso(ts)

    @property
    def ids(self) -> List[str]:
        return [r["id"] for r in self.records]

    def change(self, updated: int, added: int) -> List[str]:
        """Update the last ``updated`` rows and append ``added`` new ones, all
        stamped after every existing row. Returns the ids that changed."""
        self.now += 3600
        stamp = self._stamp(self.now)
        changed = []
        for r in self.records[-updated:] if updated else []:
            r[self.updated_field] = stamp
            r["name"] = r["name"] + " (edited)"
            changed.append(r["id"])
        for _ in range(added):
            r = self._row(len(self.records) + 1)
            r[self.updated_field] = stamp
            self.records.append(r)
            changed.append(r["id"])
        return changed

    def _new_id(self) -> Any:
        self.created += 1
        return self.created if self.id_style == "int" else f"srv_{self.created:05d}"

    def _find(self, rid: str) -> Optional[Dict[str, Any]]:
        return next((r for r in self.records if str(r["id"]) == rid), None)

    def _write(self, method: str, rid: Optional[str], body: Any) -> Tuple[int, Any, Dict[str, str]]:
        self._writes_seen += 1
        n = self._writes_seen
        self.now += self.write_latency_s
        if n in self.write_status_at and n not in self._write_failed_once:
            self._write_failed_once.add(n)
            return self.write_status_at[n], {"error": "service unavailable"}, {}
        fields = {k: v for k, v in (body if isinstance(body, dict) else {}).items() if k != "id"}
        if rid is None:  # create
            missing = [f for f in self.required if fields.get(f) in (None, "")]
            if missing:
                return 400, {"err": f"{missing[0]} is required", "ECODE": "INPUT_005"}, {}
            if self.id_from and fields.get(self.id_from) not in (None, ""):
                if self._find(str(fields[self.id_from])) is not None:
                    return 409, {"err": "a record with this id exists"}, {}
                rec = {"id": fields[self.id_from], **fields}
            else:
                rec = {"id": self._new_id(), **fields}
            self.records.append(rec)
            return 200, rec, {}
        rec = self._find(rid)
        if rec is None:
            return 404, {"err": f"no record {rid!r}"}, {}
        if rid in self.seeded_ids:
            self.touched_seeded.add(rid)
        if method == "DELETE":
            self.records.remove(rec)
            self.deleted.append(rid)
            return 204, {}, {}
        if method == "PUT":
            rec.clear()
            rec["id"] = int(rid) if self.id_style == "int" else rid
        rec.update(fields)
        return 200, rec, {}

    # -- the HTTP surface -------------------------------------------------

    def _match_path(self, path: str) -> Optional[Dict[str, str]]:
        want = self.path.strip("/").split("/")
        got = path.strip("/").split("/")
        if len(want) != len(got):
            return None
        bound: Dict[str, str] = {}
        for w, g in zip(want, got):
            if w.startswith("{") and w.endswith("}"):
                bound[w[1:-1]] = g
            elif w != g:
                return None
        return bound

    def handle(self, method: str, url: str, params: Optional[Dict[str, Any]],
               body: Any = None) -> Tuple[int, Any, Dict[str, str]]:
        parsed = urlparse(url)
        q: Dict[str, Any] = dict(parse_qsl(parsed.query))
        q.update({k: v for k, v in (params or {}).items() if v is not None})
        method = method.upper()
        self.requests.append({"method": method, "path": parsed.path, "params": dict(q)})
        n = len(self.requests)

        bound = self._match_path(parsed.path)
        rid: Optional[str] = None
        if bound is None and self.writes:  # <path>/<id>
            head, _, rid = parsed.path.rstrip("/").rpartition("/")
            bound = self._match_path(head)
        if not self.writes:
            allowed: Tuple[str, ...] = ("GET",)
        elif rid is None:
            allowed = ("GET", "POST")
        else:
            allowed = ("GET", "PUT", "PATCH", "DELETE")
        if bound is None or method not in allowed:
            return 404, {"error": f"no route {method} {parsed.path}"}, {}
        for k, v in bound.items():
            if self.path_values.get(k) != v:
                return 404, {"error": f"unknown {k} {v!r}"}, {}

        if self.fail_from and n >= self.fail_from[0]:
            return self.fail_from[1], {"error": "service unavailable"}, {}
        if n in self.status_at and n not in self._served_once:
            self._served_once.add(n)
            return self.status_at[n], {"error": "service unavailable"}, {}
        if self.rate_limit_at and n >= self.rate_limit_at and self._limited_until is None:
            self._limited_until = self.now + self.rate_limit_window_s
        if self._limited_until is not None and self.now < self._limited_until:
            if self.rate_limit_header == "X-RateLimit-Reset":
                hdr = {"X-RateLimit-Reset": str(int(self._limited_until)), "X-RateLimit-Remaining": "0"}
            else:
                hdr = {"Retry-After": str(int(self._limited_until - self.now + 0.999))}
            return 429, {"err": "Rate limit reached"}, hdr

        if rid is not None and method == "GET":
            rec = self._find(rid)
            return (200, dict(rec), {}) if rec else (404, {"err": f"no record {rid!r}"}, {})
        if method != "GET":
            return self._write(method, rid, body)

        rows = self.records
        since = q.get(self.since_name) if self.since_name else None
        if since:
            f = self.updated_field
            if self.updated_unit == "ms":
                try:
                    floor = int(float(since))
                except ValueError:  # an ISO time sent to a Unix-ms filter
                    return 400, {"err": f"{self.since_name} must be Unix time in milliseconds"}, {}
                rows = [r for r in rows if int(r[f]) > floor]
            else:
                rows = [r for r in rows if r[f] > str(since)]

        size = self.default_page_size
        if self.limit_name and q.get(self.limit_name) not in (None, ""):
            size = int(q[self.limit_name])
        size = max(1, min(size, self.page_cap))

        out: Dict[str, Any] = {}
        headers: Dict[str, str] = {}
        if self.paging == "offset":
            start = int(q.get(self.offset_name) or 0)
        elif self.paging in ("page", "link"):
            start = (int(q.get(self.page_name) or self.page_start) - self.page_start) * size
        elif self.paging == "cursor":
            tok = q.get(self.cursor_name)
            start = _untoken(tok) if tok else 0
        elif self.paging == "stripe":
            after = q.get("starting_after")
            ids = [r["id"] for r in rows]
            start = ids.index(after) + 1 if after in ids else 0
        else:
            raise ValueError(f"unknown paging {self.paging!r}")
        page = [dict(r) for r in rows[start:start + size]]
        more = start + len(page) < len(rows)

        if self.paging == "cursor":
            _put(out, self.cursor_key, _token(start + len(page)) if more else None)
        if self.paging == "stripe" or self.end_flag == "has_more":
            out["has_more"] = more
        if self.end_flag == "last_page":
            out["last_page"] = not more
        if self.paging == "link" and more:
            nxt = dict(q)
            nxt[self.page_name] = int(q.get(self.page_name) or self.page_start) + 1
            headers["Link"] = f'<{BENCH_ORIGIN}{parsed.path}?{urlencode(nxt)}>; rel="next"'

        if not self.data_key:
            return 200, page, headers
        _put(out, self.data_key, page)
        return 200, out, headers


def _response(status: int, body: Any, headers: Dict[str, str], request):
    import requests
    from requests.structures import CaseInsensitiveDict

    resp = requests.Response()
    resp.status_code = status
    resp._content = json.dumps(body).encode()
    resp.headers = CaseInsensitiveDict({"Content-Type": "application/json", **headers})
    resp.url = request.url
    resp.encoding = "utf-8"
    resp.request = request
    return resp


class NetworkRefused(AssertionError):
    """The code under test tried to reach a real host."""


@contextmanager
def serving(api: FakeApi) -> Iterator[FakeApi]:
    """Route every ``requests`` call to ``api``, refuse all other network use,
    and run on ``api``'s fake clock."""
    from requests.adapters import HTTPAdapter

    def fake_send(self, request, **kwargs):
        if urlparse(request.url).hostname != BENCH_HOST:
            raise NetworkRefused(f"bench: real network call refused: {request.method} {request.url}")
        sent = None
        if request.body:
            raw = request.body.decode() if isinstance(request.body, bytes) else request.body
            try:
                sent = json.loads(raw)
            except ValueError:
                sent = dict(parse_qsl(raw))
        status, body, headers = api.handle(request.method or "GET", request.url, None, sent)
        resp = _response(status, body, headers, request)
        resp.connection = self
        return resp

    def no_dns(host, *args, **kwargs):
        # The SSRF guard lets an unresolvable name through to ``requests``,
        # which then reaches ``fake_send`` above.
        raise socket.gaierror(f"bench: no DNS for {host!r}")

    def no_connect(*args, **kwargs):
        raise NetworkRefused(f"bench: socket connect refused: {args!r}")

    def fake_sleep(seconds: float) -> None:
        api.slept.append(float(seconds))
        api.now += float(seconds)

    with mock.patch.object(HTTPAdapter, "send", fake_send), \
            mock.patch.object(socket, "getaddrinfo", no_dns), \
            mock.patch.object(socket, "create_connection", no_connect), \
            mock.patch.object(socket.socket, "connect", no_connect), \
            mock.patch.object(time, "time", lambda: api.now), \
            mock.patch.object(time, "sleep", fake_sleep):
        yield api
