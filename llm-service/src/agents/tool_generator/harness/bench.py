"""
Connector bench: generate a connector from a spec, run it the way a pipeline
does against an API whose rows are known, and score what landed.

    cd llm-service/src/agents/tool_generator && python -m harness.bench

For each :data:`~harness.spec_corpus.CASES` entry:

1. ``build_contract_from_spec`` → ``build_rest_spec`` → ``ConnectorBuilder``
   (the spec-first path ``/v1/generate`` takes; no LLM, no network);
2. import the generated ``connector.py`` and call its ``export`` tool through
   ``_handle_tool_call`` (the dispatch the MCP server uses), driven by the
   executor loop port in :mod:`harness.executor_loop`;
3. compare the rows that landed with the fake API's rows.

A scorecard row per case:

* ``outcome`` — COMPLETE (every row once), LOUD_FAIL (the run failed: nothing
  is claimed), SILENT_PARTIAL (the run "succeeded" without every row — the
  failure mode that makes a pipeline untrustworthy), DUPLICATES.
* ``second`` — for a case with ``second_run``: INCREMENTAL (read only the
  changed rows), FULL_REREAD (read everything again — correct, but every run
  costs a full sweep and API quota), MISSED (a changed row did not come back).
* ``writes`` — write tools the connector offers. A connector is a source and a
  destination when its doc documents write routes (decided 2026-10-05), so the
  case fails when it offers write tools the doc does not document, or none
  when it does.

Not covered here: the container, ``/health``, ``tools/list`` over HTTP and
auth flows (TG-RuntimeSmoke in BACKLOG.md).

VERSION: 1.0.0
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .executor_loop import TableRun, map_tool_result, run_table
from .fake_api import FakeApi, serving
from .spec_corpus import CASES, Case, corpus_spec

_SHARED_CONNECTORS = Path(__file__).resolve().parents[5] / "shared" / "mcp-connectors"
_LLM_SERVICE = Path(__file__).resolve().parents[4]
_WRITE_TOOL = re.compile(r"(^|_)(create|update|delete|import|upsert|insert|write|patch|remove)(_|$)")


def _generator():
    # The generator imports ``src.utils``. Under pytest, conftest puts
    # llm-service on the path; ``python -m harness.bench`` must do it itself.
    # Appended, so ``agents`` still resolves to tool_generator/agents.
    if str(_LLM_SERVICE) not in sys.path:
        sys.path.append(str(_LLM_SERVICE))
    try:  # dual-convention import (rootdir=tool_generator vs rootdir=src)
        from agents.architect_rest import build_rest_spec
        from agents.discoverer import build_contract_from_spec
        from generator.builder import ConnectorBuilder
    except ModuleNotFoundError:
        from agents.tool_generator.agents.architect_rest import build_rest_spec
        from agents.tool_generator.agents.discoverer import build_contract_from_spec
        from agents.tool_generator.generator.builder import ConnectorBuilder
    return build_contract_from_spec, build_rest_spec, ConnectorBuilder


@dataclass
class Generated:
    connector: Any  # the generated connector instance
    resource: str
    resource_config: Dict[str, Any]
    write_tools: List[str]


_cache: Dict[str, Tuple[Any, str]] = {}


def generate(name: str, openapi: Dict[str, Any]) -> Generated:
    """Generate, import and instantiate a connector for ``openapi``."""
    key = json.dumps(openapi, sort_keys=True)
    if key not in _cache:
        build_contract_from_spec, build_rest_spec, ConnectorBuilder = _generator()
        base_url = openapi["servers"][0]["url"]
        contract = asyncio.run(build_contract_from_spec(name, openapi_spec=json.dumps(openapi), base_url=base_url))
        if contract is None or not contract.can_generate:
            raise AssertionError(f"{name}: the generator refused the spec")
        spec = build_rest_spec(contract)
        listable = [r for r in spec.resources if r.supports_list]
        if len(listable) != 1:
            raise AssertionError(f"{name}: expected one listable resource, got {[r.name for r in listable]}")
        code = ConnectorBuilder().build(spec).code
        path = Path(tempfile.mkdtemp(prefix=f"bench-{name}-")) / "connector.py"
        path.write_text(code)
        sys.path.insert(0, str(_SHARED_CONNECTORS))
        try:
            mod_name = f"bench_{name}_{len(_cache)}"
            mspec = importlib.util.spec_from_file_location(mod_name, path)
            mod = importlib.util.module_from_spec(mspec)
            mspec.loader.exec_module(mod)
        finally:
            sys.path.remove(str(_SHARED_CONNECTORS))
        cls = next(v for v in vars(mod).values()
                   if isinstance(v, type) and v.__module__ == mod_name and hasattr(v, "export"))
        _cache[key] = (cls, listable[0].name)
    cls, resource = _cache[key]
    connector = cls()
    tools = [t["name"] for t in connector.list_tools().get("tools", [])]
    return Generated(
        connector=connector,
        resource=resource,
        resource_config=dict(connector._get_resource_config(resource)),
        write_tools=sorted(t for t in tools if _WRITE_TOOL.search(t)),
    )


def _export_call(gen: Generated, config: Dict[str, Any]):
    c = gen.connector

    def call(params: Dict[str, Any]) -> Tuple[bool, str, Dict[str, Any]]:
        args = dict(params)
        args.setdefault("config", dict(config))  # client.go:233-234
        try:
            result = c._handle_tool_call({"name": f"{c.connector_type}_export", "arguments": args})
        except Exception as e:  # the MCP server turns a raise into a JSON-RPC error
            return False, f"{type(e).__name__}: {e}", {}
        return map_tool_result(result)

    return call


@dataclass
class Scorecard:
    case: str
    quality: str
    expect: str
    truth: int = 0
    landed: int = 0
    distinct: int = 0
    outcome: str = ""
    detail: str = ""
    export_calls: int = 0
    http_requests: int = 0
    slept_s: float = 0.0
    paging: str = ""
    id_field: str = ""
    second: str = ""
    second_read: Optional[int] = None
    second_changed: Optional[int] = None
    writes: List[str] = field(default_factory=list)
    expect_writes: bool = False

    @property
    def ok(self) -> bool:
        return (self.outcome == self.expect and self.second in ("", "INCREMENTAL")
                and bool(self.writes) == self.expect_writes)


def _outcome(api: FakeApi, run: TableRun) -> Tuple[str, str, int]:
    ids = [r.get("id") for r in run.rows]
    distinct = len(set(ids))
    missing = len(set(api.ids) - set(ids))
    if run.failed:
        return "LOUD_FAIL", run.failed[:160], distinct
    if missing:
        why = f"{missing} of {len(api.ids)} rows never read"
        return "SILENT_PARTIAL", why + (f"; {run.stopped}" if run.stopped else ""), distinct
    if distinct < len(ids):
        return "DUPLICATES", f"{len(ids) - distinct} rows read twice", distinct
    return "COMPLETE", run.stopped or "", distinct


def run_case(case: Case) -> Scorecard:
    api = case.make_api()
    openapi = corpus_spec(api, case.quality, **case.doc)
    gen = generate(case.name, openapi)
    rc = gen.resource_config
    card = Scorecard(case=case.name, quality=case.quality, expect=case.expect,
                     paging=str(rc.get("pagination_type") or ""), id_field=str(rc.get("id_field") or ""),
                     writes=gen.write_tools, expect_writes=bool(case.doc.get("doc_writes")))
    call = _export_call(gen, case.config)
    with serving(api):
        run = run_table(call, gen.resource)
        card.truth = len(api.records)
        card.landed = len(run.rows)
        card.outcome, card.detail, card.distinct = _outcome(api, run)
        card.export_calls = run.calls
        card.http_requests = len(api.requests)
        card.slept_s = round(sum(api.slept), 1)

        if case.second_run and card.outcome == "COMPLETE":
            changed = set(api.change(*case.second_run))
            since = str((run.watermark or {}).get("value") or "")
            field_ = str((run.watermark or {}).get("field") or "")
            again = run_table(call, gen.resource, since=since, incremental_field=field_)
            read = {r.get("id") for r in again.rows}
            card.second_read, card.second_changed = len(again.rows), len(changed)
            if again.failed or changed - read:
                card.second = "MISSED"
            elif len(again.rows) > len(changed):
                card.second = "FULL_REREAD"
            else:
                card.second = "INCREMENTAL"
    return card


def run_all(cases: Optional[List[Case]] = None) -> List[Scorecard]:
    return [run_case(c) for c in (cases or CASES)]


def render(cards: List[Scorecard]) -> str:
    head = ("case", "doc", "paging", "truth", "landed", "outcome", "expect", "calls", "http",
            "slept", "2nd run", "writes", "detail")
    rows = [head]
    for c in cards:
        second = f"{c.second} {c.second_read}/{c.second_changed}" if c.second else ""
        rows.append((c.case, c.quality, c.paging, str(c.truth), str(c.landed), c.outcome, c.expect,
                     str(c.export_calls), str(c.http_requests), f"{c.slept_s:g}s", second,
                     str(len(c.writes)), c.detail))
    widths = [max(len(r[i]) for r in rows) for i in range(len(head) - 1)]
    out = []
    for r in rows:
        out.append("  ".join(v.ljust(w) for v, w in zip(r[:-1], widths)) + "  " + r[-1])
    ok = sum(c.ok for c in cards)
    out.append(f"\n{ok}/{len(cards)} cases as expected")
    return "\n".join(out)


def main() -> int:
    import logging

    logging.disable(logging.WARNING)
    cards = run_all()
    print(render(cards))
    return 0 if all(c.ok for c in cards) else 1


if __name__ == "__main__":
    raise SystemExit(main())
