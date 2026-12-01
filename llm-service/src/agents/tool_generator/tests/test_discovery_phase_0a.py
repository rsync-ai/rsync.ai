"""
Phase 0a tests — discovery contract, session store, discoverer, endpoints.

Covers:
  - Contract serialisation roundtrip
  - empty_contract has all dimensions
  - evaluate() flips can_generate correctly when critical dims complete
  - InMemorySessionStore: get/put/delete + TTL expiry + concurrent isolation
  - Discoverer: hints flow into facts; invalid hints rejected; questions
    generated for missing dims; confirm_answers updates + re-evaluates
  - HTTP endpoints: 200 happy path, 400 missing api_name, 404 unknown session,
    full discover→confirm→generate-ready flow

VERSION: 1.0.0
"""

from __future__ import annotations

import asyncio
import os
import sys

import pytest
from fastapi.testclient import TestClient

# Ensure tool_generator package is on sys.path
_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from schemas.contract import (
    CRITICAL_DIMENSIONS,
    Dimension,
    Fact,
    FactSource,
    GenerationContract,
    Question,
    empty_contract,
)
from utils.session_store import (
    InMemorySessionStore,
    new_session_id,
    _reset_store_for_tests,
)
from agents.discoverer import (
    compute_questions,
    confirm_answers,
    start_discovery,
    _looks_like_valid_url,
)


# =============================================================================
# Contract schema tests
# =============================================================================


class TestContract:
    def test_empty_contract_has_all_dimensions(self):
        c = empty_contract("sess1", "shopify")
        for dim in Dimension:
            assert dim in c.facts, f"missing dimension {dim}"
            assert c.facts[dim].source == FactSource.MISSING

    def test_empty_contract_cannot_generate(self):
        c = empty_contract("sess1", "shopify")
        assert c.can_generate is False
        assert c.refusal_reason and "missing" in c.refusal_reason

    def test_serialisation_roundtrip(self):
        c = empty_contract("sess-abc", "github")
        c.set_fact(Fact(
            dimension=Dimension.PROTOCOL,
            value="graphql",
            confidence=0.95,
            source=FactSource.INTROSPECTION,
            evidence="probed __schema",
        ))
        payload = c.to_redis_payload()
        restored = GenerationContract.from_redis_payload(payload)
        assert restored.session_id == c.session_id
        assert restored.facts[Dimension.PROTOCOL].value == "graphql"
        assert restored.facts[Dimension.PROTOCOL].source == FactSource.INTROSPECTION

    def test_evaluate_flips_when_all_critical_present(self):
        c = empty_contract("s", "x")
        for dim in CRITICAL_DIMENSIONS:
            c.set_fact(Fact(
                dimension=dim,
                value=["op1"] if dim is Dimension.OPERATIONS else "v",
                confidence=0.95,
                source=FactSource.USER_PROVIDED,
            ))
        c.evaluate()
        assert c.can_generate is True
        assert c.refusal_reason is None

    def test_evaluate_blocks_on_low_confidence(self):
        c = empty_contract("s", "x")
        for dim in CRITICAL_DIMENSIONS:
            c.set_fact(Fact(
                dimension=dim,
                value="v",
                confidence=0.4,                # below threshold
                source=FactSource.LLM_INFERENCE,
            ))
        c.evaluate()
        assert c.can_generate is False
        assert "low confidence" in c.refusal_reason

    def test_confidence_clamps_to_unit_interval(self):
        f = Fact(dimension=Dimension.PROTOCOL, confidence=2.5)
        assert f.confidence == 1.0
        f2 = Fact(dimension=Dimension.PROTOCOL, confidence=-0.3)
        assert f2.confidence == 0.0

    def test_fact_is_present(self):
        f1 = Fact(dimension=Dimension.PROTOCOL)
        assert f1.is_present is False
        f2 = Fact(
            dimension=Dimension.PROTOCOL,
            value="rest",
            source=FactSource.USER_PROVIDED,
        )
        assert f2.is_present is True


# =============================================================================
# Session store tests
# =============================================================================


