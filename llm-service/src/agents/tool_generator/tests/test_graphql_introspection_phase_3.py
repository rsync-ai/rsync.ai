"""
Phase 3 tests — graphql_introspection + graphql_doc_parser.

Covers:
  Type-ref unwrapping
    - SCALAR / OBJECT / NON_NULL / LIST / nested wrappers
    - Required-top-level + is_list flags
  parse_introspection
    - Real Shopify-shape fixture: queries, mutations, types, custom scalars, enums
    - Skips meta-types (__Type)
    - Handles missing optional fields gracefully
    - Counts deprecated fields without dropping them
  Custom scalar mapping
    - Built-ins → correct ParameterType
    - Known custom scalars → mapped value
    - Unknown scalars → 'string' default
  Live introspect probe
    - Full query success
    - Full fails → minimal succeeds (fallback)
    - 404 + non-200
    - Network error
    - GraphQL `errors[]` envelope on 200 OK
    - Empty endpoint / no httpx
  Doc parser:
    - Extract <pre><code class="language-graphql"> blocks (3 highlight syntaxes)
    - HTML entity decoding
    - SDL: type / enum / scalar / input
    - Operation extraction from example queries
    - Real Shopify-page-fragment end-to-end
    - Empty / malformed inputs

VERSION: 1.0.0
"""

from __future__ import annotations

import json
import os
import sys
from unittest.mock import AsyncMock, patch

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from utils.graphql_introspection import (
    BUILTIN_SCALARS,
    CUSTOM_SCALAR_TYPE_MAP,
    KIND_LIST,
    KIND_NON_NULL,
    KIND_OBJECT,
    KIND_SCALAR,
    GraphQLArgument,
    GraphQLField,
    IntrospectionProbeResult,
    IntrospectionResult,
    TypeRef,
    _unwrap_type_ref,
    introspect,
    map_scalar_to_param_type,
    parse_introspection,
)
from utils.graphql_doc_parser import (
    extract_code_blocks,
    extract_operations_from_examples,
    parse_html_docs,
    parse_sdl,
    _parse_sdl_type,
)


_FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures")


# =============================================================================
# Type-ref unwrapping
# =============================================================================


class TestTypeRefUnwrap:
    def test_scalar(self):
        ref = _unwrap_type_ref({"kind": "SCALAR", "name": "String", "ofType": None})
        assert ref.name == "String"
        assert ref.display == "String"
        assert ref.kind == "SCALAR"
        assert ref.required_top_level is False
        assert ref.is_list is False

    def test_non_null_scalar(self):
        ref = _unwrap_type_ref({
            "kind": "NON_NULL", "name": None,
            "ofType": {"kind": "SCALAR", "name": "ID", "ofType": None},
        })
        assert ref.name == "ID"
        assert ref.display == "ID!"
        assert ref.required_top_level is True

    def test_list_of_objects(self):
        ref = _unwrap_type_ref({
            "kind": "LIST", "name": None,
            "ofType": {"kind": "OBJECT", "name": "Order", "ofType": None},
        })
        assert ref.name == "Order"
        assert ref.display == "[Order]"
        assert ref.is_list is True
        assert ref.required_top_level is False

    def test_non_null_list_of_non_null_objects(self):
        ref = _unwrap_type_ref({
            "kind": "NON_NULL", "name": None,
            "ofType": {
                "kind": "LIST", "name": None,
                "ofType": {
                    "kind": "NON_NULL", "name": None,
                    "ofType": {"kind": "OBJECT", "name": "Order", "ofType": None},
                },
            },
        })
        assert ref.name == "Order"
        assert ref.display == "[Order!]!"
        assert ref.required_top_level is True
        assert ref.is_list is True

    def test_garbage_input_returns_empty_ref(self):
        ref = _unwrap_type_ref(None)
        assert ref.name == ""
        ref = _unwrap_type_ref({})
        assert ref.name == ""


# =============================================================================
# parse_introspection — fixture
# =============================================================================


@pytest.fixture
def shopify_payload():
    with open(os.path.join(_FIXTURE_DIR, "shopify_introspection_minimal.json")) as f:
        return json.load(f)


