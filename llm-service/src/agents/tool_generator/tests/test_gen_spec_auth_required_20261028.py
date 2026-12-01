"""A credential the OpenAPI document requires ships optional and unsaid (Upstox, 2026-10-28).

Bug class: the spec-first REST path ignores the document's ``security``
requirement, so its credential's metadata says nothing true. Every credential
field was added ``required=False`` and no method declared
``credentials_optional``: stripe's bug, generated. The connection form and the
orchestrator's pre-start gate then let a connection save with no token, and
``llm-service/tests/test_connector_auth_contract.py`` refuses the connector.
Found generating Upstox, whose document requires a bearer token on every call.

Two causes, one class:

* ``parse_endpoints`` read only an operation's own ``security``. The document's
  top-level list, which every operation without its own inherits (OpenAPI 3 and
  Swagger 2), was dropped, so nothing downstream knew the token was required, and
  a Datadog-style AND pair declared at the top level lost its second header;
* the architect never said which case a connector is: a credential every call
  needs is now ``required`` (with ``config_aliases`` for its other spellings);
  anything a single ``required`` list cannot say (an operation open to
  anonymous calls, alternative methods, no requirement in the document)
  declares ``credentials_optional``.

The metadata is checked with the real CI gate (``_ungated_auth_methods``).
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

try:  # dual-convention import (rootdir=tool_generator vs rootdir=src)
    from agents.architect_rest import build_rest_spec
    from agents.discoverer import build_contract_from_spec
    from agents.qa import QAAgent
    from generator.builder import ConnectorBuilder
    from utils.openapi_discovery import parse_endpoints
except ImportError:
    from agents.tool_generator.agents.architect_rest import build_rest_spec
    from agents.tool_generator.agents.discoverer import build_contract_from_spec
    from agents.tool_generator.agents.qa import QAAgent
    from agents.tool_generator.generator.builder import ConnectorBuilder
    from agents.tool_generator.utils.openapi_discovery import parse_endpoints

_LLM_SERVICE = Path(__file__).resolve().parents[4]


def _load_auth_gate():
    """The CI gate itself, not a copy: test_connector_auth_contract._ungated_auth_methods."""
    if str(_LLM_SERVICE) not in sys.path:
        sys.path.insert(0, str(_LLM_SERVICE))
    spec = importlib.util.spec_from_file_location(
        "_auth_contract_gate", _LLM_SERVICE / "tests" / "test_connector_auth_contract.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._ungated_auth_methods


_ungated_auth_methods = _load_auth_gate()

_ROWS = {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}}}}
_BEARER = {"bearer": {"type": "http", "scheme": "bearer"}}
_KEY = {"key": {"type": "apiKey", "in": "header", "name": "X-Api-Key"}}
_APP = {"app": {"type": "apiKey", "in": "header", "name": "X-App-Key"}}
_BASIC = {"basic": {"type": "http", "scheme": "basic"}}
_OAUTH = {"oauth": {"type": "oauth2", "flows": {"clientCredentials": {
    "tokenUrl": "https://api.t.test/oauth/token", "scopes": {}}}}}


def _op(op_id, security=None):
    op = {"operationId": op_id, "responses": {"200": {"description": "ok", "content": {
        "application/json": {"schema": _ROWS}}}}}
    if security is not None:
        op["security"] = security
    return op


def _doc(schemes, security=None, *, others_security=None):
    """Two list endpoints; ``security`` is the document's top-level list (None = absent)."""
    doc = {
        "openapi": "3.0.0",
        "info": {"title": "T", "version": "1"},
        "servers": [{"url": "https://api.t.test"}],
        "components": {"securitySchemes": schemes},
        "paths": {
            "/things": {"get": _op("listThings")},
            "/others": {"get": _op("listOthers", others_security)},
        },
    }
    if security is not None:
        doc["security"] = security
    return doc


def _contract(doc):
    contract = asyncio.run(build_contract_from_spec(
        "t", openapi_spec=json.dumps(doc), base_url=doc["servers"][0]["url"]))
    assert contract is not None and contract.can_generate, getattr(contract, "refusal_reason", None)
    return contract


def _metadata(doc):
    built = ConnectorBuilder().build(build_rest_spec(_contract(doc)))
    assert built.metadata, built.validation_errors
    return json.loads(built.metadata), built.code


def _required(meta):
    schema = meta.get("config_schema") or meta.get("configuration_schema") or {}
    return set(schema.get("required") or [])


def _methods(meta):
    return {m["method"]: m for m in meta.get("supported_auth_methods") or []}


# ---------------------------------------------------------------------------
# 1. The parser keeps the document's requirement
# ---------------------------------------------------------------------------

