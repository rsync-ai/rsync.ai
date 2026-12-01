"""Pinned-DNS transport — regression tests for the DNS-rebinding / TOCTOU SSRF
fix (SEC-M-05).

Before the fix every guard resolved the host once (``_is_public_host`` → bool),
then handed the raw hostname to a fresh httpx client that did its OWN independent
DNS resolution at connect time. A rebinding resolver could answer the guard with
a public IP (passes) and the connect with 169.254.169.254 / 127.0.0.1 / RFC1918
(SSRF). ``utils.pinned_dns`` closes that gap: it resolves once, rejects any
non-global IP, and pins httpx to the literal validated IP so check-and-connect
are atomic.

These tests simulate the rebind by forcing the pre-check to pass while
``socket.getaddrinfo`` (what the transport re-resolves with) answers with a
private address — the transport must then refuse to connect. All assertions stay
offline: literal IPs resolve numerically and the private case raises before any
socket connect.

Marked ``real_ssrf`` so the autouse ``_is_public_host`` bypass in conftest.py does
NOT mask the guard.

VERSION: 1.0.0
"""
from __future__ import annotations

import socket

import httpx
import pytest

from agents.tool_generator.agents.discoverer import (
    _fetch_spec_body,
    _reachability_probe,
)
from schemas.contract import Dimension, Fact, FactSource, empty_contract
from utils.graphql_introspection import introspect
from utils.pinned_dns import pinned_async_client, resolve_global_ip

# Run against the real guard, not the conftest autouse bypass.
pytestmark = pytest.mark.real_ssrf


def _getaddrinfo_returning(ip: str):
    """A socket.getaddrinfo stand-in that always resolves to ``ip`` (ignores the
    requested host) — models a malicious/rebinding resolver."""

    def _fake(*_a, **_k):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]

    return _fake


# ---------------------------------------------------------------------------
# resolve_global_ip — the single-resolution gate
# ---------------------------------------------------------------------------


class TestResolveGlobalIP:
    @pytest.mark.parametrize("host", [
        "127.0.0.1",         # loopback v4
        "169.254.169.254",   # cloud metadata (link-local)
        "10.0.0.5",          # RFC1918
        "192.168.1.10",      # RFC1918
        "172.16.0.9",        # RFC1918
        "::1",               # loopback v6
        "0.0.0.0",           # unspecified
    ])
    def test_rejects_internal_literal(self, host):
        # Numeric resolution — offline; every resolved IP must be global.
        assert resolve_global_ip(host) is None

    def test_allows_public_literal(self):
        assert resolve_global_ip("93.184.216.34") == "93.184.216.34"

    def test_empty_host(self):
        assert resolve_global_ip("") is None

    def test_public_hostname_via_resolver(self, monkeypatch):
        monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo_returning("93.184.216.34"))
        assert resolve_global_ip("api.example.com") == "93.184.216.34"

    def test_rebind_to_private_returns_none(self, monkeypatch):
        monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo_returning("169.254.169.254"))
        assert resolve_global_ip("rebind.example.test") is None


# ---------------------------------------------------------------------------
# The pinned transport refuses to connect when the host resolves to a private
# address — even though the URL host looks like an ordinary public hostname.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("private_ip", ["169.254.169.254", "127.0.0.1", "10.0.0.5"])
async def test_transport_raises_connecterror_on_rebind(private_ip, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo_returning(private_ip))
    async with pinned_async_client(httpx, timeout=1.0) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("https://rebind.example.test/x")


# ---------------------------------------------------------------------------
# Server-side fetch paths return None / blocked under a rebind — the pre-check
# (mocked True to model a rebinding resolver) is no longer the boundary; the
# transport is, and it never connects.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fetch_spec_body_blocked_by_transport_on_rebind(monkeypatch):
    import agents.tool_generator.agents.discoverer as d

    # Pre-check passes (the rebind's first lookup answered public)...
    monkeypatch.setattr(d, "_is_public_host", lambda url: True)
    # ...but the transport's connect-time resolution answers private.
    monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo_returning("169.254.169.254"))

    assert await _fetch_spec_body("https://cloud.example.test/openapi.json") is None


@pytest.mark.asyncio
async def test_reachability_probe_blocked_by_transport_on_rebind(monkeypatch):
    import agents.tool_generator.agents.discoverer as d

    monkeypatch.setattr(d, "_is_public_host", lambda url: True)
    monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo_returning("169.254.169.254"))

    contract = empty_contract("s", "acme")
    contract.set_fact(Fact(
        dimension=Dimension.BASE_URL,
        value="https://svc.example.test/",
        confidence=1.0,
        source=FactSource.USER_PROVIDED,
        evidence="test",
    ))
    await _reachability_probe(contract, enabled=True)

    probe = contract.metadata.get("reachability_probe")
    assert probe is not None
    assert probe["reachable"] is False


@pytest.mark.asyncio
async def test_introspect_blocked_by_transport_on_rebind(monkeypatch):
    # introspect() has NO _is_public_host pre-check (the transport is the atomic
    # boundary) — a rebind to a private IP must still be refused before connect.
    monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo_returning("169.254.169.254"))

    probe = await introspect("https://gql.example.test/graphql")
    assert probe.success is False