class TestParseIntrospection:
    def test_basic_shape_parsed(self, shopify_payload):
        result = parse_introspection(shopify_payload)
        assert result.query_type_name == "QueryRoot"
        assert result.mutation_type_name == "Mutation"
        assert result.subscription_type_name is None

    def test_queries_extracted(self, shopify_payload):
        result = parse_introspection(shopify_payload)
        names = {f.name for f in result.queries}
        assert "order" in names
        assert "orders" in names
        assert "deprecatedField" in names    # deprecated kept; QA can decide

    def test_query_args_extracted(self, shopify_payload):
        result = parse_introspection(shopify_payload)
        order_query = next(f for f in result.queries if f.name == "order")
        assert len(order_query.args) == 1
        arg = order_query.args[0]
        assert arg.name == "id"
        assert arg.type_ref.display == "ID!"
        assert arg.required is True

    def test_query_return_types(self, shopify_payload):
        result = parse_introspection(shopify_payload)
        order_query = next(f for f in result.queries if f.name == "order")
        assert order_query.return_type.name == "Order"
        assert order_query.return_type.required_top_level is False

        orders_query = next(f for f in result.queries if f.name == "orders")
        assert orders_query.return_type.name == "OrderConnection"
        assert orders_query.return_type.required_top_level is True

    def test_mutations_extracted(self, shopify_payload):
        result = parse_introspection(shopify_payload)
        names = {f.name for f in result.mutations}
        assert "orderUpdate" in names

    def test_custom_scalars_collected(self, shopify_payload):
        result = parse_introspection(shopify_payload)
        scalars = set(result.custom_scalars)
        assert "Money" in scalars
        assert "DateTime" in scalars
        assert "URL" in scalars
        assert "BigInt" in scalars
        # Built-ins should NOT be in custom_scalars
        assert "ID" not in scalars
        assert "String" not in scalars

    def test_enums_collected(self, shopify_payload):
        result = parse_introspection(shopify_payload)
        assert "OrderDisplayFulfillmentStatus" in result.enums
        vals = result.enums["OrderDisplayFulfillmentStatus"]
        assert "FULFILLED" in vals
        assert "UNFULFILLED" in vals

    def test_meta_types_skipped(self, shopify_payload):
        result = parse_introspection(shopify_payload)
        assert "__Type" not in result.types

    def test_deprecation_flag_preserved(self, shopify_payload):
        result = parse_introspection(shopify_payload)
        deprecated_field = next(f for f in result.queries if f.name == "deprecatedField")
        assert deprecated_field.deprecated is True
        assert deprecated_field.deprecation_reason == "Use newField instead"

    def test_total_operations_property(self, shopify_payload):
        result = parse_introspection(shopify_payload)
        assert result.total_operations == len(result.queries) + len(result.mutations)

    def test_all_operations_kinds(self, shopify_payload):
        result = parse_introspection(shopify_payload)
        kinds = {kind for kind, _ in result.all_operations()}
        assert kinds == {"query", "mutation"}    # no subscriptions in fixture

    def test_handles_envelope_variations(self):
        envelope = {"data": {"__schema": {"queryType": {"name": "Q"},
                                          "mutationType": None,
                                          "subscriptionType": None,
                                          "types": []}}}
        result = parse_introspection(envelope)
        assert result.query_type_name == "Q"

        bare = {"__schema": envelope["data"]["__schema"]}
        assert parse_introspection(bare).query_type_name == "Q"

        direct = envelope["data"]["__schema"]
        assert parse_introspection(direct).query_type_name == "Q"

    def test_invalid_payload_raises(self):
        with pytest.raises(ValueError):
            parse_introspection(None)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            parse_introspection("not a dict")  # type: ignore[arg-type]

    def test_no_query_type_yields_empty_lists(self):
        result = parse_introspection({"__schema": {"queryType": None, "types": []}})
        assert result.queries == []
        assert result.mutations == []
        assert result.subscriptions == []


# =============================================================================
# Custom scalar mapping
# =============================================================================


class TestCustomScalarMap:
    @pytest.mark.parametrize("name,expected", [
        ("Int", "integer"),
        ("Float", "float"),
        ("String", "string"),
        ("Boolean", "boolean"),
        ("ID", "string"),
    ])
    def test_builtin(self, name, expected):
        assert map_scalar_to_param_type(name) == expected

    @pytest.mark.parametrize("name,expected", [
        ("Money", "string"),
        ("DateTime", "string"),
        ("URL", "string"),
        ("URI", "string"),
        ("JSON", "object"),
        ("BigInt", "string"),
        ("Decimal", "string"),
    ])
    def test_known_custom(self, name, expected):
        assert map_scalar_to_param_type(name) == expected

    def test_unknown_defaults_to_string(self):
        assert map_scalar_to_param_type("CompletelyMadeUpScalar") == "string"

    def test_all_builtins_listed(self):
        assert BUILTIN_SCALARS == {"Int", "Float", "String", "Boolean", "ID"}

    def test_custom_map_has_known_vendors(self):
        # Sanity: at least Shopify + GitHub + Linear are covered
        for name in ["Money", "URI", "UUID"]:
            assert name in CUSTOM_SCALAR_TYPE_MAP


