"""SSRF guard for the connector-generation discovery / spec-resolution fetch.

The discovery path fetches user-supplied URLs server-side (openapi_spec_url,
docs_url, graphql_endpoint). Without a guard an authenticated user could point
them at internal / cloud-metadata addresses (169.254.169.254, localhost,
RFC1918) — or a public URL that 30x-redirects to one. These tests pin the
``_is_public_host`` gate and the per-hop redirect re-validation in
``_ssrf_guarded_get``.

Offline-safe: every assertion uses literal IPs so ``socket.getaddrinfo`` never
touches the network (numeric resolution). Marked ``real_ssrf`` so the autouse
bypass in conftest.py does NOT replace the guard.

VERSION: 1.0.0
"""
from __future__ import annotations

import pytest

# Use the rootdir=src import convention (``agents.tool_generator.*``) so this
# module does NOT insert tool_generator onto sys.path — doing so would shadow the
# ``agents`` package and break the sibling tests that import
# ``agents.tool_generator.agents.*`` (test_spec_first_graphql_failloud, etc.).
from agents.tool_generator.agents.discoverer import (
    _fetch_html,
    _fetch_spec_body,
    _is_public_host,
    _ssrf_guarded_get,
)

# Run the whole module against the real guard, not the conftest autouse bypass.
pytestmark = pytest.mark.real_ssrf


# Internal / metadata / private targets that MUST be rejected. Literal IPs keep
# resolution offline (numeric getaddrinfo never hits DNS).
INTERNAL_URLS = [
    "http://169.254.169.254/latest/meta-data/",  # cloud metadata (link-local)
    "http://127.0.0.1:8000/openapi.json",         # loopback v4
    "http://10.0.0.5/swagger.json",               # RFC1918
    "http://192.168.1.10/spec.yaml",              # RFC1918
    "http://172.16.0.9/openapi.json",             # RFC1918
]


class _ExplodingClient:
    """httpx-like client that fails the test if a request is ever made."""

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, *a, **k):
        raise AssertionError("SSRF guard failed: a network GET was attempted for a blocked URL")

    def stream(self, *a, **k):
        raise AssertionError("SSRF guard failed: a network GET was attempted for a blocked URL")


class _ExplodingHttpx:
    AsyncClient = _ExplodingClient


_CHUNK = 64 * 1024


class _Resp:
    """A streamed httpx response: the body is only read through aiter_bytes."""

    charset_encoding = "utf-8"

    def __init__(self, status_code, headers=None, body=b""):
        self.status_code = status_code
        self.headers = headers or {}
        self._body = body
        self.bytes_read = 0

    async def aiter_bytes(self):
        for i in range(0, len(self._body), _CHUNK):
            chunk = self._body[i:i + _CHUNK]
            self.bytes_read += len(chunk)
            yield chunk


class _Stream:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *a):
        return False


class _RedirectingClient:
    """First GET (public host) -> 302 to an internal host; a 2nd GET must never run."""

    def __init__(self, *a, **k):
        self.calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def stream(self, method, url, **k):
        self.calls += 1
        if self.calls == 1:
            return _Stream(_Resp(302, {"location": "http://169.254.169.254/latest/meta-data/"}))
        raise AssertionError("SSRF guard followed a redirect to an internal host")


class _RedirectingHttpx:
    AsyncClient = _RedirectingClient


# ---------------------------------------------------------------------------
# _is_public_host — the core gate
# ---------------------------------------------------------------------------


class TestIsPublicHost:
    @pytest.mark.parametrize("url", INTERNAL_URLS + [
        "http://[::1]/openapi.json",  # loopback v6
        "http://0.0.0.0/spec.json",   # unspecified
    ])
    def test_rejects_internal(self, url):
        assert _is_public_host(url) is False

    def test_allows_public_literal_ip(self):
        # 93.184.216.34 (example.com) is a global address; literal IP keeps it offline.
        assert _is_public_host("https://93.184.216.34/openapi.json") is True

    def test_rejects_garbage(self):
        assert _is_public_host("not-a-url") is False
        assert _is_public_host("") is False