class TestSessionStore:
    @pytest.mark.asyncio
    async def test_put_get_roundtrip(self):
        store = InMemorySessionStore()
        c = empty_contract("s1", "shopify")
        await store.put(c)
        got = await store.get("s1")
        assert got is not None
        assert got.api_name == "shopify"

    @pytest.mark.asyncio
    async def test_get_unknown_returns_none(self):
        store = InMemorySessionStore()
        assert await store.get("does-not-exist") is None

    @pytest.mark.asyncio
    async def test_delete(self):
        store = InMemorySessionStore()
        c = empty_contract("s1", "x")
        await store.put(c)
        await store.delete("s1")
        assert await store.get("s1") is None

    @pytest.mark.asyncio
    async def test_ttl_expiry(self):
        store = InMemorySessionStore()
        c = empty_contract("s1", "x")
        await store.put(c)
        await store._expire_now("s1")
        assert await store.get("s1") is None
        # Expired keys are pruned on access
        assert await store._size() == 0

    @pytest.mark.asyncio
    async def test_concurrent_session_isolation(self):
        """Two simultaneous sessions for the same vendor must not collide."""
        store = InMemorySessionStore()
        c1 = empty_contract(new_session_id(), "shopify")
        c2 = empty_contract(new_session_id(), "shopify")
        assert c1.session_id != c2.session_id

        # Distinct facts under the same dimension
        c1.set_fact(Fact(
            dimension=Dimension.BASE_URL, value="https://a.com",
            confidence=1.0, source=FactSource.USER_PROVIDED,
        ))
        c2.set_fact(Fact(
            dimension=Dimension.BASE_URL, value="https://b.com",
            confidence=1.0, source=FactSource.USER_PROVIDED,
        ))

        await asyncio.gather(store.put(c1), store.put(c2))
        g1, g2 = await asyncio.gather(store.get(c1.session_id), store.get(c2.session_id))
        assert g1.facts[Dimension.BASE_URL].value == "https://a.com"
        assert g2.facts[Dimension.BASE_URL].value == "https://b.com"

    @pytest.mark.asyncio
    async def test_session_id_uuids_unique(self):
        ids = {new_session_id() for _ in range(1000)}
        assert len(ids) == 1000


# =============================================================================
# Discoverer tests
# =============================================================================


class TestDiscoverer:
    @pytest.mark.asyncio
    async def test_empty_input_yields_all_questions(self):
        c = await start_discovery(api_name="acme")
        question_dims = {q.dimension for q in c.questions}
        assert Dimension.PROTOCOL in question_dims
        assert Dimension.BASE_URL in question_dims
        assert Dimension.AUTH_TYPE in question_dims
        assert Dimension.OPERATIONS in question_dims
        assert c.can_generate is False

    @pytest.mark.asyncio
    async def test_protocol_hint_flows_into_facts(self):
        c = await start_discovery(api_name="acme", protocol_hint="graphql")
        f = c.get(Dimension.PROTOCOL)
        assert f.value == "graphql"
        assert f.source == FactSource.USER_PROVIDED
        assert f.confidence == 1.0
        assert Dimension.PROTOCOL not in {q.dimension for q in c.questions}

    @pytest.mark.asyncio
    async def test_invalid_protocol_hint_rejected(self):
        c = await start_discovery(api_name="acme", protocol_hint="soap")  # not supported
        # Protocol fact stays MISSING; question still appears
        assert c.get(Dimension.PROTOCOL).source == FactSource.MISSING
        assert Dimension.PROTOCOL in {q.dimension for q in c.questions}

    @pytest.mark.asyncio
    async def test_base_url_hint_validated(self):
        good = await start_discovery(api_name="x", base_url_hint="https://api.acme.com/v1")
        assert good.get(Dimension.BASE_URL).is_present

        bad = await start_discovery(api_name="x", base_url_hint="ftp://nope")
        assert not bad.get(Dimension.BASE_URL).is_present

        garbage = await start_discovery(api_name="x", base_url_hint="not a url")
        assert not garbage.get(Dimension.BASE_URL).is_present

    @pytest.mark.asyncio
    async def test_empty_api_name_raises(self):
        with pytest.raises(ValueError):
            await start_discovery(api_name="")
        with pytest.raises(ValueError):
            await start_discovery(api_name="   ")

    @pytest.mark.asyncio
    async def test_confirm_answers_completes_contract(self):
        c = await start_discovery(api_name="acme")
        c = await confirm_answers(c, {
            "protocol": "rest",
            "base_url": "https://api.acme.com",
            "auth_type": "bearer",
            "operations": ["list_users", "get_user"],
        })
        assert c.can_generate is True
        assert c.refusal_reason is None
        assert c.questions == []

    @pytest.mark.asyncio
    async def test_confirm_ignores_unknown_keys_defensively(self):
        c = await start_discovery(api_name="acme")
        before = c.get(Dimension.PROTOCOL).value
        c = await confirm_answers(c, {"completely_made_up_key": "value"})
        assert c.get(Dimension.PROTOCOL).value == before

    @pytest.mark.asyncio
    async def test_confirm_rejects_invalid_values(self):
        c = await start_discovery(api_name="acme")
        c = await confirm_answers(c, {
            "protocol": "rpc",                      # invalid → rejected
            "base_url": "javascript:alert(1)",      # invalid → rejected
            "auth_type": "magic",                   # invalid → rejected
            "operations": [],                       # empty list → rejected
        })
        for dim in CRITICAL_DIMENSIONS:
            assert c.get(dim).source == FactSource.MISSING, f"{dim} accepted invalid"

    @pytest.mark.asyncio
    async def test_confirm_rejects_empty_strings(self):
        c = await start_discovery(api_name="acme")
        c = await confirm_answers(c, {"protocol": "  "})
        assert c.get(Dimension.PROTOCOL).source == FactSource.MISSING

    @pytest.mark.asyncio
    async def test_questions_drop_after_partial_answer(self):
        c = await start_discovery(api_name="acme")
        assert len({q.dimension for q in c.questions}) == 4
        c = await confirm_answers(c, {"protocol": "graphql"})
        question_dims = {q.dimension for q in c.questions}
        assert Dimension.PROTOCOL not in question_dims
        assert Dimension.BASE_URL in question_dims  # still missing


