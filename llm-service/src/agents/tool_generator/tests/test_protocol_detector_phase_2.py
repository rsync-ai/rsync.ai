"""
Phase 2 tests — protocol detector (URL + HTML signals).

Covers:
  - URL signals: GraphQL paths, GraphQL docs paths, OpenAPI files, REST default
  - HTML signals: SDL keywords, example query blocks, introspection tokens
  - Aggregation: single signal, multi-signal additive cap, conflicting signals
  - Edge cases: empty inputs, garbage URLs, repeated keywords don't oversaturate
  - Real-world fixtures: Shopify, GitHub GraphQL, Stripe REST docs
  - Conservative defaults: confidence 0.0 when nothing fires

VERSION: 1.0.0
"""

from __future__ import annotations

import os
import sys
import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from utils.protocol_detector import (
    Evidence,
    ProtocolGuess,
    aggregate,
    detect_from_html,
    detect_from_url,
    detect_protocol,
)


# =============================================================================
# URL signal tests
# =============================================================================


class TestUrlSignals:
    @pytest.mark.parametrize("url", [
        "https://api.github.com/graphql",
        "https://example.com/graphql",
        "https://acme.myshopify.com/admin/api/2024-10/graphql.json",
        "https://api.x.com/graphql/",
        "https://API.GITHUB.COM/GRAPHQL",          # case-insensitive
    ])
    def test_graphql_path_pattern(self, url):
        evs = detect_from_url(url)
        assert any(e.signal == "url_path" and e.protocol == "graphql" for e in evs)

    @pytest.mark.parametrize("url", [
        "https://shopify.dev/docs/api/admin-graphql/latest/queries/order",
        "https://example.com/api/graphql/intro",
    ])
    def test_docs_path_pattern(self, url):
        evs = detect_from_url(url)
        # docs_path-specific signal fires when url_path doesn't match first
        assert any(e.signal == "docs_path" and e.protocol == "graphql" for e in evs)

    def test_either_signal_for_graphql_doc_pages(self):
        """Some doc URLs satisfy url_path before reaching docs_path patterns —
        either signal is acceptable as long as graphql is detected."""
        url = "https://docs.github.com/en/graphql"
        evs = detect_from_url(url)
        assert any(e.protocol == "graphql" for e in evs)

    @pytest.mark.parametrize("url", [
        "https://api.example.com/openapi.json",
        "https://api.example.com/swagger.yaml",
        "https://api.example.com/v1/swagger",
    ])
    def test_openapi_signals(self, url):
        evs = detect_from_url(url)
        assert any(e.protocol == "openapi" for e in evs)

    @pytest.mark.parametrize("url", [
        "https://api.stripe.com/v1/charges",
        "https://api.acme.com/users/123",
        "https://example.com",
    ])
    def test_rest_url_yields_no_signal(self, url):
        evs = detect_from_url(url)
        # Pure REST URLs produce no GraphQL/OpenAPI signals
        protos = {e.protocol for e in evs}
        assert "graphql" not in protos
        assert "openapi" not in protos

    def test_garbage_inputs(self):
        assert detect_from_url("") == []
        assert detect_from_url(None) == []
        assert detect_from_url("not a url") == []

    def test_only_one_url_signal_per_kind(self):
        """A URL like /api/graphql/admin-graphql shouldn't double-count."""
        url = "https://x.com/api/graphql/admin-graphql"
        evs = detect_from_url(url)
        url_path_count = sum(1 for e in evs if e.signal == "url_path")
        docs_path_count = sum(1 for e in evs if e.signal == "docs_path")
        assert url_path_count <= 1
        assert docs_path_count <= 1


# =============================================================================
# HTML signal tests
# =============================================================================


SHOPIFY_PAGE_FRAGMENT = """
<html><body>
<h1>order query</h1>
<pre><code>query order($id: ID!) {
  order(id: $id) {
    id
    name
    fulfillmentOrders { edges { node { id } } }
  }
}</code></pre>
<p>Returns: Order</p>
<pre><code>type Query {
  order(id: ID!): Order
}
type Order { id: ID! name: String! }
scalar Money
</code></pre>
</body></html>
"""

GITHUB_GRAPHQL_PAGE_FRAGMENT = """
<p>The GraphQL API responds to introspection queries:</p>
<pre>query { __schema { queryType { name } } }</pre>
<pre>type Query { viewer: User! }</pre>
<pre>scalar URI</pre>
<p>__typename is supported on all types.</p>
"""

STRIPE_REST_PAGE_FRAGMENT = """
<h1>Charges API</h1>
<p>POST /v1/charges to create a charge.</p>
<pre>curl https://api.stripe.com/v1/charges \\
  -u sk_test_abc: \\
  -d amount=2000</pre>
<p>Returns 200 OK with the charge object.</p>
"""