# ---------------------------------------------------------------------------
# Fetch helpers reject internal targets BEFORE any network request
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("url", INTERNAL_URLS)
async def test_fetch_spec_body_blocks_internal_before_fetch(url, monkeypatch):
    import agents.tool_generator.agents.discoverer as d

    monkeypatch.setattr(d, "_httpx", lambda: _ExplodingHttpx)
    assert await _fetch_spec_body(url) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("url", INTERNAL_URLS)
async def test_fetch_html_blocks_internal_before_fetch(url, monkeypatch):
    import agents.tool_generator.agents.discoverer as d

    monkeypatch.setattr(d, "_httpx", lambda: _ExplodingHttpx)
    assert await _fetch_html(url) is None


# ---------------------------------------------------------------------------
# Redirect re-validation: a public URL that 30x-bounces to an internal host
# must be blocked at the redirected hop (httpx follow_redirects is OFF).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ssrf_guard_blocks_redirect_to_internal(monkeypatch):
    import agents.tool_generator.agents.discoverer as d

    monkeypatch.setattr(d, "_httpx", lambda: _RedirectingHttpx)
    resp = await _ssrf_guarded_get(
        "https://93.184.216.34/openapi.json",
        timeout=5.0,
        headers={"User-Agent": "test"},
    )
    assert resp is None


# ---------------------------------------------------------------------------
# Size limit: a tiny request can point openapi_spec_url at a huge document,
# bypassing the request-body middleware. The fetch must refuse an oversize body
# while streaming it — before it is held whole, let alone parsed (json/yaml
# amplify it ~8-41x) — and say so, rather than return None and let the
# generator fall back to scraping the docs.
# ---------------------------------------------------------------------------


def _client_serving(resp):
    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url, **k):
            return _Stream(resp)

    return type("H", (), {"AsyncClient": _Client})


@pytest.mark.asyncio
async def test_ssrf_guard_refuses_oversize_by_content_length(monkeypatch):
    import agents.tool_generator.agents.discoverer as d
    from src.utils.spec_limits import ANY_SPEC_MAX_BYTES, SpecTooLargeError

    resp = _Resp(200, {"content-length": str(ANY_SPEC_MAX_BYTES + 1)}, body=b"{}")
    monkeypatch.setattr(d, "_httpx", lambda: _client_serving(resp))
    with pytest.raises(SpecTooLargeError) as err:
        await _ssrf_guarded_get("https://93.184.216.34/openapi.json", timeout=5.0, headers={})
    assert "https://93.184.216.34/openapi.json" in err.value.message
    assert f"{ANY_SPEC_MAX_BYTES + 1:,} bytes" in err.value.message
    assert resp.bytes_read == 0  # refused on the header, before the body


@pytest.mark.asyncio
async def test_ssrf_guard_refuses_a_yaml_length_over_the_yaml_limit_at_the_first_chunk(monkeypatch):
    import agents.tool_generator.agents.discoverer as d
    from src.utils.spec_limits import SPEC_MAX_BYTES, SpecTooLargeError

    body = b"openapi: 3.0.0\n"
    resp = _Resp(200, {"content-length": str(SPEC_MAX_BYTES + 1)}, body=body)
    monkeypatch.setattr(d, "_httpx", lambda: _client_serving(resp))
    with pytest.raises(SpecTooLargeError) as err:
        await _ssrf_guarded_get("https://93.184.216.34/openapi.yaml", timeout=5.0, headers={})
    assert f"{SPEC_MAX_BYTES + 1:,} bytes" in err.value.message
    assert "YAML or XML specs up to" in err.value.message
    assert resp.bytes_read == len(body)


