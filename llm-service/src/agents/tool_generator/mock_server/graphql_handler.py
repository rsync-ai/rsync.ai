"""
GraphQL mock handler — builds a FastAPI app that serves a generated
ConnectorSpec.

The handler responds to POST against the GraphQL endpoint path with:
  - Introspection (`__schema` queries) → synthesised schema document built
    from spec.metadata.custom_scalars/enums + the registered operations.
  - Registered operations → canned `data` payload (hash-stable per op).
  - Unknown operations → `{ "errors": [{"message": "operation 'X' not registered"}] }`

Used by:
  - QA validator (Phase 7): runs generated connector against this mock to
    confirm the wire format is correct end-to-end.
  - Integration tests: drop-in replacement for a real GraphQL endpoint.

Chaos mode injects `errors[]` envelopes at a configurable rate to verify
the connector handles GraphQL error responses correctly.

VERSION: 1.0.0
"""

from __future__ import annotations

import logging
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from schemas.spec import ConnectorSpec, GraphQLOperationType, OperationConfig

logger = logging.getLogger(__name__)


# Regex for `field_name(args)` at the start of a selection set
_OP_FIELD_RE = re.compile(r"\b(query|mutation|subscription)\b[^{]*\{\s*(\w+)", re.IGNORECASE)
_INTROSPECTION_TOKEN_RE = re.compile(r"\b__schema\b|\b__type\b|\b__typename\b")


@dataclass
class GraphQLChaosConfig:
    """Test-time injection of failure modes."""
    error_rate: float = 0.0           # 0..1 probability of `errors[]` envelope
    latency_ms_min: int = 0           # baseline added latency
    latency_ms_max: int = 0
    null_data_rate: float = 0.0       # probability of `{"data": null}` response


@dataclass
class GraphQLHandlerStats:
    """Live counters for tests/inspection."""
    total_requests: int = 0
    introspection_requests: int = 0
    operation_calls: Dict[str, int] = field(default_factory=dict)
    error_responses: int = 0


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def build_graphql_app(
    spec: ConnectorSpec,
    *,
    chaos: Optional[GraphQLChaosConfig] = None,
    operation_responses: Optional[Dict[str, Any]] = None,
) -> "GraphQLMock":
    """Construct a FastAPI mock from a ConnectorSpec.

    `operation_responses` lets tests pin specific responses by operation
    name (the snake_case spec name). Unspecified operations get an
    auto-synthesized response based on `return_type`.
    """
    if str(getattr(spec.protocol, "value", spec.protocol)).lower() != "graphql":
        raise ValueError("build_graphql_app requires a GraphQL spec")

    return GraphQLMock(
        spec=spec,
        chaos=chaos or GraphQLChaosConfig(),
        pinned_responses=operation_responses or {},
    )


# ---------------------------------------------------------------------------
# GraphQLMock implementation
# ---------------------------------------------------------------------------