class TestUrlValidator:
    def test_accepts_https(self):
        assert _looks_like_valid_url("https://api.example.com")

    def test_accepts_http(self):
        assert _looks_like_valid_url("http://localhost:8080")

    def test_rejects_other_schemes(self):
        assert not _looks_like_valid_url("ftp://example.com")
        assert not _looks_like_valid_url("file:///etc/passwd")
        assert not _looks_like_valid_url("javascript:alert(1)")

    def test_rejects_garbage(self):
        assert not _looks_like_valid_url("")
        assert not _looks_like_valid_url("not a url")
        assert not _looks_like_valid_url("   ")

    def test_rejects_non_string(self):
        assert not _looks_like_valid_url(None)  # type: ignore[arg-type]
        assert not _looks_like_valid_url(123)   # type: ignore[arg-type]


# =============================================================================
# Endpoint integration tests (FastAPI TestClient)
# =============================================================================


@pytest.fixture
def client():
    """Build a TestClient with a fresh in-memory store, mounting only the
    discovery router (avoids pulling in heavy production deps)."""
    _reset_store_for_tests(InMemorySessionStore())

    from fastapi import FastAPI
    from discovery_routes import router

    app = FastAPI()
    app.include_router(router)
    yield TestClient(app)
    _reset_store_for_tests(None)


class TestDiscoverEndpoints:
    def test_discover_happy_path(self, client):
        r = client.post("/v1/discover", json={
            "api_name": "acme",
            "protocol_hint": "rest",
            "base_url_hint": "https://api.acme.com",
        })
        assert r.status_code == 200, r.text
        data = r.json()
        assert "session_id" in data
        assert data["contract"]["api_name"] == "acme"
        assert data["contract"]["can_generate"] is False  # auth + ops still missing
        questions = {q["dimension"] for q in data["contract"]["questions"]}
        assert "auth_type" in questions
        assert "operations" in questions

    def test_discover_400_when_api_name_missing(self, client):
        r = client.post("/v1/discover", json={"api_name": ""})
        assert r.status_code == 400

    def test_discover_validation_pydantic(self, client):
        r = client.post("/v1/discover", json={})  # api_name required
        assert r.status_code == 422  # Pydantic validation error

    def test_get_404_for_unknown_session(self, client):
        r = client.get("/v1/discover/no-such-session")
        assert r.status_code == 404

    def test_confirm_full_loop_to_can_generate(self, client):
        r = client.post("/v1/discover", json={"api_name": "acme"})
        sid = r.json()["session_id"]

        r2 = client.post(f"/v1/discover/{sid}/confirm", json={"answers": {
            "protocol": "rest",
            "base_url": "https://api.acme.com",
            "auth_type": "bearer",
            "operations": ["list_users"],
        }})
        assert r2.status_code == 200
        contract = r2.json()["contract"]
        assert contract["can_generate"] is True
        assert contract["refusal_reason"] is None
        assert contract["questions"] == []

    def test_confirm_404_for_unknown_session(self, client):
        r = client.post("/v1/discover/missing/confirm", json={"answers": {}})
        assert r.status_code == 404

    def test_delete_session(self, client):
        r = client.post("/v1/discover", json={"api_name": "acme"})
        sid = r.json()["session_id"]
        r2 = client.delete(f"/v1/discover/{sid}")
        assert r2.status_code == 200
        r3 = client.get(f"/v1/discover/{sid}")
        assert r3.status_code == 404

    def test_partial_confirm_keeps_remaining_questions(self, client):
        r = client.post("/v1/discover", json={"api_name": "acme"})
        sid = r.json()["session_id"]
        r2 = client.post(f"/v1/discover/{sid}/confirm", json={"answers": {
            "protocol": "graphql",
        }})
        assert r2.status_code == 200
        contract = r2.json()["contract"]
        assert contract["can_generate"] is False
        question_dims = {q["dimension"] for q in contract["questions"]}
        assert "protocol" not in question_dims
        assert "base_url" in question_dims

    def test_concurrent_sessions_independent(self, client):
        """Two sessions for the same api_name don't share state."""
        r1 = client.post("/v1/discover", json={"api_name": "shopify"})
        r2 = client.post("/v1/discover", json={"api_name": "shopify"})
        s1, s2 = r1.json()["session_id"], r2.json()["session_id"]
        assert s1 != s2

        client.post(f"/v1/discover/{s1}/confirm", json={"answers": {"protocol": "rest"}})
        client.post(f"/v1/discover/{s2}/confirm", json={"answers": {"protocol": "graphql"}})

        c1 = client.get(f"/v1/discover/{s1}").json()["contract"]
        c2 = client.get(f"/v1/discover/{s2}").json()["contract"]
        assert c1["facts"]["protocol"]["value"] == "rest"
        assert c2["facts"]["protocol"]["value"] == "graphql"
