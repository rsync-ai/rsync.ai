"""
Phase 0b tests — vendor registry (Tier 1 YAML + Tier 2 learned APIs)
+ vendor-aware discovery flow.

Covers:
  - YAML loading: well-formed entries parsed; malformed skipped; cache invalidation
  - Vendor.get_api / recommended_api fallback chain
  - Tier 1 + Tier 2 merge in list_vendors and get_vendor
  - record_learned_api appends JSON line; idempotent across multiple writes
  - Discoverer auto-resolves vendor from api_name; pre-fills facts from YAML
  - Multi-variant vendor: question emitted; variant pick fills facts
  - Single-variant vendor: variant auto-applied without question
  - Unknown vendor: falls through to question-based flow
  - Endpoints: /v1/vendors, /v1/vendors/{id}, query filter, 404 paths
  - Discovery contract integrates vendor data correctly

VERSION: 1.0.0
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from schemas.contract import Dimension, FactSource
from utils import vendor_registry

# Dual-convention import (see test_no_auth_inference.py): the full CI lane binds
# ``agents`` to src/agents before this file loads, so the bare form raises there.
# Both spellings are the same module object.
try:
    from agents.discoverer import confirm_answers, start_discovery
except ModuleNotFoundError:  # rootdir=src (CI full lane): agents == src/agents
    from agents.tool_generator.agents.discoverer import confirm_answers, start_discovery


# ---------------------------------------------------------------------------
# Fixtures: redirect YAML + JSONL paths into a temp dir for each test
# ---------------------------------------------------------------------------

@pytest.fixture
def tmp_registry(tmp_path, monkeypatch):
    """Fresh temp YAML + JSONL paths per test."""
    yaml_path = tmp_path / "vendor_apis.yaml"
    jsonl_path = tmp_path / "data" / "learned_apis.jsonl"
    monkeypatch.setenv("VENDOR_APIS_YAML", str(yaml_path))
    monkeypatch.setenv("LEARNED_APIS_JSONL", str(jsonl_path))
    vendor_registry._reset_cache_for_tests()
    yield {"yaml": yaml_path, "jsonl": jsonl_path}
    vendor_registry._reset_cache_for_tests()


def _write_yaml(path, content: str) -> None:
    path.write_text(content, encoding="utf-8")


# =============================================================================
# YAML loader tests
# =============================================================================


class TestYamlLoader:
    def test_loads_well_formed_yaml(self, tmp_registry):
        _write_yaml(tmp_registry["yaml"], """\
acme:
  display_name: Acme
  category: ecommerce
  apis:
    - id: rest-v1
      name: "REST v1"
      protocol: rest
      endpoint_template: "https://api.acme.com/v1"
      auth_preset: acme
      recommended: true
""")
        vendors = vendor_registry.load_vendors()
        assert "acme" in vendors
        v = vendors["acme"]
        assert v.display_name == "Acme"
        assert v.category == "ecommerce"
        assert len(v.apis) == 1
        assert v.apis[0].id == "rest-v1"
        assert v.apis[0].protocol == "rest"
        assert v.apis[0].recommended is True

    def test_skips_malformed_api_entries(self, tmp_registry):
        _write_yaml(tmp_registry["yaml"], """\
broken:
  display_name: Broken
  apis:
    - id: ok
      protocol: rest
      endpoint_template: "https://x.com"
    - id: missing_protocol           # skipped
      endpoint_template: "https://y.com"
    - id: bad_protocol
      protocol: rpc                  # invalid
      endpoint_template: "https://z.com"
    - id: missing_endpoint           # skipped
      protocol: rest
""")
        vendors = vendor_registry.load_vendors()
        assert "broken" in vendors
        assert {a.id for a in vendors["broken"].apis} == {"ok"}

    def test_vendor_with_no_valid_apis_skipped(self, tmp_registry):
        _write_yaml(tmp_registry["yaml"], """\
empty:
  display_name: Empty
  apis:
    - protocol: rpc                   # invalid
""")
        vendors = vendor_registry.load_vendors()
        assert "empty" not in vendors

    def test_cache_reloads_when_file_mtime_changes(self, tmp_registry):
        _write_yaml(tmp_registry["yaml"], """\
v1:
  display_name: V1
  apis:
    - id: rest
      protocol: rest
      endpoint_template: "https://v1.com"
