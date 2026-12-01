"""
GraphQL introspection — deterministic schema extraction.

Two paths:
  1. Live: POST a `__schema` query to a GraphQL endpoint and parse the JSON
     response into typed objects.
  2. Static: parse a pre-fetched introspection JSON (e.g., from a fixture
     or a vendor's published schema).

The shape of `IntrospectionResult` is consumed by:
  - Architect (Phase 5): turns operations into OperationConfig + GraphQLOperation
  - Discoverer (Phase 4): emits operation lists into the GenerationContract
  - QA (Phase 7): validates query templates against types

Custom scalars are mapped to ParameterType so generated connector code carries
correct argument types (e.g., Shopify `Money` → string, `BigInt` → string).

VERSION: 1.0.0
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from src.utils.spec_limits import SpecRefusedError, parse_spec, read_capped
from utils.pinned_dns import pinned_async_client

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Standard introspection queries
# ---------------------------------------------------------------------------

# Full schema query — handles 7 levels of type-ref nesting (covers
# `[[[Type!]!]!]!` and beyond, which is more than any real-world API).
FULL_INTROSPECTION_QUERY = """
query IntrospectionQuery {
  __schema {
    queryType { name }
    mutationType { name }
    subscriptionType { name }
    types {
      kind
      name
      description
      fields(includeDeprecated: true) {
        name
        description
        args {
          name
          description
          type { ...TypeRef }
          defaultValue
        }
        type { ...TypeRef }
        isDeprecated
        deprecationReason
      }
      inputFields {
        name
        description
        type { ...TypeRef }
        defaultValue
      }
      enumValues(includeDeprecated: true) {
        name
        isDeprecated
        deprecationReason
      }
      interfaces { name }
      possibleTypes { name }
    }
  }
}

