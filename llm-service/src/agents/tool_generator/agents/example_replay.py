"""
Generator-trust phase 3c — replay the spec's documented response examples
through the record reader the generated connector ships with, before it is saved.

An OpenAPI spec often documents what a list GET returns (``responses.200.content.
<json>.example``). Discovery keeps those bodies (``extract_response_examples``,
``contract.metadata["openapi_response_examples"]``); here each listable GET
resource of the generated connector reads its example the way a pipeline run
reads the API: the shipped ``base_connector.ApiHandler.export_resource`` with
the resource's own config (pagination, records key, cursor path), one page, the
request answered with the example instead of the network.

Judged:

* **RPL001 — error, refuses the save**: the example documents records (a bare
  array, or a non-empty list under the resource's records key) and the read
  succeeded with 0 rows. That connector would run, report success and land
  nothing.
* warnings, saved with the connector: 0 rows from an example that holds a list
  of objects the records key does not name (RPL002), the read failed on the
  example (RPL003), rows that are not objects (RPL004), no ``id_field`` in any
  row so the table gets no primary key (RPL005), a documented next-page cursor
  the read did not pick up (RPL006), no ``incremental_field`` in any row so an
  incremental run gets no watermark (RPL007).

What the replay does not judge: the columns the API documents for a row — a
resource config names no columns to compare with.

The read runs in a child Python process (``-I``, a bare environment): importing
``base_connector`` installs logging filters process-wide, and the child sees no
secret of this service. Only ``base_connector.py`` and the examples run there —
the resource configs are read out of the generated code with
``ast.literal_eval``, never executed. When the replay cannot run (no
``base_connector.py`` found, the child fails or times out, a config that is not
a literal) it is skipped and logged, never a reason to refuse.

The examples are row-shaped data: none of this goes into an LLM prompt.

VERSION: 1.0.0
"""

from __future__ import annotations

import ast
import json
import logging
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .preflight import PreflightIssue

logger = logging.getLogger(__name__)

STAGE = "replay"
REPLAY_TIMEOUT_S = 20.0
REPLAY_MAX_RECORDS = 1000


@dataclass
class ReplayResult:
    ran: bool                                   # False: skipped (see skip_reason)
    issues: List[PreflightIssue] = field(default_factory=list)
    resources_checked: int = 0
    skip_reason: str = ""

    @property
    def errors(self) -> List[PreflightIssue]:
        return [i for i in self.issues if i.severity == "error"]

    @property
    def passed(self) -> bool:
        return not self.errors


# The child: loads base_connector.py from argv[1], reads each case's example
# through ApiHandler.export_resource, prints one JSON list. stdout is pointed at
# stderr until the answer is written, so nothing else lands in it.
_CHILD = r'''
import copy, importlib.util, json, sys
_out, sys.stdout = sys.stdout, sys.stderr
spec = importlib.util.spec_from_file_location("_rsync_replay_base_connector", sys.argv[1])
bc = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = bc
spec.loader.exec_module(bc)
import logging
logging.disable(logging.CRITICAL)
answers = []
for case in json.load(sys.stdin):
    body, rc = case["example"], case["resource_config"]

    class Api:
        base_url = ""

        def _make_request_v2(self, method, endpoint, config, params=None, data=None):
            return True, 200, copy.deepcopy(body), {}

    api = Api()
    try:
        res = bc.ApiHandler(api).export_resource(
            connector=api, config={}, resource=case["resource"],
            endpoint=str(rc.get("endpoint") or ""), params={},
            max_pages=1, max_records=case["max_records"],
            incremental_field=(rc.get("incremental_field") or None) if rc.get("supports_incremental") else None,
            resource_config=rc,
        )
        rows = list(res.records or [])
        objects = [r for r in rows if isinstance(r, dict)]
        answers.append({
            "resource": case["resource"],
            "ok": bool(res.success),
            "rows": len(rows),
            "objects": len(objects),
            "keys": sorted({str(k) for r in objects for k in r}),
            "cursor": bool(res.next_cursor),
            "error": "; ".join(str(e) for e in (res.errors or []))[:300],
        })
    except Exception as e:
        answers.append({"resource": case["resource"], "ok": False, "rows": 0, "objects": 0,
                        "keys": [], "cursor": False, "error": f"{type(e).__name__}: {e}"[:300]})
_out.write(json.dumps(answers))
'''


