"""
Smoke-fixture loader — pure-logic unit tests.

The connector matrix (``scripts/mcp-connectors/smoke_fixtures.yaml``) is the
serialized form of the test plan's candidate-connector table. This loader parses
+ validates it into typed ``Fixture`` rows the Tier-2 driver consumes, so a
malformed matrix fails fast rather than mid-run.

    docker exec -w /app/src/agents/tool_generator rsync-ai-tool-generator \
        python -m pytest tests/test_fixtures.py -q

VERSION: 1.0.0
"""

from __future__ import annotations

import os
import sys

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from harness.fixtures import Fixture, load_fixtures  # noqa: E402

_YAML = """
connectors:
  - name: stripe-rest
    protocol: rest
    spec:
      openapi_spec_url: "https://example.test/stripe.json"
    expect:
      source: true
      destination: true
      auth: apikey_header
      pagination: true

  - name: newsapi-rest
    protocol: rest
    spec:
      openapi_spec_url: "https://example.test/newsapi.json"
    expect:
      source: true
      destination: false
      auth: apikey_query
      pagination: false

  - name: petstore-oauth2-cc
    protocol: rest
    spec:
      inline_spec:
        openapi: "3.0.0"
        paths: {}
    expect:
      source: true
      destination: true
      auth: oauth2_clientcreds
      pagination: false
    xfail: [test_connection]

  - name: shopify-graphql
    protocol: graphql
    protected: true
    spec:
      deployed_only: true
    expect:
      source: true
      destination: true
      auth: apikey_header
      pagination: true
"""


class TestLoadFixtures:
    def test_loads_all_rows(self):
        fx = load_fixtures(_YAML)
        assert [f.name for f in fx] == [
            "stripe-rest", "newsapi-rest", "petstore-oauth2-cc", "shopify-graphql",
        ]
        assert all(isinstance(f, Fixture) for f in fx)

    def test_expectations_parsed(self):
        fx = {f.name: f for f in load_fixtures(_YAML)}
        s = fx["stripe-rest"]
        assert s.protocol == "rest"
        assert s.expect_source is True and s.expect_destination is True
        assert s.expect_auth == "apikey_header" and s.expect_pagination is True
        assert s.protected is False and s.xfail == []

    def test_read_only_and_query_auth(self):
        fx = {f.name: f for f in load_fixtures(_YAML)}
        n = fx["newsapi-rest"]
        assert n.expect_destination is False
        assert n.expect_auth == "apikey_query"

    def test_xfail_and_inline_spec(self):
        fx = {f.name: f for f in load_fixtures(_YAML)}
        p = fx["petstore-oauth2-cc"]
        assert p.xfail == ["test_connection"]
        assert isinstance(p.inline_spec, dict) and "openapi" in p.inline_spec

    def test_protected_marks_deployed_only(self):
        fx = {f.name: f for f in load_fixtures(_YAML)}
        sh = fx["shopify-graphql"]
        assert sh.protected is True
        assert sh.deployed_only is True

    def test_missing_name_raises(self):
        bad = "connectors:\n  - protocol: rest\n    spec: {openapi_spec_url: x}\n    expect: {source: true, destination: false, auth: bearer, pagination: false}\n"
        with pytest.raises(ValueError):
            load_fixtures(bad)

    def test_missing_spec_for_non_protected_raises(self):
        bad = "connectors:\n  - name: x\n    protocol: rest\n    expect: {source: true, destination: false, auth: bearer, pagination: false}\n"
        with pytest.raises(ValueError):
            load_fixtures(bad)

    def test_bad_protocol_raises(self):
        bad = "connectors:\n  - name: x\n    protocol: soap\n    spec: {openapi_spec_url: y}\n    expect: {source: true, destination: false, auth: bearer, pagination: false}\n"
        with pytest.raises(ValueError):
            load_fixtures(bad)