class TestHtmlSignals:
    def test_shopify_html_detected_as_graphql(self):
        evs = detect_from_html(SHOPIFY_PAGE_FRAGMENT)
        protos = {e.protocol for e in evs}
        assert "graphql" in protos

    def test_github_html_detected_as_graphql(self):
        evs = detect_from_html(GITHUB_GRAPHQL_PAGE_FRAGMENT)
        protos = {e.protocol for e in evs}
        assert "graphql" in protos

    def test_stripe_html_no_graphql(self):
        evs = detect_from_html(STRIPE_REST_PAGE_FRAGMENT)
        # No GraphQL evidence from a pure REST page
        assert all(e.protocol != "graphql" for e in evs)

    def test_empty_html(self):
        assert detect_from_html("") == []
        assert detect_from_html(None) == []

    def test_repeated_keyword_does_not_oversaturate(self):
        # 100 mentions of `type Query` shouldn't push weight above the cap
        html = "type Query " * 100 + "type Mutation " * 100
        evs = detect_from_html(html)
        sdl = next((e for e in evs if e.signal == "html_sdl"), None)
        assert sdl is not None
        assert sdl.weight <= 0.7

    def test_few_query_blocks_below_threshold(self):
        # Only 2 query blocks → below the 3-block trigger
        html = "query { foo }\nmutation { bar }"
        evs = detect_from_html(html)
        block_evs = [e for e in evs if e.signal == "html_query_blocks"]
        assert block_evs == []

    def test_introspection_token_alone_emits_signal(self):
        html = "Use __schema to introspect."
        evs = detect_from_html(html)
        assert any(e.signal == "html_introspection_token" for e in evs)

    def test_openapi_swagger_co_mention(self):
        html = "This API follows OpenAPI 3.0 / Swagger conventions."
        evs = detect_from_html(html)
        assert any(e.protocol == "openapi" for e in evs)


# =============================================================================
# Aggregator tests
# =============================================================================


class TestAggregator:
    def test_empty_evidence_returns_rest_zero(self):
        guess = aggregate([])
        assert guess.protocol == "rest"
        assert guess.confidence == 0.0
        assert guess.confidence < 0.7

    def test_single_strong_signal_wins(self):
        evs = [Evidence(signal="url_path", protocol="graphql", weight=0.9)]
        guess = aggregate(evs)
        assert guess.protocol == "graphql"
        assert guess.confidence == 0.9
        assert guess.confidence >= 0.7

    def test_additive_with_per_protocol_cap(self):
        evs = [
            Evidence(signal="a", protocol="graphql", weight=0.6),
            Evidence(signal="b", protocol="graphql", weight=0.6),
            Evidence(signal="c", protocol="graphql", weight=0.6),
        ]
        guess = aggregate(evs)
        # Sum 1.8 → capped at 1.0
        assert guess.confidence == 1.0

    def test_conflicting_signals_majority_wins(self):
        evs = [
            Evidence(signal="a", protocol="graphql", weight=0.4),
            Evidence(signal="b", protocol="rest", weight=0.6),
        ]
        guess = aggregate(evs)
        assert guess.protocol == "rest"

    def test_low_confidence_below_threshold_not_confident(self):
        evs = [Evidence(signal="x", protocol="graphql", weight=0.4)]
        guess = aggregate(evs)
        assert guess.confidence == 0.4
        assert guess.confidence < 0.7


# =============================================================================
# Combined detect_protocol tests
# =============================================================================


class TestDetectProtocolCombined:
    def test_shopify_url_plus_html_high_confidence(self):
        guess = detect_protocol(
            url="https://shopify.dev/docs/api/admin-graphql/latest/queries/order",
            html=SHOPIFY_PAGE_FRAGMENT,
        )
        assert guess.protocol == "graphql"
        assert guess.confidence >= 0.7, f"got conf={guess.confidence}, evidence={guess.evidence}"

    def test_github_graphql_url_plus_html_confident(self):
        guess = detect_protocol(
            url="https://api.github.com/graphql",
            html=GITHUB_GRAPHQL_PAGE_FRAGMENT,
        )
        assert guess.protocol == "graphql"
        assert guess.confidence >= 0.7

    def test_stripe_rest_no_graphql_signal(self):
        guess = detect_protocol(
            url="https://api.stripe.com/v1/charges",
            html=STRIPE_REST_PAGE_FRAGMENT,
        )
        assert guess.protocol == "rest"
        assert guess.confidence == 0.0
        assert guess.confidence < 0.7

    def test_empty_inputs_safe_default(self):
        guess = detect_protocol(url=None, html=None)
        assert guess.protocol == "rest"
        assert guess.confidence == 0.0

    def test_extra_evidence_threaded_in(self):
        live = [Evidence(signal="introspection_probe", protocol="graphql", weight=1.0,
                        detail="probed __schema")]
        guess = detect_protocol(url=None, html=None, extra_evidence=live)
        assert guess.protocol == "graphql"
        assert guess.confidence == 1.0
