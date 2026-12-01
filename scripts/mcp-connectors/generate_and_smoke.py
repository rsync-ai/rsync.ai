#!/usr/bin/env python3
"""
generate_and_smoke.py — Tier-2 connector smoke driver.

For each row in the connector matrix (``smoke_fixtures.yaml``) this drives the
end-to-end loop the orchestrator would:

    generate-from-spec  ->  (deploy)  ->  test_connection  ->  fetch sample rows
                                       ->  assert capability matches the docs

It is the "generate multiple connectors, test connections, get data, and make
sure source/destination match the docs' capability" loop in one runnable script.

Run INSIDE the tool-generator container (it reaches /v1/generate on localhost
and the connector containers by name):

    docker cp scripts/mcp-connectors/generate_and_smoke.py \\
        rsync-ai-tool-generator:/app/scripts/generate_and_smoke.py
    docker cp scripts/mcp-connectors/smoke_fixtures.yaml \\
        rsync-ai-tool-generator:/app/scripts/smoke_fixtures.yaml
    docker exec -w /app rsync-ai-tool-generator python scripts/generate_and_smoke.py \\
        --fixtures scripts/smoke_fixtures.yaml --probe-only --json

Modes
-----
  --probe-only   skip generation; drive every connector's already-deployed
                 container (test_connection + sample fetch). Immediately runnable
                 against the live stack.
  (default)      generate each non-deployed_only row via /v1/generate, derive the
                 expected capability from the spec, and assert conformance.
  --deploy       after generating, POST /v1/deploy build_if_missing=true, poll
                 health, then probe the fresh container.

Exit code is non-zero if any hard/conformance assertion fails. xfail rows that
fail as predicted do NOT fail the run.

VERSION: 1.0.0
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# harness.* lives in the tool_generator package; make it importable whether this
# script runs from /app (container) or the repo checkout.
for _cand in (
    "/app/src/agents/tool_generator",
    __file__.rsplit("/scripts/", 1)[0] + "/llm-service/src/agents/tool_generator",
):
    if _cand not in sys.path:
        sys.path.insert(0, _cand)

from harness.conformance import (  # noqa: E402
    Capability,
    conformance_report,
    expected_capability_from_openapi,
    generated_capability_from_metadata,
)
from harness.fixtures import Fixture, load_fixtures  # noqa: E402
from harness import jsonrpc  # noqa: E402

_DEAD_MODES = {"upsert", "delete"}  # advertised but unroutable today (mcp/client.go)
_CORE = {"test_connection", "validate_config", "discover_schema", "get_capabilities", "export"}


@dataclass
class Result:
    name: str
    generated: bool = False
    deployed: bool = False
    test_connection: Optional[bool] = None
    sample_rows: Optional[int] = None
    conformance_ok: Optional[bool] = None
    warnings: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    xfail_hits: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def as_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name, "generated": self.generated, "deployed": self.deployed,
            "test_connection": self.test_connection, "sample_rows": self.sample_rows,
            "conformance_ok": self.conformance_ok, "warnings": self.warnings,
            "errors": self.errors, "xfail_hits": self.xfail_hits, "ok": self.ok,
        }


def _post_json(url: str, payload: Dict[str, Any], timeout: float = 120.0) -> Dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return {"status": resp.status, "body": json.loads(resp.read().decode("utf-8"))}
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8"))
        except Exception:
            detail = {"detail": str(e)}
        return {"status": e.code, "body": detail}


# --- generate -------------------------------------------------------------

def _generate_request(fx: Fixture) -> Dict[str, Any]:
    req: Dict[str, Any] = {"api_name": fx.name, "save_artifacts": False, "use_context7": False}
    if fx.inline_spec is not None:
        req["openapi_spec"] = json.dumps(fx.inline_spec)
        srv = (fx.inline_spec.get("servers") or [{}])[0].get("url")
        if srv:
            req["base_url"] = srv
    elif fx.openapi_spec_url:
        req["openapi_spec_url"] = fx.openapi_spec_url
    elif fx.graphql_endpoint:
        req["graphql_endpoint"] = fx.graphql_endpoint
    return req


def _expected_capability(fx: Fixture, generated: Capability) -> Capability:
    """Independent oracle: from an inline spec we re-derive fully; for a remote
    spec we trust the matrix author's source/destination/pagination assertions
    and don't second-guess modes (we lack the raw spec here)."""
    if fx.inline_spec is not None:
        return expected_capability_from_openapi(fx.inline_spec)
    return Capability(
        supports_source=fx.expect_source,
        supports_destination=fx.expect_destination,
        destination_modes=generated.destination_modes,  # not independently known
        paginates=fx.expect_pagination,
    )