""")
        assert "v1" in vendor_registry.load_vendors()

        # Simulate edit — bump mtime
        import time
        time.sleep(0.01)
        _write_yaml(tmp_registry["yaml"], """\
v2:
  display_name: V2
  apis:
    - id: rest
      protocol: rest
      endpoint_template: "https://v2.com"
""")
        os.utime(tmp_registry["yaml"], None)
        result = vendor_registry.load_vendors()
        assert "v2" in result
        assert "v1" not in result

    def test_missing_yaml_returns_empty(self, tmp_registry):
        # No yaml written
        assert vendor_registry.load_vendors() == {}

    def test_corrupted_yaml_returns_empty(self, tmp_registry):
        _write_yaml(tmp_registry["yaml"], "this: is: not: valid: yaml: [[[")
        assert vendor_registry.load_vendors() == {}


# =============================================================================
# Vendor model tests
# =============================================================================


class TestVendorModel:
    def test_get_api_finds_by_id(self, tmp_registry):
        _write_yaml(tmp_registry["yaml"], """\
shop:
  display_name: Shop
  apis:
    - id: a
      protocol: rest
      endpoint_template: "https://a.com"
    - id: b
      protocol: graphql
      endpoint_template: "https://b.com"
""")
        v = vendor_registry.get_vendor("shop")
        assert v.get_api("a").protocol == "rest"
        assert v.get_api("b").protocol == "graphql"
        assert v.get_api("nonexistent") is None

    def test_recommended_api_falls_back_to_first(self, tmp_registry):
        _write_yaml(tmp_registry["yaml"], """\
shop:
  display_name: Shop
  apis:
    - id: a
      protocol: rest
      endpoint_template: "https://a.com"
    - id: b
      protocol: rest
      endpoint_template: "https://b.com"
""")
        v = vendor_registry.get_vendor("shop")
        # No recommended → first
        assert v.recommended_api().id == "a"

    def test_recommended_api_returns_marked_one(self, tmp_registry):
        _write_yaml(tmp_registry["yaml"], """\
shop:
  display_name: Shop
  apis:
    - id: a
      protocol: rest
      endpoint_template: "https://a.com"
    - id: b
      protocol: graphql
      endpoint_template: "https://b.com"
      recommended: true
""")
        v = vendor_registry.get_vendor("shop")
        assert v.recommended_api().id == "b"


# =============================================================================
# Learned APIs (Tier 2) tests
# =============================================================================


class TestLearnedApis:
    def test_record_creates_directory_and_appends(self, tmp_registry):
        # Path uses non-existent subdir → must be created
        vendor_registry.record_learned_api(
            vendor_id="newvendor",
            display_name="NewVendor",
            category="api_saas",
            api={
                "id": "rest",
                "protocol": "rest",
                "endpoint_template": "https://api.newvendor.com",
            },
        )
        assert tmp_registry["jsonl"].exists()
        lines = tmp_registry["jsonl"].read_text().strip().split("\n")
        assert len(lines) == 1
        rec = json.loads(lines[0])
        assert rec["vendor_id"] == "newvendor"
        assert rec["api"]["id"] == "rest"
        assert "ts" in rec

    def test_multiple_records_append(self, tmp_registry):
        for i in range(3):
            vendor_registry.record_learned_api(
                vendor_id=f"v{i}",
                display_name=f"V{i}",
                category="api_saas",
                api={
                    "id": "rest",
                    "protocol": "rest",
                    "endpoint_template": f"https://v{i}.com",
                },
            )
        lines = tmp_registry["jsonl"].read_text().strip().split("\n")
        assert len(lines) == 3

    def test_learned_index_dedupes_by_api_id(self, tmp_registry):
        # Two records for same vendor/api with different endpoints — last wins
        for endpoint in ["https://old.com", "https://new.com"]:
            vendor_registry.record_learned_api(
                vendor_id="dup",
                display_name="Dup",
                category="api_saas",
                api={
                    "id": "rest",
                    "protocol": "rest",
                    "endpoint_template": endpoint,
                },
            )
        v = vendor_registry.get_vendor("dup")
        assert v is not None
        assert v.source_tier == 2
        assert v.get_api("rest").endpoint_template == "https://new.com"

    def test_tier1_takes_precedence_over_tier2(self, tmp_registry):
        # Same vendor in YAML and learned — YAML wins
        _write_yaml(tmp_registry["yaml"], """\
