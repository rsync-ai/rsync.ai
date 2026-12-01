"""Losslessness tests for slim_openapi_spec().

slim_openapi_spec strips illustrative ``example``/``examples`` PAYLOADS from a
parsed spec so large real-world specs stay light. It must be LOSSLESS for the
deterministic generator: every path/method/parameter/schema/security fact the
parser reads survives, and it must NEVER corrupt a schema that happens to have a
property literally named ``example``.
"""
from __future__ import annotations

import copy
import os
import sys

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from utils.openapi_discovery import slim_openapi_spec, parse_openapi_spec  # noqa: E402
import json  # noqa: E402


def _spec_with_examples() -> dict:
    """An OpenAPI 3.x spec exercising every position slim touches."""
    return {
        "openapi": "3.0.3",
        "info": {"title": "Demo", "version": "1.0"},
        "servers": [{"url": "https://api.demo.test"}],
        "paths": {
            "/widgets": {
                "parameters": [
                    {"name": "shared", "in": "query", "example": "SHARED-EX",
                     "schema": {"type": "string"}},
                ],
                "get": {
                    "operationId": "listWidgets",
                    "parameters": [
                        {"name": "limit", "in": "query", "example": 25,
                         "examples": {"a": {"value": 1}},
                         "schema": {"type": "integer"}},
                    ],
                    "responses": {
                        "200": {
                            "description": "ok",
                            "headers": {
                                "X-Total": {"example": "999",
                                            "schema": {"type": "integer"}},
                            },
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/Widget"},
                                    "example": {"id": 1, "name": "big"},
                                    "examples": {"one": {"value": {"id": 1}}},
                                }
                            },
                        }
                    },
                },
                "post": {
                    "operationId": "createWidget",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/Widget"},
                                "example": {"name": "new"},
                            }
                        }
                    },
                    "responses": {"201": {"description": "created"}},
                },
            },
        },
        "components": {
            "schemas": {
                "Widget": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "name": {"type": "string"},
                        # A property LITERALLY named "example" — real contract
                        # data, must survive.
                        "example": {"type": "string", "description": "a field"},
                        # A JSON-Schema-level example keyword inside the schema —
                        # we intentionally DO NOT descend here, so it may remain;
                        # that is acceptable (schemas are small + parser-read).
                    },
                },
            },
            "examples": {
                "WidgetSample": {"value": {"id": 7}},
            },
            "securitySchemes": {
                "ApiKey": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
            },
        },
    }


def _op_methods(spec: dict):
    out = []
    for p, item in (spec.get("paths") or {}).items():
        for m in item:
            if m.lower() in ("get", "put", "post", "delete", "options", "head", "patch", "trace"):
                out.append((p, m))
    return sorted(out)


def test_media_type_examples_stripped():
    slim = slim_openapi_spec(_spec_with_examples())
    resp_media = slim["paths"]["/widgets"]["get"]["responses"]["200"]["content"]["application/json"]
    assert "example" not in resp_media
    assert "examples" not in resp_media
    req_media = slim["paths"]["/widgets"]["post"]["requestBody"]["content"]["application/json"]
    assert "example" not in req_media
    # The schema reference the parser reads is untouched.
    assert resp_media["schema"] == {"$ref": "#/components/schemas/Widget"}


def test_parameter_and_header_examples_stripped():
    slim = slim_openapi_spec(_spec_with_examples())
    op_param = slim["paths"]["/widgets"]["get"]["parameters"][0]
    assert "example" not in op_param and "examples" not in op_param
    assert op_param["schema"] == {"type": "integer"}  # schema kept
    path_param = slim["paths"]["/widgets"]["parameters"][0]
    assert "example" not in path_param
    hdr = slim["paths"]["/widgets"]["get"]["responses"]["200"]["headers"]["X-Total"]
    assert "example" not in hdr and hdr["schema"] == {"type": "integer"}


def test_components_examples_removed_but_schemas_kept():
    slim = slim_openapi_spec(_spec_with_examples())
    assert "examples" not in slim["components"]
    assert "Widget" in slim["components"]["schemas"]
    assert "securitySchemes" in slim["components"]


def test_schema_property_named_example_is_preserved():
    """The corruption trap: a schema property called 'example' is real data."""
    slim = slim_openapi_spec(_spec_with_examples())
    props = slim["components"]["schemas"]["Widget"]["properties"]
    assert "example" in props, "schema property named 'example' was wrongly stripped"
    assert props["example"] == {"type": "string", "description": "a field"}
    assert set(props) == {"id", "name", "example"}


def test_all_endpoints_and_operations_preserved():
    original = _spec_with_examples()
    slim = slim_openapi_spec(original)
    assert _op_methods(slim) == _op_methods(original)
    assert slim["paths"]["/widgets"]["get"]["operationId"] == "listWidgets"
    assert slim["paths"]["/widgets"]["post"]["operationId"] == "createWidget"


def test_idempotent():
    once = slim_openapi_spec(_spec_with_examples())
    twice = slim_openapi_spec(once)
    assert once == twice