def resource_configs_from_code(code: str) -> Dict[str, Dict[str, Any]]:
    """The ``resources`` dict a generated connector's ``_get_resource_config``
    returns from, read with ``ast.literal_eval`` (never executed). {} when the
    code has no such method or its dict is not a literal."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.FunctionDef) and node.name == "_get_resource_config"):
            continue
        for stmt in node.body:
            if (isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Dict)
                    and any(isinstance(t, ast.Name) and t.id == "resources" for t in stmt.targets)):
                try:
                    value = ast.literal_eval(stmt.value)
                except (ValueError, SyntaxError, TypeError):
                    return {}
                if isinstance(value, dict):
                    return {str(k): v for k, v in value.items() if isinstance(v, dict)}
    return {}


def resolve_key_path(data: Any, path: str) -> Any:
    """The value at ``path``: the literal key, then the dots walked — the lookup
    ``base_connector.resolve_key_path`` makes. None when neither is there."""
    if not isinstance(data, dict) or not path:
        return None
    if path in data:
        return data[path]
    if "." not in path:
        return None
    cur: Any = data
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _documented_records(example: Any, records_key: str) -> Optional[list]:
    """The records the example documents beyond doubt: the body itself when it is
    an array, else the non-empty list under the resource's records key."""
    if isinstance(example, list):
        return example or None
    found = resolve_key_path(example, records_key) if records_key else None
    return found if isinstance(found, list) and found else None


def _object_lists(example: Any) -> List[str]:
    """Where a dict example holds a non-empty list of objects: top-level keys and
    one level down (``"data"``, ``"artists.items"``)."""
    paths: List[str] = []
    if not isinstance(example, dict):
        return paths
    for k, v in example.items():
        if isinstance(v, list) and v and isinstance(v[0], dict):
            paths.append(str(k))
        elif isinstance(v, dict):
            for k2, v2 in v.items():
                if isinstance(v2, list) and v2 and isinstance(v2[0], dict):
                    paths.append(f"{k}.{k2}")
    return paths


def judge(resource: str, rc: Dict[str, Any], example: Any, answer: Dict[str, Any]) -> List[PreflightIssue]:
    """Issues for one resource, from its config, its example and the child's
    answer (``ok``, ``rows``, ``objects``, ``keys``, ``cursor``, ``error``)."""
    issues: List[PreflightIssue] = []
    endpoint = str(rc.get("endpoint") or "")
    key = str(rc.get("response_data_key") or "")
    rows = int(answer.get("rows") or 0)
    where = f"'{resource}' (GET {endpoint})"

    def warn(code: str, message: str) -> None:
        issues.append(PreflightIssue(severity="warning", code=code, message=message, stage=STAGE))

    if not answer.get("ok"):
        warn("RPL003", f"{where}: reading the spec's example failed: {answer.get('error') or 'no detail'}")
        return issues

    if rows == 0:
        if _documented_records(example, key) is not None:
            shown = f"under '{key}'" if isinstance(example, dict) else "as an array"
            issues.append(PreflightIssue(
                severity="error", code="RPL001", stage=STAGE,
                message=(f"{where}: the spec's example documents records {shown}, and the "
                         f"connector reads 0 rows from it — a run would report success and "
                         f"land nothing"),
            ))
        else:
            lists = _object_lists(example)
            if lists:
                warn("RPL002", (f"{where}: the spec's example holds records under "
                                f"{', '.join(repr(p) for p in lists[:3])}, and the connector "
                                f"reads 0 rows from it (records key: {key or 'none'})"))
        return issues

    objects = int(answer.get("objects") or 0)
    if objects < rows:
        warn("RPL004", f"{where}: {rows - objects} of {rows} rows read from the spec's example are not objects")
        if not objects:
            return issues

    keys = set(answer.get("keys") or [])
    id_field = str(rc.get("id_field") or "")
    if id_field and id_field not in keys:
        warn("RPL005", (f"{where}: no '{id_field}' in the rows of the spec's example, so the "
                        f"table gets no primary key"))

    cursor_path = str(rc.get("cursor_path") or "")
    if (str(rc.get("pagination_type") or "") == "cursor"
            and str(rc.get("cursor_mode") or "response") != "last_item_id"
            and cursor_path):
        documented = resolve_key_path(example, cursor_path)
        if isinstance(documented, str) and documented and not answer.get("cursor"):
            warn("RPL006", (f"{where}: the spec's example has a next-page cursor at "
                            f"'{cursor_path}', and the connector does not read it — a run "
                            f"would stop after the first page"))

    incremental_field = str(rc.get("incremental_field") or "")
    if rc.get("supports_incremental") and incremental_field and incremental_field not in keys:
        warn("RPL007", (f"{where}: no '{incremental_field}' in the rows of the spec's example, "
                        f"so an incremental run gets no watermark"))
    return issues


