import os
import sys
import types

import pytest

toolgen_dir = os.path.dirname(os.path.dirname(__file__))
repo_root = os.path.abspath(os.path.join(toolgen_dir, "..", "..", "..", ".."))
sys.path.insert(0, os.path.join(repo_root, "shared", "mcp-connectors"))

from base_connector import BaseMCPConnector


class _FakeConnector(BaseMCPConnector):
    def __init__(self):
        super().__init__()
        self.auth_type = "oauth"
        self.connection_id = "conn-1"
        self.oauth_provider = "hubspot"

    # Implement abstract methods (not used by these tests)
    def validate_config(self, params=None):
        return {"success": True, "valid": True, "errors": [], "warnings": []}

    def test_connection(self, params=None):
        return {"success": True, "message": "ok"}

    def discover_schema(self, params=None):
        return {"success": True, "tables": [], "total_tables": 0}

    def export(self, params):
        return {"success": True, "data": [], "columns": [], "row_count": 0, "has_more": False}


class _Resp:
    def __init__(self, status_code: int, json_body=None, text="", headers=None, url="https://example.com/v1/x"):
        self.status_code = status_code
        self._json_body = json_body
        self.text = text
        self.headers = headers or {}
        self.content = b"1" if (json_body is not None or text) else b""
        self.url = url
        # Mirror requests.Response.is_redirect: True only for a 30x carrying a
        # Location header. _make_request_v2 now inspects this to run its bounded
        # SSRF-checked redirect follow, so the fake must expose it.
        self.is_redirect = (
            status_code in (301, 302, 303, 307, 308) and "Location" in self.headers
        )

    def json(self):
        if self._json_body is None:
            raise ValueError("no json")
        return self._json_body


def _no_token_store(monkeypatch):
    """Make `oauth.token_manager` unimportable, as it is in every connector image.

    The connector-side token store was deleted
    (KI-OAUTH-TOKEN-STORE-UNREACHABLE-BY-ITS-ONLY-USERS); before that it shipped
    only in six non-OAuth images, so in every image that does use OAuth this
    import already failed. A `None` entry in sys.modules makes the import raise
    ImportError the same way.
    """
    monkeypatch.setitem(sys.modules, "oauth", None)
    monkeypatch.setitem(sys.modules, "oauth.token_manager", None)


def _record_requests(monkeypatch, statuses):
    calls = {"n": 0, "auth": []}

    def fake_request(method, url, headers=None, params=None, json=None, timeout=None, allow_redirects=None, **kwargs):
        calls["n"] += 1
        calls["auth"].append((headers or {}).get("Authorization"))
        status = statuses[min(calls["n"], len(statuses)) - 1]
        return _Resp(status, json_body={"status": status})

    import base_connector as bc
    monkeypatch.setattr(bc, "time", types.SimpleNamespace(time=bc.time.time, sleep=lambda *_: None))

    import requests
    monkeypatch.setattr(requests, "request", fake_request)
    return calls


def _rfc3339(offset_seconds):
    # The gateway's shape: enrichConfigWithOAuthToken writes
    # expiresAt.UTC().Format(time.RFC3339).
    import datetime
    t = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=offset_seconds)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_gateway_injected_access_token_is_sent_without_a_token_store(monkeypatch):
    _no_token_store(monkeypatch)
    calls = _record_requests(monkeypatch, [200])
    c = _FakeConnector()
    c.configure_from_connection({
        "id": "conn-1",
        "access_token": "tok-from-gateway",
        "api_key": "tok-from-gateway",
        "expires_at": _rfc3339(3600),
    })

    ok, status, _data, _headers = c._make_request_v2("GET", "https://example.com/v1/x", headers={})

    assert (ok, status) == (True, 200)
    assert calls["auth"] == ["Bearer tok-from-gateway"]


def test_an_expired_config_token_is_not_sent(monkeypatch):
    _no_token_store(monkeypatch)
    calls = _record_requests(monkeypatch, [200])
    c = _FakeConnector()
    c.api_key = ""
    c.set_oauth_token({"access_token": "stale", "expires_at": _rfc3339(-3600)})

    c._make_request_v2("GET", "https://example.com/v1/x", headers={})

    assert calls["auth"] == [None]


def test_an_unreadable_expiry_does_not_break_the_request(monkeypatch):
    _no_token_store(monkeypatch)
    calls = _record_requests(monkeypatch, [200])
    c = _FakeConnector()
    c.set_oauth_token({"access_token": "tok", "expires_at": "not-a-time"})

    c._make_request_v2("GET", "https://example.com/v1/x", headers={})

    assert calls["auth"] == ["Bearer tok"]


def test_a_401_goes_back_to_the_caller_for_the_orchestrator_to_refresh(monkeypatch):
    """The connector does not refresh: executor.go executeWithOAuthRetry does,
    then re-issues the call with the refreshed token the gateway injects."""
    _no_token_store(monkeypatch)
    calls = _record_requests(monkeypatch, [401, 200])
    c = _FakeConnector()
    c.set_oauth_token({"access_token": "old", "refresh_token": "rt"})

    ok, status, _data, _headers = c._make_request_v2("GET", "https://example.com/v1/x", headers={})

    assert (ok, status) == (False, 401)
    assert calls["n"] == 1


def test_429_respects_retry_after_and_retries(monkeypatch):
    c = _FakeConnector()
    c.auth_type = "none"
    c.connection_id = None

    calls = {"n": 0}

    def fake_request(method, url, headers=None, params=None, json=None, timeout=None, allow_redirects=None, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return _Resp(429, json_body={"error": "rl"}, headers={"Retry-After": "0"})
        return _Resp(200, json_body={"ok": True})

    import base_connector as bc
    monkeypatch.setattr(bc, "time", types.SimpleNamespace(time=bc.time.time, sleep=lambda *_: None))

    import requests
    monkeypatch.setattr(requests, "request", fake_request)

    ok, status, data, _headers = c._make_request_v2("GET", "https://example.com/v1/x", headers={})
    assert ok is True
    assert status == 200
    assert data == {"ok": True}
    assert calls["n"] == 2


