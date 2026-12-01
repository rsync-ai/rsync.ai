"""A tool-generator route that fails answers with fixed text, never the exception.

THE BUG (KI-TOOL-GENERATOR-ROUTES-ECHO-EXCEPTIONS). The connector-delete and
OAuth routes in service.py answered 500 with ``f"...: {e}"``, and
``POST /v1/discover`` answered 400 with ``str(e)`` for ANY ValueError raised
under ``start_discovery`` -- a spec parse or a model validation deep in the
discoverer, not only its own "api_name is required". An OAuth registry or token
store error can name a host, a client id or a token path, and the caller shows
the answer to the user. The exception now goes to the tool-generator log only
(``logger.exception``), the same shape as the llm-service gateway's
"The LLM call failed. See the llm-service log."

KEPT ON PURPOSE. The two "OAuth provider '<id>' is disabled. Missing
environment variable: <NAME>" 400s, and discovery's "api_name is required":
each is a message the code wrote for the caller. The controls below pin them.

Each failing case raises an exception carrying a host, an email and a password
and checks the answer holds none of them, and that the exception reached the
log (its case tag is in the service output), so the error is moved, not lost.

WHY A SUBPROCESS. service.py and discovery_routes.py bind ``agents`` and
``utils`` to the tool_generator directory, and in the CI invocation that runs
this folder those names already belong to ``src/agents`` and ``src/utils`` (see
conftest.py's header). A fresh interpreter imports the service the way its
container does (``python -m src.agents.tool_generator.service``) and leaves this
process's ``sys.modules`` alone. One subprocess runs every case.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HOST = "db.internal.acme.io:5432"
EMAIL = "alice@example.com"
PASSWORD = "hunter2-canary"
CANARIES = (HOST, EMAIL, PASSWORD)
MESSAGE = f"could not connect to {HOST} as {EMAIL} with password {PASSWORD}"

_LLM_SERVICE = Path(__file__).resolve().parents[4]

_PROBE = r'''
import json, sys
from pathlib import Path

MESSAGE = sys.argv[1]

import src.agents.tool_generator.service as service
import discovery_routes
import oauth.oauth_registry as registry
import oauth.token_manager as token_manager
from fastapi.testclient import TestClient

client = TestClient(service.app, raise_server_exceptions=False)
results = {}


def tag(name):
    return f"{MESSAGE} [probe-case-{name}]"


def raiser(exc_type, text):
    def boom(*_a, **_k):
        raise exc_type(text)
    return boom


def run(name, patches, method, path, body=None):
    saved = [(obj, attr, getattr(obj, attr)) for obj, attr, _ in patches]
    for obj, attr, value in patches:
        setattr(obj, attr, value)
    try:
        r = client.request(method, path, json=body)
        results[name] = [r.status_code, r.text]
    finally:
        for obj, attr, value in saved:
            setattr(obj, attr, value)


AUTHORIZE = {"provider": "probe", "redirect_uri": "https://example.com/cb", "state": "s"}
EXCHANGE = {"provider": "probe", "code": "c", "redirect_uri": "https://example.com/cb", "connection_id": "c1"}
MISSING = "Missing environment variable: PROBE_CLIENT_ID"

run("delete_connector", [
    (service, "_resolve_connector_dir", lambda *_a, **_k: (Path("/nonexistent/probe-conn"), "probe-conn", {})),
    (service, "_is_protected_core_connector", lambda *_a: False),
    (service, "teardown_name_patterns", raiser(RuntimeError, tag("delete_connector"))),
], "DELETE", "/v1/connectors/probe-conn")
run("list_oauth_providers", [
    (registry, "list_oauth_providers", raiser(RuntimeError, tag("list_oauth_providers"))),
], "GET", "/v1/oauth/providers")
run("oauth_authorize_url", [
    (registry, "get_oauth_url", raiser(RuntimeError, tag("oauth_authorize_url"))),
], "POST", "/v1/oauth/authorize_url", AUTHORIZE)
run("oauth_authorize_url_missing_env", [
    (registry, "get_oauth_url", raiser(RuntimeError, MISSING)),
], "POST", "/v1/oauth/authorize_url", AUTHORIZE)
run("oauth_exchange", [
    (registry, "get_oauth_provider", raiser(RuntimeError, tag("oauth_exchange"))),
], "POST", "/v1/oauth/exchange", EXCHANGE)
run("oauth_exchange_missing_env", [
    (registry, "get_oauth_provider", raiser(RuntimeError, MISSING)),
], "POST", "/v1/oauth/exchange", EXCHANGE)
run("list_oauth_connections", [
    (token_manager, "TokenManager", raiser(RuntimeError, tag("list_oauth_connections"))),
], "GET", "/v1/oauth/connections")
run("delete_oauth_connection", [
    (token_manager, "TokenManager", raiser(RuntimeError, tag("delete_oauth_connection"))),
], "DELETE", "/v1/oauth/connections/c1")
run("discover", [
    (discovery_routes, "start_discovery", raiser(ValueError, tag("discover"))),
], "POST", "/v1/discover", {"api_name": "acme"})
run("discover_api_name_required", [], "POST", "/v1/discover", {"api_name": "   "})

print("PROBE-RESULT " + json.dumps(results), flush=True)
'''

# (case, status, the fixed detail it must answer with)
FAILURES = [
    ("delete_connector", 500, "Failed to delete connector. See the tool-generator log."),
    ("list_oauth_providers", 500, "Failed to list OAuth providers. See the tool-generator log."),
    ("oauth_authorize_url", 500, "Failed to build authorize URL. See the tool-generator log."),
    ("oauth_exchange", 500, "Failed to exchange OAuth code. See the tool-generator log."),
    ("list_oauth_connections", 500, "Failed to list OAuth connections. See the tool-generator log."),
    ("delete_oauth_connection", 500, "Failed to delete OAuth connection. See the tool-generator log."),
    ("discover", 400, "Discovery could not start from these inputs. See the tool-generator log."),
]


@pytest.fixture(scope="module")
def probe():
    env = dict(os.environ)
    env.pop("INTERNAL_SERVICE_SECRET", None)
    env["ENVIRONMENT"] = "development"
    env["OTEL_SDK_DISABLED"] = "true"
    env["PYTHONPATH"] = os.pathsep.join([str(_LLM_SERVICE), *(p for p in sys.path if p)])
    proc = subprocess.run(
        [sys.executable, "-u", "-c", _PROBE, MESSAGE],
        cwd=str(_LLM_SERVICE),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
        timeout=180,
    )
    lines = [l for l in proc.stdout.splitlines() if l.startswith("PROBE-RESULT ")]
    assert proc.returncode == 0 and lines, proc.stdout[-6000:]
    results = {k: tuple(v) for k, v in json.loads(lines[-1][len("PROBE-RESULT "):]).items()}
    log = proc.stdout.replace(lines[-1], "")
    return results, log


def test_control_the_exception_carries_every_canary():
    assert all(c in MESSAGE for c in CANARIES)


@pytest.mark.parametrize("case,status,detail", FAILURES, ids=[c for c, _, _ in FAILURES])
def test_a_failed_route_answers_fixed_text_and_logs_the_error(probe, case, status, detail):
    results, log = probe
    got_status, text = results[case]
    assert got_status == status, text
    assert json.loads(text)["detail"] == detail
    assert not [c for c in CANARIES if c in text], text
    # The error is moved to the log, not dropped.
    assert f"[probe-case-{case}]" in log, f"{case}: the exception never reached the tool-generator log"


@pytest.mark.parametrize("case", ["oauth_authorize_url_missing_env", "oauth_exchange_missing_env"])
def test_the_missing_env_var_400_is_kept(probe, case):
    results, _ = probe
    status, text = results[case]
    assert status == 400, text
    assert json.loads(text)["detail"] == (
        "OAuth provider 'probe' is disabled. Missing environment variable: PROBE_CLIENT_ID"
    )


def test_discovery_still_says_api_name_is_required(probe):
    results, _ = probe
    status, text = results["discover_api_name_required"]
    assert status == 400, text
    assert json.loads(text)["detail"] == "api_name is required"
