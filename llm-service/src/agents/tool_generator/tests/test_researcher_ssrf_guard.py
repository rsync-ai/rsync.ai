"""SSRF regression for ResearcherAgent._fetch_documentation.

The agentic-pipeline researcher fetches a user-supplied ``docs_url``
server-side (orchestrator.py -> ResearcherAgent.execute(docs_url=...) ->
_fetch_documentation). It must NOT be steerable at an internal / cloud-metadata
address, directly or via a public URL that 30x-redirects to one — the same
guarantee the discoverer's ``_ssrf_guarded_get`` provides for the spec-fetch
path. This is the counterpart test for that sibling caller.
"""
from __future__ import annotations

import sys
import os

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

try:  # dual-convention import (rootdir=tool_generator vs rootdir=src)
    from agents.researcher import ResearcherAgent
except ModuleNotFoundError:  # rootdir=src (CI full lane)
    from agents.tool_generator.agents.researcher import ResearcherAgent

# This suite exercises the SSRF guard itself, so opt out of the autouse
# ``_is_public_host -> True`` bypass in tests/conftest.py (same as
# test_discoverer_ssrf_guard.py).
pytestmark = pytest.mark.real_ssrf


class _FakeResp:
    def __init__(self, status_code=200, text="DOC BODY", location=None):
        self.status_code = status_code
        self.text = text
        self.headers = {"location": location} if location else {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _RecordingClient:
    """Stand-in for requests.Session that records every URL it is asked to GET
    and replays a scripted sequence of responses."""

    def __init__(self, responses=None):
        self.calls = []
        self._responses = list(responses or [_FakeResp()])

    def get(self, url, timeout=None, allow_redirects=None):
        self.calls.append({"url": url, "allow_redirects": allow_redirects})
        return self._responses.pop(0) if self._responses else _FakeResp()


def _agent(client):
    """Build a ResearcherAgent without running its heavy __init__."""
    a = ResearcherAgent.__new__(ResearcherAgent)
    a._http_client = client
    a.log = lambda *args, **kwargs: None
    return a


INTERNAL_URLS = [
    "http://169.254.169.254/latest/meta-data/",   # AWS metadata (link-local)
    "http://localhost:8080/docs",
    "http://127.0.0.1/openapi.json",
    "http://10.0.0.5/docs",
    "http://192.168.1.10/docs",
    "http://[::1]/docs",
]


@pytest.mark.parametrize("url", INTERNAL_URLS)
def test_internal_host_blocked_before_any_request(url):
    client = _RecordingClient()
    agent = _agent(client)
    assert agent._fetch_documentation(url) is None
    # The guard must fire BEFORE the transport is touched.
    assert client.calls == [], f"transport was hit for internal host: {client.calls}"


def test_redirect_to_internal_is_blocked():
    # First hop is a public literal IP (no DNS needed); it 302-redirects to the
    # AWS metadata endpoint. The per-hop re-validation must reject hop 2.
    client = _RecordingClient([
        _FakeResp(status_code=302, location="http://169.254.169.254/latest/meta-data/"),
    ])
    agent = _agent(client)
    assert agent._fetch_documentation("http://93.184.216.34/redirect") is None
    # Only the first (public) hop was fetched; the internal redirect target was NOT.
    assert [c["url"] for c in client.calls] == ["http://93.184.216.34/redirect"]
    # And redirect-follow was disabled on the request.
    assert client.calls[0]["allow_redirects"] is False


def test_public_url_is_fetched():
    client = _RecordingClient([_FakeResp(status_code=200, text="OPENAPI DOC")])
    agent = _agent(client)
    out = agent._fetch_documentation("http://93.184.216.34/openapi.json")
    assert out == "OPENAPI DOC"
    assert len(client.calls) == 1


def test_redirect_budget_exhausted_returns_none():
    # A public host that keeps redirecting to itself past the budget -> None,
    # never an infinite loop.
    loop = [
        _FakeResp(status_code=302, location="http://93.184.216.34/a")
        for _ in range(10)
    ]
    client = _RecordingClient(loop)
    agent = _agent(client)
    assert agent._fetch_documentation("http://93.184.216.34/a") is None
    # initial + 3 redirect hops = 4 requests, then budget exhausted.
    assert len(client.calls) == 4
