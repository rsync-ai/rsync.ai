"""GET /v1/discover/metrics reaches the metrics handler.

THE BUG. Starlette matches routes in declaration order, and
``GET /v1/discover/{session_id}`` was declared before
``GET /v1/discover/metrics``. A ``{session_id}`` segment matches the literal
``metrics``, so the funnel counters were unreachable: every request for them
was a session lookup for a session called "metrics", answered 404
"discovery session not found or expired".

THE CLASS. A literal path declared after a path-parameter route with the same
prefix and method. A sweep of every route the tool-generator app mounts
(discovery_routes, agents/integration.py, deployment/routes.py and service.py)
found this pair and no other.

WHY A SUBPROCESS. ``discovery_routes`` imports ``agents.discoverer`` and
``utils.*`` from the tool_generator directory, and in the CI invocation that
runs this folder the names ``agents`` and ``utils`` are already bound to
``src/agents`` and ``src/utils`` (see the header of conftest.py, and the
``test_discovery_phase_0a.py`` row in tests/DORMANT_TESTS_TO_FIX.md for what a
same-process import of this router does there). A fresh interpreter with the
tool_generator directory first on sys.path imports it exactly as the service
does, and leaves this process's ``sys.modules`` alone.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

_TOOLGEN = Path(__file__).resolve().parents[1]

_PROBE = """
import json, logging, sys
sys.path.insert(0, sys.argv[1])
logging.disable(logging.CRITICAL)
from fastapi import FastAPI
from fastapi.testclient import TestClient
from utils.session_store import InMemorySessionStore, _reset_store_for_tests
from discovery_routes import router

_reset_store_for_tests(InMemorySessionStore())
app = FastAPI()
app.include_router(router)
client = TestClient(app)
out = {}
for path in sys.argv[2:]:
    r = client.get(path)
    out[path] = [r.status_code, r.json()]
print("PROBE-RESULT " + json.dumps(out))
"""


def _get(*paths: str) -> dict:
    env = dict(os.environ)
    env["OTEL_SDK_DISABLED"] = "true"
    env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE, str(_TOOLGEN), *paths],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    lines = [l for l in proc.stdout.splitlines() if l.startswith("PROBE-RESULT ")]
    assert proc.returncode == 0 and lines, proc.stdout[-2000:] + proc.stderr[-4000:]
    return {k: tuple(v) for k, v in json.loads(lines[-1][len("PROBE-RESULT "):]).items()}


def test_metrics_reaches_the_metrics_handler_not_the_session_lookup():
    out = _get("/v1/discover/metrics", "/v1/discover/no-such-session")

    status, body = out["/v1/discover/metrics"]
    assert status == 200, body
    assert set(body) == {"created", "confirmed", "generated", "deleted", "abandoned"}, body

    # Control: the session route still answers for a real id, so the 404 the
    # metrics path used to get is the session lookup's, not a missing route's.
    status, body = out["/v1/discover/no-such-session"]
    assert status == 404
    assert body["detail"] == "discovery session not found or expired"