def _inprocess_metadata(fx: Fixture) -> Optional[Dict[str, Any]]:
    """Capability metadata via the SAME deterministic build /v1/generate uses
    for spec-first. Needed because the dry-run HTTP response (save_artifacts=
    False) returns an EMPTY ``metadata`` dict — capability flags only exist in
    ``spec.to_metadata_dict()`` or the persisted artifact (a real finding)."""
    if fx.inline_spec is None:
        return None
    import asyncio

    from agents.discoverer import build_contract_from_spec  # lazy: heavy import
    from agents.architect_rest import build_rest_spec
    from agents.architect_graphql import build_graphql_spec

    base = (fx.inline_spec.get("servers") or [{}])[0].get("url") or "https://api.example.test"
    contract = asyncio.run(build_contract_from_spec(
        fx.name, openapi_spec=json.dumps(fx.inline_spec), base_url=base,
    ))
    if contract is None or not contract.can_generate:
        return None
    spec = build_graphql_spec(contract) if fx.protocol == "graphql" else build_rest_spec(contract)
    return spec.to_metadata_dict()


def _run_generate(fx: Fixture, tg_url: str, res: Result) -> Optional[Dict[str, Any]]:
    out = _post_json(f"{tg_url}/v1/generate", _generate_request(fx))
    status, body = out["status"], out["body"]
    if status != 200:
        res.errors.append(f"/v1/generate -> {status}: {str(body)[:160]}")
        return None
    res.generated = True

    metadata = body.get("metadata") or {}
    if "supports_source" not in metadata:
        # dry-run response omits capability; recover it from the same build.
        derived = _inprocess_metadata(fx)
        if derived is not None:
            metadata = derived
        else:
            res.warnings.append("capability absent from dry-run response "
                                "(covered by Tier-1 integration test)")
            return metadata

    generated = generated_capability_from_metadata(metadata)
    expected = _expected_capability(fx, generated)
    report = conformance_report(fx.name, expected, generated, dead_modes=_DEAD_MODES)
    res.conformance_ok = report.conformance_ok
    for f in report.findings:
        if not f.ok and f.severity in ("hard", "conformance"):
            res.errors.append(f"conformance:{f.assertion} exp={f.expected} gen={f.generated}")
    for f in report.advisory_failures:
        res.warnings.append(f"{f.assertion}:{f.generated}")
    return metadata


# --- probe (drive a deployed connector) -----------------------------------

def _probe(fx: Fixture, base_url: str, res: Result) -> None:
    try:
        lt = jsonrpc.list_tools(base_url, timeout=15)
    except Exception as e:
        res.errors.append(f"unreachable {base_url}: {e}")
        return

    tc = jsonrpc.find_tool(lt, "test_connection")
    if not tc:
        res.errors.append("no test_connection tool")
        return

    tc_res: Dict[str, Any] = {}
    try:
        tc_res = jsonrpc.call_tool(base_url, tc, config={}, timeout=25)
        ok = bool(tc_res.get("success"))
    except Exception as e:
        ok = False
        res.warnings.append(f"test_connection raised: {e}")
    res.test_connection = ok
    if not ok:
        if "test_connection" in fx.xfail:
            res.xfail_hits.append("test_connection")
        else:
            res.errors.append(f"test_connection=false ({tc_res.get('error')})")

    # best-effort sample fetch: call each non-core source op until one yields rows.
    prefix_len = len(tc) - len("test_connection")
    source_ops = [n for n in jsonrpc.tool_names(lt) if n[prefix_len:] not in _CORE]
    for op in source_ops[:4]:
        try:
            r = jsonrpc.call_tool(base_url, op, config={}, params={"limit": 2}, timeout=25)
        except Exception:
            continue
        rows = jsonrpc.extract_records(r)
        if not rows and isinstance(r, dict):
            # some connectors return the raw operation result under its field name
            for v in r.values():
                if isinstance(v, list):
                    rows = v
                    break
        if rows:
            res.sample_rows = len(rows)
            break
    if res.sample_rows is None and res.test_connection:
        res.warnings.append("no sample rows fetched (source-op param shape varies)")