both:
  display_name: Both
  apis:
    - id: rest
      protocol: rest
      endpoint_template: "https://yaml.com"
""")
        vendor_registry.record_learned_api(
            vendor_id="both",
            display_name="Both",
            category="api_saas",
            api={
                "id": "rest",
                "protocol": "rest",
                "endpoint_template": "https://learned.com",
            },
        )
        v = vendor_registry.get_vendor("both")
        assert v.source_tier == 1
        assert v.get_api("rest").endpoint_template == "https://yaml.com"

    def test_invalid_record_skipped_in_index(self, tmp_registry):
        # Manually write a bad line + a good line
        os.makedirs(tmp_registry["jsonl"].parent, exist_ok=True)
        with open(tmp_registry["jsonl"], "w") as f:
            f.write("not json at all\n")
            f.write(json.dumps({}) + "\n")  # missing vendor_id
            f.write(json.dumps({
                "vendor_id": "good",
                "display_name": "Good",
                "category": "api_saas",
                "api": {
                    "id": "rest",
                    "protocol": "rest",
                    "endpoint_template": "https://good.com",
                },
            }) + "\n")
        idx = vendor_registry._load_learned_index()
        assert "good" in idx
        assert len(idx) == 1

    def test_record_with_empty_vendor_id_noop(self, tmp_registry):
        vendor_registry.record_learned_api(
            vendor_id="", display_name="x", category="x", api={"id": "y"},
        )
        assert not tmp_registry["jsonl"].exists()


# =============================================================================
# list_vendors tests
# =============================================================================


class TestListVendors:
    def test_query_filter_by_id_substring(self, tmp_registry):
        _write_yaml(tmp_registry["yaml"], """\
shopify:
  display_name: Shopify
  apis: [{id: rest, protocol: rest, endpoint_template: "https://a"}]
github:
  display_name: GitHub
  apis: [{id: rest, protocol: rest, endpoint_template: "https://b"}]
stripe:
  display_name: Stripe
  apis: [{id: rest, protocol: rest, endpoint_template: "https://c"}]
""")
        results = vendor_registry.list_vendors(query="ship")
        ids = {v.id for v in results}
        assert ids == set()  # no match

        results = vendor_registry.list_vendors(query="op")
        # Matches "shOPify" via substring
        ids = {v.id for v in results}
        assert "shopify" in ids

    def test_query_filter_by_display_name(self, tmp_registry):
        _write_yaml(tmp_registry["yaml"], """\
gh:
  display_name: GitHub
  apis: [{id: rest, protocol: rest, endpoint_template: "https://x"}]
""")
        results = vendor_registry.list_vendors(query="hub")
        assert any(v.id == "gh" for v in results)

    def test_results_sorted_tier1_before_tier2(self, tmp_registry):
        _write_yaml(tmp_registry["yaml"], """\
yamlvendor:
  display_name: YAML Vendor
  apis: [{id: rest, protocol: rest, endpoint_template: "https://y"}]
""")
        vendor_registry.record_learned_api(
            vendor_id="alearnedvendor",  # alphabetically first
            display_name="A Learned",
            category="api_saas",
            api={"id": "rest", "protocol": "rest", "endpoint_template": "https://z"},
        )
        results = vendor_registry.list_vendors()
        # Tier 1 sorts before Tier 2 even when alphabet would suggest otherwise
        assert results[0].source_tier == 1
        assert results[0].id == "yamlvendor"


# =============================================================================
# Discoverer + vendor integration
# =============================================================================


class TestDiscovererVendorIntegration:
    @pytest.fixture(autouse=True)
    def setup_yaml(self, tmp_registry):
        _write_yaml(tmp_registry["yaml"], """\
shopify:
  display_name: Shopify
  category: ecommerce
  apis:
    - id: admin-graphql
      name: "Admin GraphQL"
      protocol: graphql
      endpoint_template: "https://{shop}.myshopify.com/admin/api/2024-10/graphql.json"
      auth_preset: shopify
      recommended: true
      runtime_config_fields:
        - name: shop
          required: true
        - name: access_token
          required: true
          secret: true
    - id: admin-rest
      name: "Admin REST"
      protocol: rest
      endpoint_template: "https://{shop}.myshopify.com/admin/api/2024-10"
      auth_preset: shopify