def _example_key(endpoint: str) -> str:
    try:  # dual-convention import (rootdir=tool_generator vs rootdir=src)
        from utils.openapi_discovery import response_example_key
    except ImportError:
        from agents.tool_generator.utils.openapi_discovery import response_example_key
    return response_example_key("GET", endpoint)


def _run_child(base_connector: Path, cases: List[Dict[str, Any]], timeout_s: float) -> Optional[List[Dict[str, Any]]]:
    env = {"PATH": os.environ.get("PATH", "")}
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", _CHILD, str(base_connector)],
            input=json.dumps(cases), capture_output=True, text=True,
            timeout=timeout_s, env=env, cwd=str(base_connector.parent),
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        logger.warning("example replay: the child did not finish: %s", type(e).__name__)
        return None
    if proc.returncode != 0:
        logger.warning("example replay: the child exited %s: %s", proc.returncode, (proc.stderr or "")[-500:])
        return None
    try:
        answers = json.loads(proc.stdout)
    except ValueError:
        logger.warning("example replay: the child's answer is not JSON")
        return None
    return answers if isinstance(answers, list) else None


def replay_examples(
    *,
    code: str,
    examples: Dict[str, Any],
    base_connector: Optional[Path],
    listable: Optional[Iterable[str]] = None,
    timeout_s: float = REPLAY_TIMEOUT_S,
) -> ReplayResult:
    """Replay each listable GET resource's documented example (see the module
    docstring). ``listable`` limits the resources to those names (the spec's
    ``supports_list`` ones); None takes every GET resource in the code."""
    if not examples:
        return ReplayResult(ran=False, skip_reason="the spec documents no response example")
    configs = resource_configs_from_code(code)
    if not configs:
        return ReplayResult(ran=False, skip_reason="no resource config could be read from the code")
    allowed = set(listable) if listable is not None else None

    cases: List[Dict[str, Any]] = []
    for name, rc in configs.items():
        if allowed is not None and name not in allowed:
            continue
        if str(rc.get("list_method") or "GET").upper() != "GET":
            continue
        example = examples.get(_example_key(str(rc.get("endpoint") or "")))
        if not isinstance(example, (dict, list)) or not example:
            continue
        cases.append({"resource": name, "resource_config": rc, "example": example,
                      "max_records": REPLAY_MAX_RECORDS})
    if not cases:
        return ReplayResult(ran=False, skip_reason="no listable resource has a documented example")
    if base_connector is None or not base_connector.is_file():
        logger.warning("example replay: base_connector.py not found; skipped")
        return ReplayResult(ran=False, skip_reason="base_connector.py not found")

    answers = _run_child(base_connector, cases, timeout_s)
    if answers is None or len(answers) != len(cases):
        return ReplayResult(ran=False, skip_reason="the replay process failed")

    issues: List[PreflightIssue] = []
    for case, answer in zip(cases, answers):
        if not isinstance(answer, dict):
            continue
        issues.extend(judge(case["resource"], case["resource_config"], case["example"], answer))
    return ReplayResult(ran=True, issues=issues, resources_checked=len(cases))
