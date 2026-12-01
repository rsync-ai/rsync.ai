"""A spec too large to read is refused readably, on every path (generator-trust P4b).

THE BUG. Each fetch capped a spec at 2 MB by returning None. None means "no spec
here", so discovery moved on to the next candidate and in the end generated from
the docs: a connector with fewer endpoints and guessed auth, and a run that read
as a success. A pasted spec over tool-generator's request cap got a bare
``{"error": "request_too_large"}``.

THE CLASS. A refusal swallowed on its way to the user. ``SpecRefusedError``
(``src/utils/spec_limits.py``) is raised where the spec is read and has to cross
every ``except Exception`` between there and the route. Pinned here, one hop
each:

* the request ceiling in ``service.safety_middleware`` (spec routes only);
* ``_try_spec_first`` -> HTTPException with the status and the message;
* ``_rest_probe``: inline spec, direct spec URL, and discovery (``except
  Exception`` must re-raise it, and must not move on to discovery);
* ``OpenAPIDiscoverer._fetch_url``: raised once, not retried — and size only,
  the memory check made by ``discover`` where the spec is parsed;
* ``_fetch_html`` and ``_probe_pipeline``, for a docs URL that is itself the
  spec (``…/api.github.com.json``): refused, where it was skipped as a page and
  the user got "missing: operations" (found on prod, 2026-10-06);
* ``introspect``, the live GraphQL introspection: its answer read with the same
  cap and memory check (it was read whole by ``resp.json()``), refused at once
  rather than retried with the minimal query, and carried out of
  ``build_contract_from_spec`` and ``_probe_pipeline``;
* ``start_discovery`` and ``POST /v1/discover`` end to end, offline.

Since the JSON limit (30 MB, YAML stays 5 MB): a JSON spec over 5 MB reaches
the parser, and the parse runs in a worker thread (``spec_limits.parse_spec``).

The fetch inside ``_ssrf_guarded_get`` is pinned in test_discoverer_ssrf_guard.py,
the module itself in llm-service/tests/test_spec_limits.py.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import types
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from agents.tool_generator.agents import discoverer as disc
from agents.tool_generator.agents.integration import GenerateRequestV1, _try_spec_first
from agents.tool_generator.schemas.contract import GenerationContract
from agents.tool_generator.utils import openapi_discovery
from agents.tool_generator.utils.openapi_discovery import OpenAPIDiscoverer, OpenAPIDiscoveryResult
from src.utils import spec_limits
from src.utils.spec_limits import (
    ANY_SPEC_MAX_BYTES,
    JSON_SPEC_MAX_BYTES,
    SPEC_MAX_BYTES,
    SpecMemoryError,
    SpecTooLargeError,
    SpecUnreadableError,
    too_large_message,
)

_BCFS = "agents.tool_generator.agents.discoverer.build_contract_from_spec"
_SPEC_URL = "https://api.example.com/openapi.json"


@pytest.fixture(autouse=True)
def _no_cgroup(monkeypatch, tmp_path):
    """No memory limit unless a test sets one, whatever host runs the suite."""
    monkeypatch.setattr(spec_limits, "_CGROUP_ROOT", str(tmp_path / "no-cgroup"))


def _tight_cgroup(monkeypatch, tmp_path):
    """A 1,000 MB limit with 10 MB free."""
    root = tmp_path / "cgroup"
    root.mkdir()
    (root / "memory.max").write_text("1000000000\n")
    (root / "memory.current").write_text("990000000\n")
    (root / "memory.stat").write_text("inactive_file 0\n")
    monkeypatch.setattr(spec_limits, "_CGROUP_ROOT", str(root))


# --------------------------------------------------------------------------- #
# The request ceiling (service.safety_middleware)
# --------------------------------------------------------------------------- #


def _import_toolgen_service():
    # Same fallback as test_delete_connector_removes_its_containers.py.
    try:  # pragma: no cover - env-dependent
        import src.utils.telemetry  # noqa: F401
    except Exception:  # pragma: no cover
        def _noop(*args, **kwargs):
            return None

        stub = types.ModuleType("src.utils.telemetry")
        for name in (
            "init_tracer", "instrument_fastapi", "instrument_requests", "setup_logging",
            "bind_log_context", "reset_log_context", "ids_from_carrier",
        ):
            setattr(stub, name, _noop)
        sys.modules["src.utils.telemetry"] = stub
    from agents.tool_generator import service as toolgen_service

    return toolgen_service


@pytest.fixture(scope="module")
def toolgen():
    svc = _import_toolgen_service()
    return svc, TestClient(svc.app)


_SPEC_CEILING = 2 * ANY_SPEC_MAX_BYTES + 64 * 1024


@pytest.mark.parametrize("path", ["/v1/generate", "/v1/discover", "/api/v1/tool-generator/v1/generate"])
def test_a_spec_route_over_the_ceiling_is_told_the_limit(toolgen, path):
    _, client = toolgen
    res = client.post(path, content=b"x" * (_SPEC_CEILING + 1), headers={"content-type": "application/json"})
    assert res.status_code == 413, res.text
    body = res.json()
    # `error` for the gateway's normalizeFailure and generateError, `detail`
    # for the frontend's call(): one message in every field a reader reads.
    assert body["error"] == body["detail"] == too_large_message(None)
    assert body["code"] == "spec_too_large"


def test_a_body_with_no_declared_length_is_measured_after_reading(toolgen):
    _, client = toolgen
    chunks = iter([b"x" * (_SPEC_CEILING + 1)])  # sent chunked: no Content-Length
    res = client.post("/v1/generate", content=chunks, headers={"content-type": "application/json"})
    assert res.status_code == 413, res.text
    assert res.json()["detail"] == too_large_message(None)


def test_a_thirty_megabyte_json_spec_fits_under_the_ceiling_even_json_escaped(toolgen):
    """The ceiling is on the request, the limit on the spec inside it: a spec at
    the JSON limit must reach the route, quotes and newlines escaped. A route
    that does not exist answers, so nothing is generated."""
    _, client = toolgen
    spec = ('{"a": "b"}\n' * (JSON_SPEC_MAX_BYTES // 11 + 1))[:JSON_SPEC_MAX_BYTES]
    payload = json.dumps({"api_name": "x", "openapi_spec": spec}).encode()
    assert len(payload) > JSON_SPEC_MAX_BYTES * 1.4
    res = client.post("/no-such-route/v1/generate", content=payload, headers={"content-type": "application/json"})
    assert res.status_code == 404, res.text


def test_every_other_route_keeps_the_small_ceiling_and_its_terse_body(toolgen):
    svc, client = toolgen
    res = client.post("/v1/deploy", content=b"x" * (svc.TG_MAX_REQUEST_BYTES + 1))
    assert res.status_code == 413
    assert res.json() == {"error": "request_too_large"}


# --------------------------------------------------------------------------- #
# _try_spec_first -> the /v1/generate response
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [SpecTooLargeError(too_large_message(6_200_000, source_url=_SPEC_URL)), SpecMemoryError("no room")],
    ids=["too_large_413", "memory_503"],
)
async def test_spec_first_turns_a_refusal_into_the_http_error(exc):
    req = GenerateRequestV1(api_name="big", openapi_spec_url=_SPEC_URL)
    with patch(_BCFS, new=AsyncMock(side_effect=exc)):
        with pytest.raises(HTTPException) as err:
            await _try_spec_first(request=req, canonical_id="big")
    assert err.value.status_code == exc.status_code
    assert err.value.detail == exc.message


@pytest.mark.asyncio
async def test_control_any_other_failure_still_falls_through(monkeypatch):
    req = GenerateRequestV1(api_name="big", openapi_spec_url=_SPEC_URL)
    with patch(_BCFS, new=AsyncMock(side_effect=RuntimeError("parse blew up"))):
        assert await _try_spec_first(request=req, canonical_id="big") is None


# --------------------------------------------------------------------------- #
# _rest_probe — inline, direct URL, discovery
# --------------------------------------------------------------------------- #


def _contract():
    return GenerationContract(session_id="s-1", api_name="big")


@pytest.fixture
def no_discovery(monkeypatch):
    found = AsyncMock(side_effect=AssertionError("fell through to discovery"))
    monkeypatch.setattr(disc, "discover_openapi_spec", found)
    return found


@pytest.mark.asyncio
async def test_an_inline_spec_over_the_limit_is_refused_before_parsing(monkeypatch, no_discovery):
    monkeypatch.setattr(disc, "parse_openapi_spec", lambda *_: pytest.fail("parsed an oversize spec"))
    with pytest.raises(SpecTooLargeError) as err:
        await disc._rest_probe(_contract(), None, None, inline_spec="a" * (SPEC_MAX_BYTES + 1))
    assert err.value.message.startswith("The API spec is 5,000,001 bytes")
    no_discovery.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_inline_spec_whose_parse_will_not_fit_is_refused(monkeypatch, tmp_path, no_discovery):
    _tight_cgroup(monkeypatch, tmp_path)
    monkeypatch.setattr(disc, "parse_openapi_spec", lambda *_: pytest.fail("parsed without the memory"))
    with pytest.raises(SpecMemoryError):
        await disc._rest_probe(_contract(), None, None, inline_spec="openapi: 3.0.0\n" + "#" * 1_000_000)
    no_discovery.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_inline_json_spec_over_the_yaml_limit_is_parsed_off_the_event_loop(monkeypatch):
    seen = []

    def parse(text):
        seen.append((len(text), threading.current_thread() is threading.main_thread()))
        return OpenAPIDiscoveryResult(success=False)

    monkeypatch.setattr(disc, "parse_openapi_spec", parse)
    monkeypatch.setattr(disc, "discover_openapi_spec", AsyncMock(return_value=OpenAPIDiscoveryResult(success=False)))
    spec = '{"openapi": "3.0.0", "x": "' + "a" * 6_000_000 + '"}'
    # The stub parse fails, and a pasted spec that does not parse is refused.
    with pytest.raises(SpecUnreadableError):
        await disc._rest_probe(_contract(), None, None, inline_spec=spec)
    assert seen == [(len(spec), False)]


@pytest.mark.asyncio
async def test_a_direct_spec_url_whose_parse_will_not_fit_is_refused(monkeypatch, tmp_path, no_discovery):
    _tight_cgroup(monkeypatch, tmp_path)
    monkeypatch.setattr(disc, "_fetch_spec_body", AsyncMock(return_value="openapi: 3.0.0\n" + "#" * 1_000_000))
    monkeypatch.setattr(disc, "parse_openapi_spec", lambda *_: pytest.fail("parsed without the memory"))
    with pytest.raises(SpecMemoryError):
        await disc._rest_probe(_contract(), _SPEC_URL, None)
    no_discovery.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_direct_spec_url_refused_does_not_fall_through_to_discovery(monkeypatch, no_discovery):
    refusal = SpecTooLargeError(too_large_message(None, source_url=_SPEC_URL))
    monkeypatch.setattr(disc, "_fetch_spec_body", AsyncMock(side_effect=refusal))
    with pytest.raises(SpecTooLargeError) as err:
        await disc._rest_probe(_contract(), _SPEC_URL, None)
    assert err.value is refusal
    no_discovery.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_refusal_inside_discovery_is_not_swallowed(monkeypatch):
    refusal = SpecTooLargeError(too_large_message(None, source_url=_SPEC_URL))
    monkeypatch.setattr(disc, "discover_openapi_spec", AsyncMock(side_effect=refusal))
    with pytest.raises(SpecTooLargeError):
        await disc._rest_probe(_contract(), "https://api.example.com/docs", "<html></html>")


@pytest.mark.asyncio
async def test_control_any_other_discovery_failure_is_still_best_effort(monkeypatch):
    monkeypatch.setattr(disc, "discover_openapi_spec", AsyncMock(side_effect=RuntimeError("dns")))
    contract = _contract()
    await disc._rest_probe(contract, "https://api.example.com/docs", "<html></html>")
    assert "openapi_discovery" not in contract.metadata


@pytest.mark.asyncio
async def test_start_discovery_carries_the_refusal_out(no_discovery):
    with pytest.raises(SpecTooLargeError):
        await disc.start_discovery(api_name="big", openapi_spec="a" * (SPEC_MAX_BYTES + 1))


@pytest.mark.asyncio
async def test_an_inline_graphql_schema_over_the_limit_is_refused():
    with pytest.raises(SpecTooLargeError) as err:
        await disc.start_discovery(api_name="big", graphql_schema="{" + " " * JSON_SPEC_MAX_BYTES + "}")
    assert err.value.message == too_large_message(JSON_SPEC_MAX_BYTES + 2, is_json=True)


@pytest.mark.asyncio
async def test_an_inline_graphql_schema_is_parsed_off_the_event_loop(monkeypatch):
    seen = []

    def parse(text):
        seen.append(threading.current_thread() is threading.main_thread())
        raise ValueError("not an introspection result")

    monkeypatch.setattr(disc, "_parse_graphql_schema", parse)
    await disc.start_discovery(api_name="small", graphql_schema='{"data": {"__schema": {}}}')
    assert seen == [False]


# --------------------------------------------------------------------------- #
# OpenAPIDiscoverer._fetch_url — well-known paths and mined links
# --------------------------------------------------------------------------- #


class _StreamedResp:
    is_redirect = False
    charset_encoding = "utf-8"

    def __init__(self, status_code, body=b"", headers=None):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}

    async def aiter_bytes(self):
        for i in range(0, len(self._body), 64 * 1024):
            yield self._body[i:i + 64 * 1024]


class _CountingClient:
    def __init__(self, resp):
        self._resp = resp
        self.calls = 0

    def stream(self, method, url, **kw):
        self.calls += 1
        resp = self._resp

        class _Ctx:
            async def __aenter__(self):
                return resp

            async def __aexit__(self, *a):
                return False

        return _Ctx()


def _discoverer_serving(resp):
    d = OpenAPIDiscoverer(max_retries=2)
    d._http_client = _CountingClient(resp)
    return d


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body, declared, is_json",
    [(b"openapi: 3.0.0\n", SPEC_MAX_BYTES + 1, False), (b"{}", JSON_SPEC_MAX_BYTES + 1, None)],
    ids=["yaml", "any"],
)
async def test_fetch_url_refuses_an_oversize_spec_once_without_retrying(body, declared, is_json):
    d = _discoverer_serving(_StreamedResp(200, body, {"content-length": str(declared)}))
    with pytest.raises(SpecTooLargeError) as err:
        await d._fetch_url(_SPEC_URL)
    assert err.value.message == too_large_message(declared, source_url=_SPEC_URL, is_json=is_json)
    assert d._http_client.calls == 1


@pytest.mark.asyncio
async def test_a_fetched_spec_whose_parse_will_not_fit_is_refused_at_the_parse(monkeypatch, tmp_path):
    """The fetch checks size only; discover() checks the memory where it parses."""
    _tight_cgroup(monkeypatch, tmp_path)
    monkeypatch.setattr(openapi_discovery, "validate_url", lambda *a, **k: types.SimpleNamespace(valid=True))
    monkeypatch.setattr(openapi_discovery, "parse_openapi_spec", lambda *_: pytest.fail("parsed without the memory"))
    spec = b"openapi: 3.0.0\n" + b"#" * 1_000_000
    d = _discoverer_serving(_StreamedResp(200, spec))
    assert await d._fetch_url(_SPEC_URL) == spec.decode()
    with pytest.raises(SpecMemoryError):
        await d.discover("big", metadata_spec_url=_SPEC_URL)
    assert d._http_client.calls == 2


@pytest.mark.asyncio
async def test_fetch_url_returns_a_spec_within_the_limit():
    d = _discoverer_serving(_StreamedResp(200, b'{"openapi": "3.0.0"}'))
    assert await d._fetch_url(_SPEC_URL) == '{"openapi": "3.0.0"}'


@pytest.mark.asyncio
async def test_control_fetch_url_still_retries_and_gives_up_on_other_errors():
    class _Broken(_CountingClient):
        def stream(self, method, url, **kw):
            self.calls += 1
            raise RuntimeError("connection reset")

    d = OpenAPIDiscoverer(max_retries=2)
    d._http_client = _Broken(None)
    assert await d._fetch_url(_SPEC_URL) is None
    assert d._http_client.calls == 3


# --------------------------------------------------------------------------- #
# A docs URL that is itself the spec — _fetch_html and _probe_pipeline
# --------------------------------------------------------------------------- #

# A literal public IP passes the SSRF host check without DNS. The file name does
# not match the protocol detector's ``openapi.json`` pattern — like GitHub's
# ``api.github.com.json``, the URL the bug was found with.
_DOCS_SPEC_URL = "https://93.184.216.34/descriptions/api.github.com.json"


def _httpx_serving(resp):
    client = _CountingClient(resp)

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return client

        async def __aexit__(self, *a):
            return False

    serving = lambda: type("H", (), {"AsyncClient": _Client})  # noqa: E731
    serving.client = client
    return serving


def _oversize_json():
    return _StreamedResp(
        200, b"{}", {"content-type": "application/json", "content-length": str(ANY_SPEC_MAX_BYTES + 1)}
    )


@pytest.mark.asyncio
async def test_a_docs_url_that_is_the_spec_is_refused_not_skipped(monkeypatch):
    monkeypatch.setattr(disc, "_httpx", _httpx_serving(_oversize_json()))
    with pytest.raises(SpecTooLargeError) as err:
        await disc._fetch_html(_DOCS_SPEC_URL)
    assert err.value.message == too_large_message(ANY_SPEC_MAX_BYTES + 1, source_url=_DOCS_SPEC_URL)


@pytest.mark.asyncio
async def test_control_an_oversize_docs_page_is_still_skipped(monkeypatch):
    monkeypatch.setattr(disc, "_httpx", _httpx_serving(_oversize_json()))
    assert await disc._fetch_html("https://93.184.216.34/docs") is None


@pytest.mark.asyncio
async def test_the_probe_carries_the_refusal_out_though_no_protocol_was_found(monkeypatch):
    monkeypatch.setattr(disc, "_httpx", _httpx_serving(_oversize_json()))
    contract = disc.empty_contract(session_id="s-1", api_name="big")
    with pytest.raises(SpecTooLargeError):
        await disc._probe_pipeline(contract, _DOCS_SPEC_URL, None, False)
    assert not contract.get(disc.Dimension.PROTOCOL).is_present


# --------------------------------------------------------------------------- #
# GraphQL live introspection — the schema is read from the endpoint's answer
# --------------------------------------------------------------------------- #

_GQL_URL = "https://93.184.216.34/graphql"
_GQL_SCHEMA = {"data": {"__schema": {
    "queryType": {"name": "Query"}, "mutationType": None,
    "types": [{"kind": "OBJECT", "name": "Query", "fields": [
        {"name": "hello", "args": [], "type": {"kind": "SCALAR", "name": "String", "ofType": None}},
    ]}],
}}}


def _introspection_serving(monkeypatch, resp):
    """Answer every introspection POST with ``resp``; returns the counting client."""
    serving = _httpx_serving(resp)
    monkeypatch.setattr(sys.modules[disc.introspect.__module__], "_httpx", serving)
    return serving.client


@pytest.mark.asyncio
async def test_a_live_introspection_over_the_limit_is_refused_not_retried(monkeypatch):
    client = _introspection_serving(monkeypatch, _oversize_json())
    with pytest.raises(SpecTooLargeError) as err:
        await disc.introspect(_GQL_URL)
    assert err.value.message == too_large_message(ANY_SPEC_MAX_BYTES + 1, source_url=_GQL_URL)
    # Refused once: the minimal query is the fallback for a schema the server
    # will not give, not for one too large to read.
    assert client.calls == 1


@pytest.mark.asyncio
async def test_a_live_introspection_whose_parse_will_not_fit_is_refused(monkeypatch, tmp_path):
    _tight_cgroup(monkeypatch, tmp_path)
    body = json.dumps({"data": {"__schema": {"pad": "x" * 1_000_000}}}).encode()
    _introspection_serving(monkeypatch, _StreamedResp(200, body))
    with pytest.raises(SpecMemoryError):
        await disc.introspect(_GQL_URL)


@pytest.mark.asyncio
async def test_control_a_live_introspection_within_the_limit_is_read(monkeypatch):
    _introspection_serving(monkeypatch, _StreamedResp(200, json.dumps(_GQL_SCHEMA).encode()))
    probe = await disc.introspect(_GQL_URL)
    assert probe.success and not probe.fallback_used
    assert probe.result.total_operations == 1
    assert probe.raw == _GQL_SCHEMA


@pytest.mark.asyncio
async def test_spec_first_carries_the_introspection_refusal_out(monkeypatch):
    _introspection_serving(monkeypatch, _oversize_json())
    with pytest.raises(SpecTooLargeError):
        await disc.build_contract_from_spec("big", graphql_endpoint=_GQL_URL)


@pytest.mark.asyncio
async def test_the_probe_carries_the_introspection_refusal_out(monkeypatch):
    monkeypatch.setattr(disc, "_httpx", _httpx_serving(_StreamedResp(404)))
    _introspection_serving(monkeypatch, _oversize_json())
    contract = disc.empty_contract(session_id="s-1", api_name="big")
    with pytest.raises(SpecTooLargeError):
        await disc._probe_pipeline(contract, _GQL_URL, "graphql", True)


# --------------------------------------------------------------------------- #
# POST /v1/discover, end to end and offline
# --------------------------------------------------------------------------- #

# A subprocess for the same reason as test_discovery_metrics_route_order.py:
# discovery_routes imports ``agents.*``/``utils.*`` from the tool_generator
# directory, names this process has bound to src/agents and src/utils.
_TOOLGEN = Path(__file__).resolve().parents[1]

_PROBE = """
import json, logging, sys
sys.path.insert(0, sys.argv[1])
logging.disable(logging.CRITICAL)
from fastapi import FastAPI
from fastapi.testclient import TestClient
from src.utils import spec_limits
from utils.session_store import InMemorySessionStore, _reset_store_for_tests
from discovery_routes import router

