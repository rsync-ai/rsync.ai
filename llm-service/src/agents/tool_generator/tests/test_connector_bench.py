"""
Connector bench in CI: every spec in the corpus is generated into a connector,
run the way a pipeline runs it against a fake API whose rows are known, and
scored on what landed (see ``harness/bench.py``).

A case that fails today is a strict xfail naming its Known issue. When a fix
makes one pass, the XPASS fails the run: drop that case's entry from
``KNOWN_FAILURES`` in the same PR, so the bench ratchets and never slides back.

    cd llm-service/src/agents/tool_generator && python -m pytest tests/test_connector_bench.py -q
    cd llm-service/src/agents/tool_generator && python -m harness.bench   # the scorecard

Offline: no network (refused, see ``test_bench_refuses_the_network``), no
LLM, no Docker; fake time, so rate-limit windows cost nothing.

VERSION: 1.0.0
"""

from __future__ import annotations

import base64
import logging
import os
import socket
import sys

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    # Appended, not inserted: only the top-level name ``harness`` is needed,
    # and an insert would shadow ``agents`` for the src/agents convention.
    sys.path.append(_TOOLGEN)

from harness.bench import Scorecard, _outcome, render, run_case  # noqa: E402
from harness.executor_loop import TableRun  # noqa: E402
from harness.fake_api import BENCH_ORIGIN, FakeApi, NetworkRefused, serving  # noqa: E402
from harness.spec_corpus import CASES  # noqa: E402

# case → Known issue. Measured 2026-10-04 on main 3f8d4835: 7/20 as expected;
# 19/20 once paging, page errors and incremental were fixed (Phase 1); 20/20
# once write tools were wanted whenever the doc documents write routes
# (decided 2026-10-05; KI-GENERATED-CONNECTOR-WRITES-BY-DEFAULT retired).
KNOWN_FAILURES: dict = {}


@pytest.fixture(autouse=True, scope="module")
def _quiet():
    logging.disable(logging.WARNING)
    yield
    logging.disable(logging.NOTSET)


def _params():
    for case in CASES:
        marks = []
        if case.name in KNOWN_FAILURES:
            marks.append(pytest.mark.xfail(strict=True, reason=KNOWN_FAILURES[case.name]))
        yield pytest.param(case, id=case.name, marks=marks)


@pytest.mark.parametrize("case", list(_params()))
def test_case(case):
    card = run_case(case)
    assert card.ok, "\n" + render([card])


def test_known_failures_name_real_cases():
    assert set(KNOWN_FAILURES) <= {c.name for c in CASES}


# --- controls: the bench can fail, and can pass, for the right reason ------


def _client(api: FakeApi):
    """A correct hand-written client for each paging style: what a connector
    that reads everything would do."""
    rows, n, params = [], 0, {}
    path = BENCH_ORIGIN + api.path.format(**api.path_values)
    while n < 1000:
        n += 1
        status, body, headers = api.handle("GET", path, params)
        assert status == 200, (status, body)
        page = body if isinstance(body, list) else body
        for part in (api.data_key.split(".") if api.data_key else []):
            page = page[part]
        rows.extend(page)
        if api.paging == "offset":
            if len(page) < api.page_cap:
                return rows
            params = {api.offset_name: len(rows)}
        elif api.paging == "page":
            if body.get("last_page"):
                return rows
            params = {api.page_name: int(params.get(api.page_name, api.page_start)) + 1}
        elif api.paging == "link":
            if "Link" not in headers:
                return rows
            path, params = headers["Link"].split(";")[0].strip("<>"), {}
        elif api.paging == "cursor":
            if not body[api.cursor_key]:
                return rows
            params = {api.cursor_name: body[api.cursor_key]}
        elif api.paging == "stripe":
            if not body["has_more"]:
                return rows
            params = {"starting_after": page[-1]["id"]}
    raise AssertionError("no end of table")