def test_does_not_mutate_input():
    original = _spec_with_examples()
    snapshot = copy.deepcopy(original)
    slim_openapi_spec(original)
    assert original == snapshot, "slim_openapi_spec mutated its input"


def test_non_dict_returned_unchanged():
    assert slim_openapi_spec(None) is None
    assert slim_openapi_spec("not a spec") == "not a spec"
    assert slim_openapi_spec([]) == []


def test_swagger2_examples_stripped():
    swagger2 = {
        "swagger": "2.0",
        "info": {"title": "S2", "version": "1"},
        "host": "api.s2.test",
        "basePath": "/v1",
        "paths": {
            "/things": {
                "get": {
                    "operationId": "listThings",
                    "parameters": [
                        {"name": "q", "in": "query", "type": "string", "x-example": "hi"},
                    ],
                    "responses": {
                        "200": {
                            "description": "ok",
                            "examples": {"application/json": [{"id": 1}]},
                            "schema": {"type": "array"},
                        }
                    },
                }
            }
        },
    }
    slim = slim_openapi_spec(swagger2)
    # Swagger-2 response-level `examples` sits directly on the response object.
    assert "examples" not in slim["paths"]["/things"]["get"]["responses"]["200"]
    # The response schema (what the parser reads) survives.
    assert slim["paths"]["/things"]["get"]["responses"]["200"]["schema"] == {"type": "array"}


def test_end_to_end_parse_unaffected_by_slim():
    """parse_openapi_spec (which now calls slim internally) still extracts the
    same endpoints/security whether or not the spec carried examples."""
    spec = _spec_with_examples()
    with_examples = parse_openapi_spec(json.dumps(spec))

    stripped = copy.deepcopy(spec)
    # manually remove the same example spots to compare
    stripped["paths"]["/widgets"]["get"]["responses"]["200"]["content"]["application/json"].pop("example", None)
    stripped["paths"]["/widgets"]["get"]["responses"]["200"]["content"]["application/json"].pop("examples", None)
    without_examples = parse_openapi_spec(json.dumps(stripped))

    assert with_examples.success and without_examples.success
    assert len(with_examples.endpoints) == len(without_examples.endpoints)
    assert {e.path for e in with_examples.endpoints} == {e.path for e in without_examples.endpoints}
    assert ([(s.name, s.scheme_type) for s in with_examples.security_schemes]
            == [(s.name, s.scheme_type) for s in without_examples.security_schemes])
    # and the ApiKey scheme really was parsed (proves slim kept securitySchemes)
    assert any(s.name == "ApiKey" for s in with_examples.security_schemes)


def test_non_string_path_item_key_does_not_crash():
    """YAML coerces bareword keys (``on:`` -> True, ``200:`` -> int). slim must
    skip non-string path-item keys like the parser does, not call .lower() on
    them and crash (regression: adversarial review, openapi_discovery.py)."""
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "y", "version": "1"},
        "paths": {
            "/x": {
                True: {"description": "yaml 'on:' -> True, not a method"},
                200: {"description": "numeric key"},
                "get": {
                    "operationId": "getX",
                    "responses": {"200": {"description": "ok", "content": {
                        "application/json": {"schema": {"type": "object"},
                                             "example": {"a": 1}}}}},
                },
            }
        },
    }
    slim = slim_openapi_spec(spec)  # must NOT raise AttributeError
    assert "get" in slim["paths"]["/x"]
    media = slim["paths"]["/x"]["get"]["responses"]["200"]["content"]["application/json"]
    assert "example" not in media and media["schema"] == {"type": "object"}
    # non-string keys are left untouched (slim skips, never drops them)
    assert True in slim["paths"]["/x"] and 200 in slim["paths"]["/x"]


def test_parse_openapi_spec_yaml_bool_key_no_crash():
    """End-to-end (the exact adversarial repro): a YAML spec with an ``on:``
    path-item key parsed fine pre-slim and must still parse now."""
    yaml_spec = (
        "openapi: 3.0.3\n"
        "info: {title: y, version: \"1\"}\n"
        "servers: [{url: 'https://api.y.test'}]\n"
        "paths:\n"
        "  /x:\n"
        "    on:\n"
        "      description: not a method\n"
        "    get:\n"
        "      operationId: getX\n"
        "      responses:\n"
        "        \"200\": {description: ok}\n"
    )
    result = parse_openapi_spec(yaml_spec)
    assert result.success, f"parse failed: {result.error}"
    assert any(e.path == "/x" for e in result.endpoints)


def test_slim_shrinks_example_heavy_spec():
    """A spec dominated by examples shrinks materially; a spec with none is a
    no-op (endpoints identical either way)."""
    heavy = _spec_with_examples()
    # inflate the response example to simulate a Stripe-class payload
    big = {"blob": "x" * 50_000}
    heavy["paths"]["/widgets"]["get"]["responses"]["200"]["content"]["application/json"]["example"] = big
    before = len(json.dumps(heavy))
    after = len(json.dumps(slim_openapi_spec(heavy)))
    assert after < before - 40_000