# =============================================================================
# Live introspect probe
# =============================================================================


def _fake_response(status_code: int, json_payload=None, body: bytes = None):
    """A streamed answer: the JSON of ``json_payload``, or ``body`` as given."""
    resp = type("R", (), {})()
    resp.status_code = status_code
    resp.headers = {}
    resp.charset_encoding = "utf-8"
    data = body if body is not None else json.dumps(json_payload).encode()

    async def aiter_bytes():
        yield data

    resp.aiter_bytes = aiter_bytes
    return resp


def _patched_httpx(post_side_effects):
    """Build a context manager that patches `_httpx` so each streamed POST
    answers with the next side-effect (a response, or an exception raised as the
    request is sent). Returns the patch object."""
    effects = list(post_side_effects)

    class _Stream:
        def __init__(self, effect):
            self._effect = effect

        async def __aenter__(self):
            if isinstance(self._effect, BaseException):
                raise self._effect
            return self._effect

        async def __aexit__(self, *a):
            return False

    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = None
    mock_client.stream = lambda method, url, **kw: _Stream(effects.pop(0))

    mod = type("Mod", (), {})
    mod.AsyncClient = lambda *a, **kw: mock_client
    return patch("utils.graphql_introspection._httpx", return_value=mod)


class TestLiveIntrospect:
    @pytest.mark.asyncio
    async def test_full_query_success(self, shopify_payload):
        with _patched_httpx([_fake_response(200, shopify_payload)]):
            res = await introspect("https://api.x.com/graphql")
        assert res.success is True
        assert res.fallback_used is False
        assert res.result.query_type_name == "QueryRoot"

    @pytest.mark.asyncio
    async def test_full_fails_minimal_succeeds(self, shopify_payload):
        # First call (full) returns errors envelope, second (minimal) succeeds
        full_err = _fake_response(200, {"errors": [{"message": "introspection depth exceeded"}]})
        minimal_ok = _fake_response(200, shopify_payload)
        with _patched_httpx([full_err, minimal_ok]):
            res = await introspect("https://api.x.com/graphql")
        assert res.success is True
        assert res.fallback_used is True
        assert res.result.query_type_name == "QueryRoot"

    @pytest.mark.asyncio
    async def test_404_on_both_returns_failure(self):
        with _patched_httpx([_fake_response(404, None), _fake_response(404, None)]):
            res = await introspect("https://nope.example.com/graphql")
        assert res.success is False
        assert "404" in (res.error or "")

    @pytest.mark.asyncio
    async def test_network_error_returns_failure(self):
        # Both calls raise (full + minimal fallback)
        with _patched_httpx([ConnectionError("dns fail"), ConnectionError("dns fail")]):
            res = await introspect("https://x.example.com/graphql")
        assert res.success is False
        assert "dns" in (res.error or "")

    @pytest.mark.asyncio
    async def test_introspection_disabled_envelope(self):
        # 200 OK with errors[] only — common when introspection is disabled
        err_payload = {"errors": [{"message": "introspection disabled"}]}
        with _patched_httpx([_fake_response(200, err_payload),
                            _fake_response(200, err_payload)]):
            res = await introspect("https://api.x.com/graphql")
        assert res.success is False
        assert "introspection disabled" in (res.error or "")

    @pytest.mark.asyncio
    async def test_invalid_json_returns_failure(self):
        bad = b"<html>not json</html>"
        with _patched_httpx([_fake_response(200, body=bad), _fake_response(200, body=bad)]):
            res = await introspect("https://api.x.com/graphql")
        assert res.success is False
        assert "invalid json" in (res.error or "")

    @pytest.mark.asyncio
    async def test_empty_endpoint(self):
        res = await introspect("")
        assert res.success is False
        assert "empty endpoint" in (res.error or "")

    @pytest.mark.asyncio
    async def test_httpx_unavailable(self):
        with patch("utils.graphql_introspection._httpx", return_value=None):
            res = await introspect("https://x.com/graphql")
        assert res.success is False
        assert "httpx" in (res.error or "")


# =============================================================================
# Doc parser — code block extraction
# =============================================================================


