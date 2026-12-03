"""A spec fetched by URL whose server URL is relative builds against the spec's host.

THE BUG (v0.3.0 release test, 2026-12-03). ``generate_connector`` over MCP with
``spec_url`` = petstore3's ``https://petstore3.swagger.io/api/v3/openapi.json``
failed in 0.7 s: "Cannot reliably generate a connector ... without a
machine-readable contract". The spec was fetched and parsed (19 operations, an
api_key scheme), but it declares ``servers: [{"url": "/api/v3"}]``. F9 made
``parse_base_url`` return None for a relative URL, so the urljoin in
``_rest_probe`` (written for exactly this case) never ran: BASE_URL stayed
missing, the contract could not generate, spec-first returned None, and the
request reached the spec-required gate, whose message says no spec was given.
The REST ``docs_url`` run of the same URL fell through to the LLM pipeline
instead, building from prose what the spec described exactly.

THE CLASS. A relative server URL in a spec that has a location. OpenAPI 3
resolves it against the URL the document is served from; only a document with
no location (pasted), or one served from a code host that never serves the API
itself, has no host to resolve against, and keeps F9's ``missing: base_url``.
When that refusal is final, it names ``base_url`` rather than claiming there was
no spec.
"""
from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from agents.tool_generator.agents import discoverer as disc
from agents.tool_generator.agents.integration import GenerateRequestV1, _try_spec_first
from agents.tool_generator.schemas.contract import Dimension

_SPEC = {
    "openapi": "3.0.2",
    "info": {"title": "Pets", "version": "1.0"},
    "servers": [{"url": "/api/v3"}],
    "paths": {
        "/pet/{petId}": {"get": {
            "operationId": "getPetById",
            "parameters": [{"name": "petId", "in": "path", "required": True,
                            "schema": {"type": "integer"}}],
            "responses": {"200": {"description": "ok"}},
        }},
        "/store/inventory": {"get": {
            "operationId": "getInventory",
            "responses": {"200": {"description": "ok"}},
        }},
    },
    "components": {"securitySchemes": {
        "api_key": {"type": "apiKey", "name": "api_key", "in": "header"},
    }},
}
_SPEC_URL = "https://pets.example.com/api/v3/openapi.json"


@pytest.fixture
def no_discovery(monkeypatch):
    found = AsyncMock(side_effect=AssertionError("fell through to discovery"))
    monkeypatch.setattr(disc, "discover_openapi_spec", found)
    return found


def _serve(monkeypatch, spec):
    monkeypatch.setattr(disc, "_fetch_spec_body", AsyncMock(return_value=json.dumps(spec)))


def _base_url(contract):
    fact = contract.get(Dimension.BASE_URL)
    return fact.value if fact is not None and fact.is_present else None


@pytest.mark.asyncio
async def test_a_spec_url_with_a_relative_server_builds_against_the_spec_host(monkeypatch, no_discovery):
    _serve(monkeypatch, _SPEC)
    contract = await disc.build_contract_from_spec("pets", openapi_spec_url=_SPEC_URL)
    assert contract is not None
    assert _base_url(contract) == "https://pets.example.com/api/v3"
    assert contract.can_generate, contract.refusal_reason


@pytest.mark.asyncio
async def test_a_relative_path_without_a_leading_slash_resolves_against_the_document(monkeypatch, no_discovery):
    _serve(monkeypatch, {**_SPEC, "servers": [{"url": "v3"}]})
    contract = await disc.build_contract_from_spec("pets", openapi_spec_url="https://pets.example.com/api/openapi.json")
    assert _base_url(contract) == "https://pets.example.com/api/v3"


@pytest.mark.asyncio
async def test_control_an_absolute_server_url_is_kept_whatever_serves_the_spec(monkeypatch, no_discovery):
    _serve(monkeypatch, {**_SPEC, "servers": [{"url": "https://api.pets.example/v3"}]})
    contract = await disc.build_contract_from_spec("pets", openapi_spec_url="https://docs.example.org/pets/openapi.json")
    assert _base_url(contract) == "https://api.pets.example/v3"


@pytest.mark.asyncio
async def test_control_a_pasted_spec_has_no_location_and_keeps_the_f9_refusal(no_discovery):
    contract = await disc.build_contract_from_spec("pets", openapi_spec=json.dumps(_SPEC))
    assert _base_url(contract) is None
    assert not contract.can_generate
    assert "base_url" in (contract.refusal_reason or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    "https://raw.githubusercontent.com/pets/pets/main/openapi.json",
    "https://gist.githubusercontent.com/pets/abc/raw/openapi.json",
    "https://github.com/pets/pets/raw/main/openapi.json",
    "https://gitlab.com/pets/pets/-/raw/main/openapi.json",
])
async def test_control_a_spec_on_a_code_host_keeps_the_f9_refusal(monkeypatch, no_discovery, url):
    # A self-hostable API's spec published in its repo: the code host is not
    # where the API runs, so resolving '/api/v3' there would bake a wrong host.
    _serve(monkeypatch, _SPEC)
    contract = await disc.build_contract_from_spec("pets", openapi_spec_url=url)
    assert _base_url(contract) is None
    assert not contract.can_generate


@pytest.mark.asyncio
async def test_a_spec_that_cannot_build_is_refused_for_what_it_lacks(no_discovery):
    req = GenerateRequestV1(api_name="rel-pets-no-host", openapi_spec=json.dumps(_SPEC))
    with pytest.raises(HTTPException) as err:
        await _try_spec_first(request=req, canonical_id="rel-pets-no-host")
    assert err.value.status_code == 422
    assert "base_url" in err.value.detail
    assert "without a machine-readable contract" not in err.value.detail


@pytest.mark.asyncio
async def test_control_with_docs_to_learn_from_it_still_falls_through(no_discovery):
    # The refusal replaces only the spec-required gate's message: a request the
    # gate would let through (it has docs) still goes on as before.
    req = GenerateRequestV1(api_name="rel-pets-no-host", openapi_spec=json.dumps(_SPEC),
                            docs_text="GET /pet/{petId} returns a pet.")
    assert await _try_spec_first(request=req, canonical_id="rel-pets-no-host") is None