class GraphQLMock:
    """FastAPI-backed GraphQL mock for connector validation."""

    def __init__(
        self,
        spec: ConnectorSpec,
        *,
        chaos: GraphQLChaosConfig,
        pinned_responses: Dict[str, Any],
    ) -> None:
        self.spec = spec
        self.chaos = chaos
        self.pinned_responses = dict(pinned_responses)
        self.stats = GraphQLHandlerStats()

        # Precompute the operation registry: graphql_name (camelCase) → OperationConfig
        self._ops_by_graphql_name: Dict[str, OperationConfig] = {}
        self._ops_by_snake_name: Dict[str, OperationConfig] = {}
        for op in spec.operations:
            if op.graphql is None:
                continue
            self._ops_by_graphql_name[op.graphql.operation_name] = op
            self._ops_by_snake_name[op.name] = op

        # Resolve the path the connector will POST to. spec.base_url may be
        # a full URL with placeholders; we serve at /<path> and the connector
        # tests its endpoint substitution against ours.
        path = self._endpoint_path(spec.base_url or "/graphql")
        self.endpoint_path = path

        self.app = FastAPI(title=f"GraphQL Mock: {spec.name}")
        self._register_routes()

    @staticmethod
    def _endpoint_path(base_url: str) -> str:
        """Extract the path portion of a base_url, defaulting to /graphql."""
        try:
            p = urlparse(base_url)
        except Exception:
            return "/graphql"
        path = p.path or "/graphql"
        # Replace `{placeholder}` segments with literal `*`-friendly form for
        # FastAPI: tests substitute the placeholder before posting.
        # We register the *literal* path-after-substitution here; the
        # connector's _resolve_endpoint will produce the same string.
        return path or "/graphql"

    # ----- Route registration ---------------------------------------------

    def _register_routes(self) -> None:
        @self.app.post(self.endpoint_path)
        async def graphql_post(request: Request):
            return await self._handle(request)

        # Catch-all so the connector hits a 404 only for genuinely wrong URLs
        @self.app.post("/{path:path}")
        async def graphql_post_catchall(request: Request, path: str):
            # Only intercept if the path looks GraphQL-ish; otherwise 404
            if path.endswith("graphql") or path.endswith("graphql.json"):
                return await self._handle(request)
            return JSONResponse(status_code=404, content={"error": "no such endpoint"})

        @self.app.get("/_mock/stats")
        async def stats():
            return {
                "total_requests": self.stats.total_requests,
                "introspection_requests": self.stats.introspection_requests,
                "operation_calls": dict(self.stats.operation_calls),
                "error_responses": self.stats.error_responses,
            }

    # ----- Request handler ------------------------------------------------

    async def _handle(self, request: Request) -> JSONResponse:
        self.stats.total_requests += 1

        # Latency injection
        if self.chaos.latency_ms_max > 0:
            import asyncio
            ms = random.randint(self.chaos.latency_ms_min, self.chaos.latency_ms_max)
            await asyncio.sleep(ms / 1000.0)

        try:
            payload = await request.json()
        except Exception:
            return JSONResponse(status_code=400, content={
                "errors": [{"message": "invalid JSON body"}],
            })

        if not isinstance(payload, dict):
            return JSONResponse(status_code=400, content={
                "errors": [{"message": "body must be a JSON object"}],
            })

        query = payload.get("query") or ""
        variables = payload.get("variables") or {}

        if not isinstance(query, str) or not query.strip():
            return JSONResponse(status_code=400, content={
                "errors": [{"message": "missing 'query' field"}],
            })

        # Chaos injection: errors envelope
        if self.chaos.error_rate > 0 and random.random() < self.chaos.error_rate:
            self.stats.error_responses += 1
            return JSONResponse(status_code=200, content={
                "errors": [{"message": "chaos: simulated server error"}],
            })

        # Chaos injection: null data
        if self.chaos.null_data_rate > 0 and random.random() < self.chaos.null_data_rate:
            return JSONResponse(status_code=200, content={"data": None})

        # Introspection?
        if _INTROSPECTION_TOKEN_RE.search(query):
            self.stats.introspection_requests += 1
            return JSONResponse(status_code=200, content=self._introspection_response(query))

        # Operation
        op_name = self._extract_operation_field(query)
        if not op_name:
            return JSONResponse(status_code=200, content={
                "errors": [{"message": "could not parse operation field name"}],
            })

        op_config = self._ops_by_graphql_name.get(op_name)
        if op_config is None:
            return JSONResponse(status_code=200, content={
                "errors": [{"message": f"operation '{op_name}' not registered"}],
            })

        self.stats.operation_calls[op_name] = self.stats.operation_calls.get(op_name, 0) + 1

        # Pinned response wins
        if op_config.name in self.pinned_responses:
            return JSONResponse(status_code=200, content={
                "data": {op_name: self.pinned_responses[op_config.name]},
            })

        # Synthesize a default response based on return_type
        synthesized = self._synthesize_response(op_config, variables)
        return JSONResponse(status_code=200, content={"data": {op_name: synthesized}})

    # ----- Helpers --------------------------------------------------------

    def _extract_operation_field(self, query: str) -> Optional[str]:
        """Return the first selection field name (e.g. 'order' from
        `query order($id: ID!) { order(id: $id) { id } }`)."""
        # Strip `query Name(...)` / `mutation Name(...)` header to find the
        # first opening brace, then read the next identifier.
        head = _OP_FIELD_RE.search(query)
        if head:
            return head.group(2)
        # Bare query body without keyword: `{ __typename }` — already handled
        return None

    def _synthesize_response(self, op: OperationConfig, variables: Dict[str, Any]) -> Any:
        """Generate a stub payload for an operation.

        Strategy:
          - If return_type starts with `[`, return a list with one element
          - If return_type ends with `Connection`, return Relay-style edges
          - Otherwise return a single object with `id`+`name` placeholders
        """
        if op.graphql is None:
            return {}
        rt = op.graphql.return_type or ""
        # Connection pattern
        if rt.endswith("Connection") or rt.endswith("Connection!"):
            return {
                "edges": [
                    {"node": {"id": "node-1", "name": "Mock 1"}},
                    {"node": {"id": "node-2", "name": "Mock 2"}},
                ],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            }
        # List pattern
        if rt.startswith("["):
            return [
                {"id": "item-1", "name": "Mock 1"},
                {"id": "item-2", "name": "Mock 2"},
            ]
        # Mutation payload pattern
        if op.graphql.operation_type == GraphQLOperationType.MUTATION:
            obj_name = rt.rstrip("!").split("Payload")[0].lower() or "object"
            return {obj_name: {"id": "mock-id"}, "userErrors": []}
        # Single-object default
        return {"id": "mock-id", "name": "Mock"}

    def _introspection_response(self, query: str) -> Dict[str, Any]:
        """Synthesize an introspection response from spec metadata.

        The mock doesn't ship a complete schema (we'd need full type
        synthesis); it ships the *operation signatures* so tools that just
        list available operations work. Tools that walk types will see a
        minimal shape with Query/Mutation roots populated.
        """
        # If only `__typename` is asked (no __schema / __type walking),
        # return a simple typename. Use word-boundary regex to avoid
        # matching `__type` as a substring of `__typename`.
        has_schema_walk = bool(re.search(r"\b__schema\b|\b__type\b", query))
        if "__typename" in query and not has_schema_walk:
            return {"data": {"__typename": "Query"}}

        query_fields = []
        mutation_fields = []
        for op in self.spec.operations:
            if op.graphql is None:
                continue
            kind = op.graphql.operation_type
            entry = {
                "name": op.graphql.operation_name,
                "description": op.description or "",
                "args": [
                    {"name": p.name, "type": {"name": p.type.value, "kind": "SCALAR", "ofType": None}}
                    for p in op.parameters
                ],
                "type": {
                    "kind": "OBJECT",
                    "name": op.graphql.return_type or "String",
                    "ofType": None,
                },
                "isDeprecated": False,
            }
            if kind == GraphQLOperationType.QUERY:
                query_fields.append(entry)
            elif kind == GraphQLOperationType.MUTATION:
                mutation_fields.append(entry)

        return {
            "data": {
                "__schema": {
                    "queryType": {"name": "Query"},
                    "mutationType": {"name": "Mutation"} if mutation_fields else None,
                    "subscriptionType": None,
                    "types": [
                        {"kind": "OBJECT", "name": "Query", "fields": query_fields},
                        {"kind": "OBJECT", "name": "Mutation", "fields": mutation_fields},
                    ],
                }
            }
        }
