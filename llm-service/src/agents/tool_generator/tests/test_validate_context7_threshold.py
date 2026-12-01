import os
import sys
import pytest
import types

# Service imports OpenTelemetry-heavy telemetry wiring at import time. For unit tests,
# stub it out so tests can run in lightweight local environments too.
_telemetry_stub = types.ModuleType("src.utils.telemetry")

def _noop(*args, **kwargs):
    return None

_telemetry_stub.init_tracer = _noop
_telemetry_stub.instrument_fastapi = _noop
_telemetry_stub.instrument_requests = _noop
_telemetry_stub.setup_logging = _noop
sys.modules.setdefault("src.utils.telemetry", _telemetry_stub)

from agents.tool_generator import service as toolgen_service  # noqa: E402


@pytest.mark.asyncio
async def test_validate_does_not_claim_docs_for_low_match(monkeypatch):
    """
    Regression: Context7 search can return a top result even for random strings.
    Validation must not surface "Knowledge Base documentation available" unless
    the resolved docs strongly match the user input.
    """

    class _Resp:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload

        def json(self):
            return self._payload

    class _AsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, json):
            assert url.endswith("/resolve")
            # Simulate context7-mcp rejecting the match due to low similarity.
            assert "min_score" in json
            assert json["library_name"] == "cscsdc"
            return _Resp({"success": False, "library_id": None, "match_score": 0.74})

    monkeypatch.setattr(toolgen_service.httpx, "AsyncClient", _AsyncClient)

    req = toolgen_service.ValidateRequest(connector_name="cscsdc")
    res = await toolgen_service.validate_connector_name(req)

    assert res.has_documentation is False
    assert res.is_known_api is False
    assert res.confidence == pytest.approx(0.5, abs=1e-9)
    assert res.warning and "couldn't find docs" in res.warning.lower()


@pytest.mark.asyncio
async def test_validate_does_claim_docs_for_high_match(monkeypatch):
    class _Resp:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload

        def json(self):
            return self._payload

    class _AsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, json):
            assert url.endswith("/resolve")
            assert json["library_name"] == "acme-payments"
            # Simulate a confident match.
            return _Resp({"success": True, "library_id": "/acme/acme-payments-api", "match_score": 0.92})

    monkeypatch.setattr(toolgen_service.httpx, "AsyncClient", _AsyncClient)

    req = toolgen_service.ValidateRequest(connector_name="acme-payments")
    res = await toolgen_service.validate_connector_name(req)

    assert res.has_documentation is True
    assert res.confidence == pytest.approx(0.92, abs=1e-6)
    assert res.is_known_api is True