solo:
  display_name: Solo
  apis:
    - id: only
      protocol: rest
      endpoint_template: "https://api.solo.com"
      auth_preset: solo
""")

    @pytest.mark.asyncio
    async def test_known_vendor_with_explicit_variant_fills_facts(self):
        c = await start_discovery(
            api_name="shopify",
            api_variant_id="admin-graphql",
        )
        assert c.get(Dimension.VENDOR).value == "shopify"
        assert c.get(Dimension.VENDOR).source == FactSource.VENDOR_YAML
        assert c.get(Dimension.PROTOCOL).value == "graphql"
        assert c.get(Dimension.PROTOCOL).source == FactSource.VENDOR_YAML
        assert c.get(Dimension.BASE_URL).value.startswith("https://{shop}.myshopify.com")
        assert c.get(Dimension.RUNTIME_FIELDS).value[0]["name"] == "shop"

    @pytest.mark.asyncio
    async def test_known_vendor_no_variant_emits_picker_question(self):
        c = await start_discovery(api_name="shopify")  # no variant id
        # Variant question should be present
        variant_qs = [q for q in c.questions if q.dimension == Dimension.API_VARIANT]
        assert len(variant_qs) == 1
        choices = {ch["value"] for ch in variant_qs[0].choices}
        assert choices == {"admin-graphql", "admin-rest"}
        # Other dims also missing because variant unpicked
        assert not c.get(Dimension.PROTOCOL).is_present
        assert c.can_generate is False

    @pytest.mark.asyncio
    async def test_solo_vendor_auto_applies_only_variant(self):
        c = await start_discovery(api_name="solo")
        # Single-variant vendor: no picker question, facts pre-filled
        variant_qs = [q for q in c.questions if q.dimension == Dimension.API_VARIANT]
        assert len(variant_qs) == 0
        assert c.get(Dimension.PROTOCOL).value == "rest"
        assert c.get(Dimension.BASE_URL).value == "https://api.solo.com"

    @pytest.mark.asyncio
    async def test_unknown_vendor_falls_through_to_questions(self):
        c = await start_discovery(api_name="never-heard-of-this")
        # No vendor fact. Since Phase 13d the wizard never asks for a fact the
        # docs carry (compute_questions): a contract the probe could not fill is
        # refused, naming what is missing, instead of asking for it.
        assert not c.get(Dimension.VENDOR).is_present
        question_dims = {q.dimension for q in c.questions}
        assert Dimension.PROTOCOL not in question_dims
        assert Dimension.BASE_URL not in question_dims
        assert c.can_generate is False
        assert "protocol" in c.refusal_reason and "base_url" in c.refusal_reason

    @pytest.mark.asyncio
    async def test_confirm_variant_pick_fills_facts(self):
        c = await start_discovery(api_name="shopify")
        c = await confirm_answers(c, {"api_variant": "admin-graphql"})
        assert c.get(Dimension.PROTOCOL).value == "graphql"
        assert c.get(Dimension.BASE_URL).value.startswith("https://{shop}")
        # Picker question gone
        variant_qs = [q for q in c.questions if q.dimension == Dimension.API_VARIANT]
        assert variant_qs == []

    @pytest.mark.asyncio
    async def test_confirm_invalid_variant_id_rejected(self):
        c = await start_discovery(api_name="shopify")
        c = await confirm_answers(c, {"api_variant": "nonexistent-variant"})
        # Variant fact still missing
        assert not c.get(Dimension.API_VARIANT).is_present


# =============================================================================
# HTTP endpoint tests
# =============================================================================


# A subprocess for the same reason as test_discovery_metrics_route_order.py:
# discovery_routes imports ``agents.discoverer``, a name the full CI lane has bound
# to src/agents. The child inherits tmp_registry's VENDOR_APIS_YAML and
# LEARNED_APIS_JSONL, so it reads the same temp registry the test wrote.
_PROBE = """
import json, logging, sys
sys.path.insert(0, sys.argv[1])
logging.disable(logging.CRITICAL)
from fastapi import FastAPI
from fastapi.testclient import TestClient
from utils.session_store import InMemorySessionStore, _reset_store_for_tests
from discovery_routes import router