from agents import discoverer

spec_limits._CGROUP_ROOT = "/nonexistent-cgroup"
_reset_store_for_tests(InMemorySessionStore())


class _Resp:
    # Any docs_url fetch is answered with a body declared one byte over the limit.
    status_code = 200
    charset_encoding = "utf-8"
    headers = {"content-length": str(spec_limits.ANY_SPEC_MAX_BYTES + 1)}

    async def aiter_bytes(self):
        yield b"{}"


class _Client:
    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def stream(self, method, url, **k):
        class _Ctx:
            async def __aenter__(self):
                return _Resp()

            async def __aexit__(self, *a):
                return False

        return _Ctx()


discoverer._httpx = lambda: type("H", (), {"AsyncClient": _Client})
# The live GraphQL introspection POSTs through its own module's httpx.
sys.modules[discoverer.introspect.__module__]._httpx = discoverer._httpx
app = FastAPI()
app.include_router(router)
client = TestClient(app)
big = "a" * (spec_limits.SPEC_MAX_BYTES + 1)
out = {}
for name, payload in [
    ("openapi", {"api_name": "big", "openapi_spec": big}),
    ("graphql", {"api_name": "big", "graphql_schema": big}),
    ("docs_url", {"api_name": "big", "docs_url": sys.argv[2]}),
    ("graphql_endpoint", {"api_name": "big", "graphql_endpoint": sys.argv[3]}),
    ("control", {"api_name": "small", "openapi_spec": '{"openapi": "3.0.0", "paths": {}}'}),
    ("control_docs_page", {"api_name": "small", "docs_url": "https://93.184.216.34/docs"}),
]:
    r = client.post("/v1/discover", json=payload)
    out[name] = [r.status_code, r.json()]