@pytest.mark.asyncio
async def test_fetch_spec_body_refuses_oversize_body_while_streaming(monkeypatch):
    import agents.tool_generator.agents.discoverer as d
    from src.utils.spec_limits import SPEC_MAX_BYTES, SpecTooLargeError

    # No Content-Length, and a body well past the limit.
    resp = _Resp(200, {}, body=b"x" * (SPEC_MAX_BYTES + 20 * _CHUNK))
    monkeypatch.setattr(d, "_httpx", lambda: _client_serving(resp))
    with pytest.raises(SpecTooLargeError) as err:
        await _fetch_spec_body("https://93.184.216.34/openapi.json")
    assert "is larger than 5 MB" in err.value.message
    # Stopped at the first chunk past the limit, not after the whole body.
    assert resp.bytes_read <= SPEC_MAX_BYTES + _CHUNK


@pytest.mark.asyncio
async def test_fetch_html_swallows_an_oversize_page(monkeypatch):
    # Docs mining is best-effort: an oversize HTML page is skipped, not fatal.
    import agents.tool_generator.agents.discoverer as d
    from src.utils.spec_limits import SPEC_MAX_BYTES

    resp = _Resp(200, {"content-type": "text/html"}, body=b"x" * (SPEC_MAX_BYTES + _CHUNK))
    monkeypatch.setattr(d, "_httpx", lambda: _client_serving(resp))
    assert await _fetch_html("https://93.184.216.34/docs") is None


@pytest.mark.asyncio
async def test_ssrf_guard_allows_within_limit(monkeypatch):
    import agents.tool_generator.agents.discoverer as d

    resp = _Resp(200, {"content-length": "2"}, body=b"{}")
    monkeypatch.setattr(d, "_httpx", lambda: _client_serving(resp))
    out = await _fetch_spec_body("https://93.184.216.34/openapi.json")
    assert out == "{}"


# ---------------------------------------------------------------------------
# _probe_pipeline live-introspection branch (SEC-L-03): docs_url is user-supplied
# and POSTed server-side by introspect(). The branch must reject a non-public
# endpoint (169.254.169.254 / localhost / RFC1918) BEFORE probing, mirroring the
# guarded sibling in build_contract_from_spec.
# ---------------------------------------------------------------------------


def _recording_introspect(record):
    async def _stub(endpoint, *a, **k):
        record["endpoint"] = endpoint
        record["calls"] += 1
        return type("P", (), {"success": False, "result": None})()
    return _stub


async def _no_html(url):
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize("docs_url", [
    "http://169.254.169.254/graphql",   # cloud metadata (link-local)
    "http://127.0.0.1:8080/graphql",    # loopback
    "http://10.0.0.5/graphql",          # RFC1918
])
async def test_probe_pipeline_blocks_internal_graphql_endpoint(docs_url, monkeypatch):
    import agents.tool_generator.agents.discoverer as d

    record = {"calls": 0, "endpoint": None}
    monkeypatch.setattr(d, "introspect", _recording_introspect(record))
    # Keep the docs-HTML fetch offline; the SSRF assertion is about introspect().
    monkeypatch.setattr(d, "_fetch_html", _no_html)

    contract = d.empty_contract("s", "acme")
    await d._probe_pipeline(
        contract,
        docs_url=docs_url,
        protocol_hint="graphql",
        enable_live_introspection=True,
    )
    # Guard must block BEFORE the server-side POST.
    assert record["calls"] == 0


@pytest.mark.asyncio
async def test_probe_pipeline_allows_public_graphql_endpoint(monkeypatch):
    import agents.tool_generator.agents.discoverer as d

    record = {"calls": 0, "endpoint": None}
    monkeypatch.setattr(d, "introspect", _recording_introspect(record))
    monkeypatch.setattr(d, "_fetch_html", _no_html)

    contract = d.empty_contract("s", "acme")
    # 93.184.216.34 is a global address; literal IP keeps resolution offline.
    await d._probe_pipeline(
        contract,
        docs_url="https://93.184.216.34/graphql",
        protocol_hint="graphql",
        enable_live_introspection=True,
    )
    # Public endpoint IS probed.
    assert record["calls"] == 1
    assert record["endpoint"] == "https://93.184.216.34/graphql"