@pytest.mark.parametrize("case", [c for c in CASES if not (c.api.get("status_at") or c.api.get("fail_from")
                                                          or c.api.get("rate_limit_at"))], ids=lambda c: c.name)
def test_fake_api_serves_every_row_to_a_correct_client(case):
    api = case.make_api()
    got = [r["id"] for r in _client(api)]
    assert got == api.ids


def test_fake_api_since_filter_returns_only_changed_rows():
    api = FakeApi(rows=50, paging="offset")
    before = api.records[-1]["updated_at"]
    changed = api.change(2, 3)
    _, body, _ = api.handle("GET", BENCH_ORIGIN + api.path, {"updated_since": before})
    assert sorted(r["id"] for r in body["data"]) == sorted(changed)


def test_fake_api_faults_fire_as_configured():
    api = FakeApi(rows=10, status_at={1: 503}, fail_from=(3, 500))
    url = BENCH_ORIGIN + api.path
    assert [api.handle("GET", url, {})[0] for _ in range(4)] == [503, 200, 500, 500]
    limited = FakeApi(rows=10, rate_limit_at=1, rate_limit_window_s=30, rate_limit_header="X-RateLimit-Reset")
    status, _, headers = limited.handle("GET", url, {})
    assert status == 429 and int(headers["X-RateLimit-Reset"]) == int(limited.now) + 30
    limited.now += 30
    assert limited.handle("GET", url, {})[0] == 200


def test_cursor_token_is_opaque_base64():
    api = FakeApi(rows=150, paging="cursor")
    _, body, _ = api.handle("GET", BENCH_ORIGIN + api.path, {})
    assert base64.urlsafe_b64decode(body["next_cursor"]).decode() == "o:100"


def test_scorecard_names_each_way_a_run_can_go_wrong():
    api = FakeApi(rows=3)
    rows = [dict(r) for r in api.records]
    assert _outcome(api, TableRun(rows=rows))[0] == "COMPLETE"
    assert _outcome(api, TableRun(rows=rows[:2]))[0] == "SILENT_PARTIAL"
    assert _outcome(api, TableRun(rows=rows + rows[:1]))[0] == "DUPLICATES"
    assert _outcome(api, TableRun(rows=rows[:2], failed="HTTP 503"))[0] == "LOUD_FAIL"


def test_scorecard_wants_write_tools_exactly_when_the_doc_has_write_routes():
    def card(writes, expect_writes):
        return Scorecard(case="c", quality="clean", expect="COMPLETE", outcome="COMPLETE",
                         writes=writes, expect_writes=expect_writes)

    assert card([], False).ok
    assert card(["upsert_data"], True).ok
    assert not card(["upsert_data"], False).ok, "a read-only doc must not get write tools"
    assert not card([], True).ok, "a doc with write routes must make a destination"


def test_bench_refuses_the_network():
    import requests

    api = FakeApi(rows=1)
    with serving(api):
        with pytest.raises(NetworkRefused):
            requests.get("https://example.com/")
        with pytest.raises(NetworkRefused):
            requests.Session().post("https://example.com/token", data={"a": "b"})
        with pytest.raises(socket.gaierror):
            socket.getaddrinfo("example.com", 443)
        with pytest.raises(NetworkRefused):
            socket.create_connection(("93.184.216.34", 443))
        assert requests.get(BENCH_ORIGIN + api.path).status_code == 200
    assert api.requests and api.requests[0]["path"] == api.path


def test_the_documented_scorecard_command_imports_the_generator():
    """``python -m harness.bench`` from tool_generator/ (runbook, this file's
    docstring) runs without pytest's conftest, so llm-service is not on the
    path; the generator's ``src.utils`` imports must still resolve."""
    import subprocess

    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    probe = "from harness.bench import _generator; _generator(); print('imported')"
    done = subprocess.run([sys.executable, "-B", "-c", probe], cwd=_TOOLGEN, env=env,
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip() == "imported"
