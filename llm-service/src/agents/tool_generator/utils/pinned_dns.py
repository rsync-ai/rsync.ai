"""Pinned-DNS httpx transport — closes the DNS-rebinding / TOCTOU SSRF gap in
server-side fetch paths (spec fetch, reachability probe, GraphQL introspection).
Resolve the user host exactly once, reject any non-global IP, then force httpx to
connect to that literal IP while keeping the original Host header + TLS SNI so
cert validation is unchanged. Reusable by every server-side fetch of a
user-supplied URL: build the client via pinned_async_client(_httpx(), ...)."""
from __future__ import annotations

import ipaddress
import socket
from typing import Optional

import anyio


def resolve_global_ip(host: str) -> Optional[str]:
    """Resolve host once. Return one validated global IP, or None if unresolvable
    or ANY resolved address is non-global/multicast (parity with the old
    _is_public_host all-IPs-must-be-global rule)."""
    if not host:
        return None
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return None
    if not infos:
        return None
    chosen: Optional[str] = None
    for info in infos:
        ip = info[4][0].split("%")[0]
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return None
        if not addr.is_global or addr.is_multicast:
            return None
        if chosen is None:
            chosen = ip
    return chosen


_TRANSPORT_CLS = None


def _transport_class(httpx):
    global _TRANSPORT_CLS
    if _TRANSPORT_CLS is None:
        class _PinnedDNSTransport(httpx.AsyncHTTPTransport):
            async def handle_async_request(self, request):
                host = request.url.host
                # Resolve OFF the event loop: resolve_global_ip → socket.getaddrinfo
                # is synchronous and blocking, so a slow / malicious resolver would
                # otherwise stall every other coroutine for each request + redirect hop.
                ip = await anyio.to_thread.run_sync(resolve_global_ip, host)
                if ip is None:
                    raise httpx.ConnectError(
                        "SSRF guard: host does not resolve to a global address",
                        request=request,
                    )
                request.extensions = {**request.extensions, "sni_hostname": host}
                request.url = request.url.copy_with(host=ip)
                return await super().handle_async_request(request)
        _TRANSPORT_CLS = _PinnedDNSTransport
    return _TRANSPORT_CLS


def pinned_async_client(httpx, **kwargs):
    """httpx.AsyncClient whose transport pins DNS to a validated global IP.
    Pass the lazily-imported httpx module (each caller already has _httpx()).

    When the passed ``httpx`` is a lightweight test double lacking
    ``AsyncHTTPTransport`` (the offline unit-test convention), the transport pin
    is skipped and the caller's ``_is_public_host`` pre-check remains the guard —
    real httpx always carries ``AsyncHTTPTransport`` so production is always
    pinned."""
    if "transport" not in kwargs and hasattr(httpx, "AsyncHTTPTransport"):
        kwargs["transport"] = _transport_class(httpx)()
    return httpx.AsyncClient(**kwargs)