class TestExtractCodeBlocks:
    def test_extracts_language_graphql_blocks(self):
        html = """
        <pre><code class="language-graphql">type Query { hello: String }</code></pre>
        <pre><code class="language-python">print("not graphql")</code></pre>
        <pre><code class="hljs language-graphql">scalar Money</code></pre>
        """
        blocks = extract_code_blocks(html)
        assert len(blocks) == 2
        assert any("hello" in b for b in blocks)
        assert any("Money" in b for b in blocks)

    def test_decodes_html_entities(self):
        html = '<pre><code class="language-graphql">query order($id: ID!) { name }</code></pre>'
        blocks = extract_code_blocks(html)
        assert "$id: ID!" in blocks[0]
        assert "&" not in blocks[0]
        assert "&amp;" not in blocks[0]

    def test_data_language_attr(self):
        html = '<pre data-language="graphql">type X { y: Int }</pre>'
        blocks = extract_code_blocks(html)
        assert blocks == ["type X { y: Int }"]

    def test_permissive_fallback_when_no_language_tagged(self):
        html = """
        <pre>type Order { id: ID! }</pre>
        <pre>just plain text</pre>
        """
        blocks = extract_code_blocks(html)
        assert any("type Order" in b for b in blocks)
        assert all("plain text" not in b for b in blocks)

    def test_dedupe_identical_blocks(self):
        html = """
        <pre><code class="language-graphql">type X { y: Int }</code></pre>
        <pre><code class="language-graphql">type X { y: Int }</code></pre>
        """
        blocks = extract_code_blocks(html)
        assert len(blocks) == 1

    def test_empty_html(self):
        assert extract_code_blocks("") == []
        assert extract_code_blocks(None) == []


# =============================================================================
# Doc parser — SDL
# =============================================================================


class TestParseSdl:
    def test_parses_query_and_mutation_types(self):
        sdl = """
        type Query {
          hello: String
          order(id: ID!): Order
        }
        type Mutation {
          orderUpdate(input: OrderInput!): OrderUpdatePayload
        }
        type Order { id: ID! name: String! }
        """
        r = parse_sdl(sdl)
        assert r.query_type_name == "Query"
        assert r.mutation_type_name == "Mutation"
        names = {f.name for f in r.queries}
        assert names == {"hello", "order"}
        order_field = next(f for f in r.queries if f.name == "order")
        assert order_field.return_type.name == "Order"
        assert order_field.args[0].name == "id"
        assert order_field.args[0].required is True

    def test_parses_enum(self):
        sdl = """
        enum OrderStatus {
          OPEN
          CLOSED
          # comment line
          CANCELLED
        }
        """
        r = parse_sdl(sdl)
        assert "OrderStatus" in r.enums
        assert set(r.enums["OrderStatus"]) == {"OPEN", "CLOSED", "CANCELLED"}

    def test_parses_scalars(self):
        sdl = """
        scalar Money
        scalar DateTime
        scalar URL
        """
        r = parse_sdl(sdl)
        assert set(r.custom_scalars) == {"Money", "DateTime", "URL"}

    def test_parses_input(self):
        sdl = """
        input OrderInput {
          id: ID!
          quantity: Int
        }
        """
        r = parse_sdl(sdl)
        assert "OrderInput" in r.types
        assert r.types["OrderInput"].kind == "INPUT_OBJECT"

    def test_field_with_default_value_in_args(self):
        sdl = """
        type Query {
          orders(first: Int = 10, after: String): OrderConnection!
        }
        """
        r = parse_sdl(sdl)
        f = next(x for x in r.queries if x.name == "orders")
        first_arg = next(a for a in f.args if a.name == "first")
        assert first_arg.default_value == "10"

    def test_list_and_non_null_in_return(self):
        sdl = """
        type Query {
          ids: [ID!]!
          maybeIds: [ID]
        }
        """
        r = parse_sdl(sdl)
        ids_field = next(f for f in r.queries if f.name == "ids")
        assert ids_field.return_type.is_list is True
        assert ids_field.return_type.required_top_level is True
        assert ids_field.return_type.name == "ID"

        maybe = next(f for f in r.queries if f.name == "maybeIds")
        assert maybe.return_type.is_list is True
        assert maybe.return_type.required_top_level is False


class TestParseSdlType:
    @pytest.mark.parametrize("input_str,base,is_list,required", [
        ("String", "String", False, False),
        ("ID!", "ID", False, True),
        ("[Order]", "Order", True, False),
        ("[Order!]", "Order", True, False),
        ("[Order!]!", "Order", True, True),
        ("[[String!]!]!", "String", True, True),
    ])
    def test_round_trip(self, input_str, base, is_list, required):
        ref = _parse_sdl_type(input_str)
        assert ref.name == base
        assert ref.is_list == is_list
        assert ref.required_top_level == required