def _deploy_and_probe(fx: Fixture, args: argparse.Namespace, res: Result) -> None:
    out = _post_json(
        f"{args.tool_generator_url}/v1/deploy",
        {"connector_name": fx.name, "version": "latest", "build_if_missing": True},
    )
    if out["status"] != 200 or not out["body"].get("success"):
        res.warnings.append(f"deploy: {out['status']} {str(out['body'])[:120]}")
        return
    res.deployed = True
    base = args.connector_url_template.format(name=fx.name)
    for _ in range(args.deploy_poll):
        try:
            jsonrpc.list_tools(base, timeout=5)
            break
        except Exception:
            time.sleep(2)
    _probe(fx, base, res)


# --- orchestrate ----------------------------------------------------------

def run(fixtures: List[Fixture], args: argparse.Namespace) -> List[Result]:
    results: List[Result] = []
    for fx in fixtures:
        if args.only and fx.name not in args.only:
            continue
        res = Result(name=fx.name)

        if args.probe_only or fx.deployed_only:
            base = args.connector_url_template.format(name=fx.name)
            _probe(fx, base, res)
        else:
            metadata = _run_generate(fx, args.tool_generator_url, res)
            if metadata is not None and args.deploy and not fx.protected:
                _deploy_and_probe(fx, args, res)

        results.append(res)
    return results


def _print_table(results: List[Result]) -> None:
    print(f"{'connector':<26} {'gen':<4} {'test':<5} {'rows':<5} {'conform':<8} status")
    print("-" * 70)
    for r in results:
        status = "OK" if r.ok else "FAIL"
        if r.xfail_hits:
            status += f" (xfail:{','.join(r.xfail_hits)})"
        tc = "-" if r.test_connection is None else ("yes" if r.test_connection else "no")
        cf = "-" if r.conformance_ok is None else ("yes" if r.conformance_ok else "NO")
        rows = "-" if r.sample_rows is None else str(r.sample_rows)
        print(f"{r.name:<26} {('y' if r.generated else '-'):<4} {tc:<5} {rows:<5} {cf:<8} {status}")
        for w in r.warnings:
            print(f"    warn: {w}")
        for e in r.errors:
            print(f"    ERR : {e}")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Connector generate->test->sample smoke driver")
    ap.add_argument("--fixtures", required=True, help="path to smoke_fixtures.yaml")
    ap.add_argument("--only", nargs="*", default=None, help="restrict to these connector names")
    ap.add_argument("--probe-only", action="store_true",
                    help="skip generation; drive already-deployed containers")
    ap.add_argument("--deploy", action="store_true",
                    help="after generating, deploy + probe the fresh container")
    ap.add_argument("--deploy-poll", type=int, default=30, help="health poll attempts")
    ap.add_argument("--tool-generator-url", default="http://localhost:5010")
    ap.add_argument("--connector-url-template",
                    default="http://rsync-ai-{name}-v1-0-0-mcp:8000",
                    help="how to reach a deployed connector by name")
    ap.add_argument("--json", action="store_true", help="emit JSON report to stdout")
    args = ap.parse_args(argv)

    fixtures = load_fixtures(args.fixtures)
    results = run(fixtures, args)

    if args.json:
        print(json.dumps({"results": [r.as_dict() for r in results]}, indent=2))
    else:
        _print_table(results)

    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