fragment TypeRef on __Type {
  kind
  name
  ofType {
    kind
    name
    ofType {
      kind
      name
      ofType {
        kind
        name
        ofType {
          kind
          name
          ofType {
            kind
            name
            ofType {
              kind
              name
              ofType { kind name }
            }
          }
        }
      }
    }
  }
}
"""

# Minimal fallback — for APIs that limit introspection depth or block the
# full query. Pulls operation names + immediate arg/return-type names.
MINIMAL_INTROSPECTION_QUERY = """
{
  __schema {
    queryType {
      name
      fields {
        name
        args { name type { name kind ofType { name kind } } }
        type { name kind ofType { name kind } }
      }
    }
    mutationType {
      name
      fields {
        name
        args { name type { name kind ofType { name kind } } }
        type { name kind ofType { name kind } }
      }
    }
  }
}
"""


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------

# GraphQL type kinds we care about
KIND_NON_NULL = "NON_NULL"
KIND_LIST = "LIST"
KIND_SCALAR = "SCALAR"
KIND_OBJECT = "OBJECT"
KIND_ENUM = "ENUM"
KIND_INTERFACE = "INTERFACE"
KIND_UNION = "UNION"
KIND_INPUT_OBJECT = "INPUT_OBJECT"

# Built-in scalars per GraphQL spec
BUILTIN_SCALARS = {"Int", "Float", "String", "Boolean", "ID"}

# Common custom-scalar → Python/ParameterType mapping. Vendors not listed
# here default to STRING (the safest passthrough).
CUSTOM_SCALAR_TYPE_MAP: Dict[str, str] = {
    # Shopify
    "Money": "string",
    "DateTime": "string",
    "Date": "string",
    "URL": "string",
    "HTML": "string",
    "FormattedString": "string",
    "JSON": "object",
    "BigInt": "string",          # often beyond JS safe-integer range
    "Decimal": "string",
    "UnsignedInt64": "string",
    # GitHub
    "URI": "string",
    "GitObjectID": "string",
    "GitTimestamp": "string",
    "X509Certificate": "string",
    # Linear
    "TimelessDate": "string",
    "UUID": "string",
    # Generic
    "Long": "string",
    "BigDecimal": "string",
}


@dataclass(frozen=True)
class TypeRef:
    """Resolved GraphQL type reference: base name + display string + kind.

    `display` carries the wrapped form (e.g. '[Order!]!').
    `name` is the unwrapped base (e.g. 'Order').
    `required_top_level` indicates the outermost wrapping was NON_NULL.
    `is_list` is True if any LIST wrapper was present.
    """
    name: str
    display: str
    kind: str
    required_top_level: bool = False
    is_list: bool = False


@dataclass
class GraphQLArgument:
    name: str
    type_ref: TypeRef
    description: str = ""
    default_value: Optional[str] = None

    @property
    def required(self) -> bool:
        return self.type_ref.required_top_level


@dataclass
class GraphQLField:
    name: str
    return_type: TypeRef
    args: List[GraphQLArgument] = field(default_factory=list)
    description: str = ""
    deprecated: bool = False
    deprecation_reason: str = ""


@dataclass
class GraphQLTypeDef:
    name: str
    kind: str
    fields: List[GraphQLField] = field(default_factory=list)
    enum_values: List[str] = field(default_factory=list)
    description: str = ""


@dataclass
class IntrospectionResult:
    query_type_name: Optional[str] = None
    mutation_type_name: Optional[str] = None
    subscription_type_name: Optional[str] = None

    queries: List[GraphQLField] = field(default_factory=list)
    mutations: List[GraphQLField] = field(default_factory=list)
    subscriptions: List[GraphQLField] = field(default_factory=list)

    types: Dict[str, GraphQLTypeDef] = field(default_factory=dict)
    custom_scalars: List[str] = field(default_factory=list)
    enums: Dict[str, List[str]] = field(default_factory=dict)

    @property
    def total_operations(self) -> int:
        return len(self.queries) + len(self.mutations) + len(self.subscriptions)

    def all_operations(self) -> List[Tuple[str, GraphQLField]]:
        """Operations as (root_kind, field) pairs in a stable order."""
        out: List[Tuple[str, GraphQLField]] = []
        out.extend(("query", f) for f in self.queries)
        out.extend(("mutation", f) for f in self.mutations)
        out.extend(("subscription", f) for f in self.subscriptions)
        return out


# ---------------------------------------------------------------------------
# Type-ref unwrapping
# ---------------------------------------------------------------------------


def _unwrap_type_ref(raw: Optional[Dict[str, Any]]) -> TypeRef:
    """Walk a GraphQL TypeRef chain and produce a canonical (name, display).

    Raw shape (per GraphQL spec):
      {kind: NON_NULL|LIST|SCALAR|OBJECT|...,
       name: str|null,
       ofType: {...} | null}

    Display rules:
      OBJECT 'Order'                              → 'Order'
      NON_NULL of OBJECT 'Order'                  → 'Order!'
      LIST of NON_NULL of OBJECT 'Order'          → '[Order!]'
      NON_NULL of LIST of NON_NULL OBJECT 'Order' → '[Order!]!'
    """
    if not isinstance(raw, dict):
        return TypeRef(name="", display="", kind="")

    required_top_level = False
    is_list = False

    def _build(node: Dict[str, Any], top: bool = True) -> str:
        nonlocal required_top_level, is_list
        kind = (node.get("kind") or "").upper()
        if kind == KIND_NON_NULL:
            inner = node.get("ofType") or {}
            inner_str = _build(inner, top=False)
            if top:
                required_top_level = True
            return f"{inner_str}!"
        if kind == KIND_LIST:
            is_list = True
            inner = node.get("ofType") or {}
            inner_str = _build(inner, top=False)
            return f"[{inner_str}]"
        return node.get("name") or ""

    display = _build(raw, top=True)

    # Find the innermost named type
    cur = raw
    while True:
        if not isinstance(cur, dict):
            break
        nxt = cur.get("ofType")
        if nxt is None or not isinstance(nxt, dict):
            break
        cur = nxt
    base_name = (cur.get("name") if isinstance(cur, dict) else "") or ""
    base_kind = (cur.get("kind") if isinstance(cur, dict) else "") or ""

    return TypeRef(
        name=base_name,
        display=display,
        kind=base_kind.upper(),
        required_top_level=required_top_level,
        is_list=is_list,
    )


# ---------------------------------------------------------------------------
# Static parser (introspection JSON → IntrospectionResult)
# ---------------------------------------------------------------------------


def parse_introspection(raw: Dict[str, Any]) -> IntrospectionResult:
    """Parse a raw introspection result envelope.

    Accepts either the `data.__schema` envelope OR the `__schema` body
    directly — we'll figure it out.
    """
    if not isinstance(raw, dict):
        raise ValueError("introspection payload must be a dict")

    # Unwrap common envelopes
    schema = raw
    if "data" in schema and isinstance(schema["data"], dict):
        schema = schema["data"]
    if "__schema" in schema and isinstance(schema["__schema"], dict):
        schema = schema["__schema"]

    if not isinstance(schema, dict):
        raise ValueError("could not locate __schema in introspection payload")

    qt = (schema.get("queryType") or {}).get("name")
    mt = (schema.get("mutationType") or {}).get("name")
    st = (schema.get("subscriptionType") or {}).get("name")

    types_by_name: Dict[str, GraphQLTypeDef] = {}
    custom_scalars: List[str] = []
    enums: Dict[str, List[str]] = {}

    for tdef in schema.get("types") or []:
        if not isinstance(tdef, dict):
            continue
        name = tdef.get("name")
        kind = (tdef.get("kind") or "").upper()
        if not name or name.startswith("__"):
            # Skip introspection meta-types
            continue

        fields: List[GraphQLField] = []
        for fraw in tdef.get("fields") or []:
            if not isinstance(fraw, dict):
                continue
            fields.append(_parse_field(fraw))

        enum_vals: List[str] = []
        if kind == KIND_ENUM:
            for ev in tdef.get("enumValues") or []:
                if isinstance(ev, dict) and ev.get("name"):
                    enum_vals.append(ev["name"])

        td = GraphQLTypeDef(
            name=name,
            kind=kind,
            fields=fields,
            enum_values=enum_vals,
            description=str(tdef.get("description") or ""),
        )
        types_by_name[name] = td

        if kind == KIND_SCALAR and name not in BUILTIN_SCALARS:
            custom_scalars.append(name)
        if kind == KIND_ENUM and enum_vals:
            enums[name] = enum_vals

    queries = list(types_by_name.get(qt, GraphQLTypeDef(name=qt or "Query", kind=KIND_OBJECT)).fields) if qt else []
    mutations = list(types_by_name.get(mt, GraphQLTypeDef(name=mt or "Mutation", kind=KIND_OBJECT)).fields) if mt else []
    subscriptions = list(types_by_name.get(st, GraphQLTypeDef(name=st or "Subscription", kind=KIND_OBJECT)).fields) if st else []

    return IntrospectionResult(
        query_type_name=qt,
        mutation_type_name=mt,
        subscription_type_name=st,
        queries=queries,
        mutations=mutations,
        subscriptions=subscriptions,
        types=types_by_name,
        custom_scalars=custom_scalars,
        enums=enums,
    )


def _parse_field(raw: Dict[str, Any]) -> GraphQLField:
    args: List[GraphQLArgument] = []
    for araw in raw.get("args") or []:
        if not isinstance(araw, dict):
            continue
        name = araw.get("name")
        if not name:
            continue
        args.append(GraphQLArgument(
            name=name,
            type_ref=_unwrap_type_ref(araw.get("type")),
            description=str(araw.get("description") or ""),
            default_value=araw.get("defaultValue"),
        ))

    return GraphQLField(
        name=raw.get("name", ""),
        return_type=_unwrap_type_ref(raw.get("type")),
        args=args,
        description=str(raw.get("description") or ""),
        deprecated=bool(raw.get("isDeprecated", False)),
        deprecation_reason=str(raw.get("deprecationReason") or ""),
    )


# ---------------------------------------------------------------------------
# Live probe
# ---------------------------------------------------------------------------


def _httpx():
    try:
        import httpx  # type: ignore
        return httpx
    except ImportError:
        return None


@dataclass
class IntrospectionProbeResult:
    success: bool
    result: Optional[IntrospectionResult] = None
    error: Optional[str] = None
    fallback_used: bool = False
    # Raw introspection payload ({"data": {"__schema": {...}}}) so callers can
    # persist it across a session-store round-trip and later re-`parse_introspection`
    # to recover full per-type field info (needed for type-correct query shapes).
    raw: Optional[Dict[str, Any]] = None


async def introspect(
    endpoint: str,
    headers: Optional[Dict[str, str]] = None,
    timeout_seconds: float = 15.0,
) -> IntrospectionProbeResult:
    """Probe a live GraphQL endpoint with the full query, falling back to a
    minimal query if the full one is rejected (rate-limited or capped depth).

    The answer is read with the spec limits (``src/utils/spec_limits.py``): a
    schema too large to read, or whose parse would not fit in the memory free
    now, raises SpecRefusedError — at once, without the minimal query, which is
    for a server that will not answer the full one. Any other failure is
    returned as an IntrospectionProbeResult.
    """
    if not endpoint:
        return IntrospectionProbeResult(success=False, error="empty endpoint")

    httpx = _httpx()
    if httpx is None:
        return IntrospectionProbeResult(success=False, error="httpx not available")

    async def _post(query: str) -> Tuple[bool, Any, Optional[str]]:
        try:
            async with pinned_async_client(httpx, timeout=timeout_seconds) as client:
                async with client.stream(
                    "POST",
                    endpoint,
                    json={"query": query},
                    headers=headers or {},
                ) as resp:
                    if resp.status_code != 200:
                        return False, None, f"http {resp.status_code}"
                    text = await read_capped(resp, source_url=endpoint)
        except SpecRefusedError:
            raise
        except Exception as e:
            return False, None, f"network: {e}"

        try:
            payload = await parse_spec(text, json.loads, source_url=endpoint)
        except SpecRefusedError:
            raise
        except Exception as e:
            return False, None, f"invalid json: {e}"

        # GraphQL error envelope
        if isinstance(payload, dict) and payload.get("errors"):
            errs = payload.get("errors") or []
            msg = "; ".join(str(e.get("message") or "") for e in errs[:3] if isinstance(e, dict))
            return False, payload, f"graphql errors: {msg}"

        return True, payload, None

    # Try full query first
    ok, payload, err = await _post(FULL_INTROSPECTION_QUERY)
    if ok:
        try:
            return IntrospectionProbeResult(
                success=True, result=parse_introspection(payload), raw=payload,
            )
        except Exception as e:
            logger.warning("full introspection parse failed: %s", e)

    # Fall back to minimal
    ok, payload, err2 = await _post(MINIMAL_INTROSPECTION_QUERY)
    if ok:
        try:
            return IntrospectionProbeResult(
                success=True,
                result=parse_introspection(payload),
                raw=payload,
                fallback_used=True,
            )
        except Exception as e:
            return IntrospectionProbeResult(
                success=False,
                error=f"minimal parse failed: {e}",
                fallback_used=True,
            )

    return IntrospectionProbeResult(
        success=False,
        error=err2 or err or "unknown",
        fallback_used=True,
    )


# ---------------------------------------------------------------------------
# Custom scalar helper
# ---------------------------------------------------------------------------


def map_scalar_to_param_type(scalar_name: str) -> str:
    """Map a GraphQL scalar name to a `ParameterType` value.

    Returns one of: 'string', 'integer', 'float', 'boolean', 'object'.
    Unknown scalars default to 'string' (safest passthrough).
    """
    if scalar_name in BUILTIN_SCALARS:
        return {
            "Int": "integer",
            "Float": "float",
            "String": "string",
            "Boolean": "boolean",
            "ID": "string",
        }[scalar_name]

    return CUSTOM_SCALAR_TYPE_MAP.get(scalar_name, "string")