def test_an_operation_without_its_own_security_inherits_the_documents():
    eps = parse_endpoints(_doc(_BEARER, [{"bearer": []}]), "openapi3")
    assert [e.security for e in eps] == [[{"bearer": []}], [{"bearer": []}]]


def test_an_operations_own_security_overrides_the_documents():
    eps = parse_endpoints(_doc(_BEARER, [{"bearer": []}], others_security=[]), "openapi3")
    assert {e.path: e.security for e in eps} == {"/things": [{"bearer": []}], "/others": []}


@pytest.mark.parametrize("doc, expected", [
    (_doc(_BEARER, [{"bearer": []}]), True),
    (_doc(_BEARER, [{"bearer": []}, {}]), False),  # an empty alternative = anonymous
    (_doc(_BEARER, [{"bearer": []}], others_security=[]), False),  # one operation opts out
    (_doc(_BEARER), False),  # no requirement anywhere
], ids=["every-call", "anonymous-alternative", "one-open-operation", "no-requirement"])
def test_the_contract_records_whether_every_operation_needs_a_credential(doc, expected):
    assert _contract(doc).metadata.get("openapi_auth_required") is expected


def test_an_and_pair_declared_for_the_whole_document_keeps_both_headers():
    contract = _contract(_doc({**_KEY, **_APP}, [{"key": [], "app": []}]))
    headers = {h["header_name"] for h in contract.metadata.get("extra_required_credential_headers") or []}
    assert headers == {"X-Api-Key", "X-App-Key"}


# ---------------------------------------------------------------------------
# 2. A credential every call needs is required
# ---------------------------------------------------------------------------

def test_a_bearer_token_the_document_requires_is_required():
    meta, code = _metadata(_doc(_BEARER, [{"bearer": []}]))
    assert "access_token" in _required(meta)
    assert meta["config_aliases"] == {"access_token": ["token"]}
    assert not _methods(meta)["bearer"].get("credentials_optional")
    assert _ungated_auth_methods(meta) == []
    assert "Missing required field: access_token" in code


def test_an_api_key_the_document_requires_is_required():
    meta, _ = _metadata(_doc(_KEY, [{"key": []}]))
    assert "api_key" in _required(meta)
    assert _ungated_auth_methods(meta) == []


def test_basic_auth_the_document_requires_needs_username_and_password():
    meta, _ = _metadata(_doc(_BASIC, [{"basic": []}]))
    assert {"username", "password"} <= _required(meta)
    assert _ungated_auth_methods(meta) == []


def test_both_keys_of_an_and_pair_are_required():
    meta, _ = _metadata(_doc({**_KEY, **_APP}, [{"key": [], "app": []}]))
    assert {"api_key", "x_app_key"} <= _required(meta)
    assert _ungated_auth_methods(meta) == []


# ---------------------------------------------------------------------------
# 3. What one `required` list cannot say is declared credentials_optional
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("doc", [
    _doc(_BEARER, [{"bearer": []}, {}]),
    _doc(_BEARER, [{"bearer": []}], others_security=[]),
    _doc(_BEARER),
], ids=["anonymous-alternative", "one-open-operation", "no-requirement"])
def test_a_token_the_document_does_not_always_require_is_declared_optional(doc):
    meta, _ = _metadata(doc)
    assert "access_token" not in _required(meta)
    assert _methods(meta)["bearer"].get("credentials_optional") is True
    assert _ungated_auth_methods(meta) == []


def test_alternative_methods_declare_credentials_optional():
    meta, _ = _metadata(_doc({**_BEARER, **_KEY}, [{"bearer": []}, {"key": []}]))
    assert not _required(meta) & {"access_token", "api_key"}
    assert {k for k, m in _methods(meta).items() if m.get("credentials_optional")} == {"bearer", "api_key"}
    assert _ungated_auth_methods(meta) == []


# ---------------------------------------------------------------------------
# 4. Controls: what already passed stays as it was
# ---------------------------------------------------------------------------

def test_an_oauth_connect_flow_never_requires_a_typed_token():  # control
    meta, _ = _metadata(_doc(_OAUTH, [{"oauth": []}]))
    assert "access_token" not in _required(meta)
    assert _ungated_auth_methods(meta) == []


def test_a_public_api_declares_no_credential():  # control
    meta, _ = _metadata(_doc({}))
    assert not _required(meta) & {"access_token", "api_key", "username", "password"}
    assert _ungated_auth_methods(meta) == []


def test_offline_qa_fills_a_required_token_with_a_test_value():  # control
    spec = build_rest_spec(_contract(_doc(_BEARER, [{"bearer": []}])))
    config = QAAgent._get_test_config(QAAgent.__new__(QAAgent), spec, 18080)
    assert config.get("access_token")