_reset_store_for_tests(InMemorySessionStore())
app = FastAPI()
app.include_router(router)
r = TestClient(app).request(sys.argv[2], sys.argv[3], **json.loads(sys.argv[4]))
print("PROBE-RESULT " + json.dumps([r.status_code, r.json()]))
"""


class _Response:
    def __init__(self, status_code: int, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


class _RouterInAChild:
    """The discovery router, mounted in a fresh interpreter for each request."""

    def _request(self, method: str, path: str, **kwargs) -> _Response:
        env = dict(os.environ)
        env["OTEL_SDK_DISABLED"] = "true"
        env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
        proc = subprocess.run(
            [sys.executable, "-c", _PROBE, _TOOLGEN, method, path, json.dumps(kwargs)],
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
        )
        lines = [l for l in proc.stdout.splitlines() if l.startswith("PROBE-RESULT ")]
        assert proc.returncode == 0 and lines, proc.stdout[-2000:] + proc.stderr[-4000:]
        return _Response(*json.loads(lines[-1][len("PROBE-RESULT "):]))

    def get(self, path: str, **kwargs) -> _Response:
        return self._request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> _Response:
        return self._request("POST", path, **kwargs)


@pytest.fixture
def client(tmp_registry):
    return _RouterInAChild()


class TestVendorEndpoints:
    @pytest.fixture(autouse=True)
    def setup(self, tmp_registry):
        _write_yaml(tmp_registry["yaml"], """\
shopify:
  display_name: Shopify
  apis:
    - id: admin-graphql
      protocol: graphql
      endpoint_template: "https://{shop}.myshopify.com/admin/api/2024-10/graphql.json"
""")

    def test_list_vendors(self, client):
        r = client.get("/v1/vendors")
        assert r.status_code == 200
        data = r.json()
        assert data["total"] >= 1
        ids = {v["id"] for v in data["vendors"]}
        assert "shopify" in ids

    def test_query_filter(self, client):
        r = client.get("/v1/vendors", params={"q": "shop"})
        assert r.status_code == 200
        ids = {v["id"] for v in r.json()["vendors"]}
        assert "shopify" in ids

    def test_query_filter_no_match(self, client):
        r = client.get("/v1/vendors", params={"q": "totally-nonexistent-xyz"})
        assert r.status_code == 200
        assert r.json()["total"] == 0

    def test_get_vendor(self, client):
        r = client.get("/v1/vendors/shopify")
        assert r.status_code == 200
        v = r.json()["vendor"]
        assert v["id"] == "shopify"
        assert v["apis"][0]["protocol"] == "graphql"

    def test_get_vendor_404(self, client):
        r = client.get("/v1/vendors/nonexistent")
        assert r.status_code == 404


class TestDiscoverWithVendor:
    @pytest.fixture(autouse=True)
    def setup(self, tmp_registry):
        _write_yaml(tmp_registry["yaml"], """\
shopify:
  display_name: Shopify
  apis:
    - id: admin-graphql
      name: "Admin GraphQL"
      protocol: graphql
      endpoint_template: "https://{shop}.myshopify.com/admin/api/2024-10/graphql.json"
      auth_preset: shopify
      recommended: true
      runtime_config_fields:
        - name: shop
          required: true
""")

    def test_discover_known_vendor_explicit_variant(self, client):
        r = client.post("/v1/discover", json={
            "api_name": "shopify",
            "api_variant_id": "admin-graphql",
        })
        assert r.status_code == 200
        contract = r.json()["contract"]
        assert contract["facts"]["protocol"]["value"] == "graphql"
        assert contract["facts"]["base_url"]["value"].startswith("https://{shop}")
        assert contract["facts"]["runtime_fields"]["value"][0]["name"] == "shop"

    def test_discover_known_vendor_returns_variant_question(self, client):
        r = client.post("/v1/discover", json={"api_name": "shopify"})
        contract = r.json()["contract"]
        question_dims = {q["dimension"] for q in contract["questions"]}
        # With one variant, single-variant rule auto-applies. Add a second
        # variant inline to check the picker behavior:
        # (This vendor has only one api in this fixture, so verify the
        # opposite case: no picker question.)
        assert "api_variant" not in question_dims
        assert contract["facts"]["protocol"]["value"] == "graphql"