# =============================================================================
# Doc parser — operation extraction from examples
# =============================================================================


class TestOperationExtraction:
    def test_simple_query(self):
        text = "query getOrder($id: ID!) { order(id: $id) { id name } }"
        ops = extract_operations_from_examples(text)
        assert len(ops) == 1
        assert ops[0].name == "order"
        assert ops[0].args[0].name == "id"
        assert ops[0].args[0].type_ref.display == "ID!"
        assert ops[0].args[0].required is True

    def test_mutation(self):
        text = "mutation upd($input: OrderInput!) { orderUpdate(input: $input) { id } }"
        ops = extract_operations_from_examples(text)
        assert len(ops) == 1
        assert ops[0].name == "orderUpdate"

    def test_dedupe_repeated_in_doc(self):
        text = """
        query a { foo { id } }
        query b { foo { id } }
        """
        ops = extract_operations_from_examples(text)
        # Same operation field "foo" twice → emitted once
        assert len(ops) == 1
        assert ops[0].name == "foo"

    def test_no_operations_in_text(self):
        ops = extract_operations_from_examples("just regular prose")
        assert ops == []


# =============================================================================
# parse_html_docs end-to-end
# =============================================================================


SHOPIFY_FRAGMENT = """
<html><body>
<h1>order query</h1>

<pre><code class="language-graphql">type Query {
  order(id: ID!): Order
  orders(first: Int): [Order!]!
}

type Order {
  id: ID!
  name: String!
}

scalar Money

enum OrderStatus { OPEN CLOSED }
</code></pre>

<h2>Example</h2>
<pre><code class="language-graphql">query getOrder($id: ID!) {
  order(id: $id) {
    id
    name
  }
}</code></pre>

<pre><code class="language-graphql">mutation { orderUpdate(input: { id: "x" }) { id } }</code></pre>
</body></html>
"""


class TestParseHtmlDocs:
    def test_real_fragment_yields_full_result(self):
        r = parse_html_docs(SHOPIFY_FRAGMENT)

        # SDL types found
        assert "Order" in r.types
        assert r.query_type_name == "Query"

        # Queries from SDL
        names = {f.name for f in r.queries}
        assert "order" in names
        assert "orders" in names

        # Custom scalar
        assert "Money" in r.custom_scalars

        # Enum
        assert "OrderStatus" in r.enums

        # Mutation extracted from example block (no SDL Mutation type)
        # - This confirms operation-only block augmentation works
        all_op_names = names | {f.name for f in r.mutations}
        assert "orderUpdate" in all_op_names

    def test_empty_html(self):
        r = parse_html_docs("")
        assert r.queries == []
        assert r.types == {}

    def test_html_with_only_examples_no_sdl(self):
        # Only example queries — no canonical SDL anchor. Operations must
        # NOT be promoted to the result, because example queries on a docs
        # page might be tutorial fixtures (e.g. Contentful's
        # `lessonCollection` / `germanUser` patterns) rather than the
        # API's real queryable surface. Without a `type Query|Mutation|
        # Subscription {` or `schema {` anchor proving the page documents
        # the actual schema, committing these names would ship a connector
        # with hallucinated operations.
        html = """<pre><code class="language-graphql">
        query foo { bar { id } }
        </code></pre>"""
        r = parse_html_docs(html)
        assert not r.queries, (
            "example-only blocks without an SDL anchor must not produce operations"
        )

    def test_html_with_only_sdl_no_examples(self):
        html = """<pre><code class="language-graphql">
        type Query { hello: String }
        </code></pre>"""
        r = parse_html_docs(html)
        assert r.query_type_name == "Query"
        assert {f.name for f in r.queries} == {"hello"}

    def test_html_with_sdl_anchor_plus_examples(self):
        # When a canonical Query/Mutation anchor IS present alongside
        # example queries, the examples should be admitted as operations.
        # This preserves the "promote examples when the page is provably
        # documenting the real schema" path.
        html = """<pre><code class="language-graphql">
        type Query { hello: String }
        </code></pre>
        <pre><code class="language-graphql">
        query foo { bar { id } }
        </code></pre>"""
        r = parse_html_docs(html)
        names = {f.name for f in r.queries}
        assert "hello" in names
        assert "bar" in names