print("PROBE-RESULT " + json.dumps(out))
"""


def test_discover_route_answers_413_with_the_size_and_the_limit():
    env = dict(os.environ)
    env["OTEL_SDK_DISABLED"] = "true"
    env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE, str(_TOOLGEN), _DOCS_SPEC_URL, _GQL_URL],
        capture_output=True, text=True, env=env, timeout=120,
    )
    lines = [l for l in proc.stdout.splitlines() if l.startswith("PROBE-RESULT ")]
    assert proc.returncode == 0 and lines, proc.stdout[-2000:] + proc.stderr[-4000:]
    out = json.loads(lines[-1][len("PROBE-RESULT "):])

    expected = too_large_message(SPEC_MAX_BYTES + 1, is_json=False)
    for name in ("openapi", "graphql"):
        status, body = out[name]
        assert status == 413, (name, body)
        assert body == {"detail": expected}, (name, body)

    # A docs URL that is itself the spec is refused the same way, not skipped.
    status, body = out["docs_url"]
    assert status == 413, body
    assert body == {"detail": too_large_message(ANY_SPEC_MAX_BYTES + 1, source_url=_DOCS_SPEC_URL)}, body

    # So is a GraphQL schema read live from the endpoint.
    status, body = out["graphql_endpoint"]
    assert status == 413, body
    assert body == {"detail": too_large_message(ANY_SPEC_MAX_BYTES + 1, source_url=_GQL_URL)}, body

    # Controls: a small spec opens a session, so the 413s are the size check's;
    # and a docs PAGE over the limit is still skipped, not refused.
    for name in ("control", "control_docs_page"):
        status, body = out[name]
        assert status == 200, (name, body)
        assert body["session_id"], (name, body)
