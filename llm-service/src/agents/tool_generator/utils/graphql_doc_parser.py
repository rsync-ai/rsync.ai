"""
GraphQL documentation parser — fallback for when introspection is locked.

Many GraphQL APIs disable introspection in production for security. When that
happens, we extract operations and types from the published HTML docs:
  - <pre><code class="language-graphql">type Query { ... }</code></pre> blocks
  - <pre> blocks containing GraphQL queries / mutations
  - SDL (Schema Definition Language) fragments

Output shape mirrors `IntrospectionResult` so downstream consumers (Architect,
QA) don't need a separate code path.

This parser is regex-based and intentionally forgiving: GraphQL grammar in
docs is often partial (selection sets without trailing braces, etc.). When
that happens, we extract what we can and skip the rest.

VERSION: 1.0.0
"""

from __future__ import annotations

import logging
import re
from typing import Dict, List, Optional, Tuple

from utils.graphql_introspection import (
    KIND_ENUM,
    KIND_OBJECT,
    KIND_SCALAR,
    GraphQLArgument,
    GraphQLField,
    GraphQLTypeDef,
    IntrospectionResult,
    TypeRef,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# HTML extraction
# ---------------------------------------------------------------------------

# Common shapes for syntax-highlighted GraphQL blocks across docs sites.
_CODE_BLOCK_PATTERNS = (
    re.compile(
        r'<pre[^>]*>\s*<code[^>]*class="[^"]*language-graphql[^"]*"[^>]*>(.*?)</code>\s*</pre>',
        re.DOTALL | re.IGNORECASE,
    ),
    re.compile(
        r'<code[^>]*class="[^"]*language-graphql[^"]*"[^>]*>(.*?)</code>',
        re.DOTALL | re.IGNORECASE,
    ),
    re.compile(
        r'<pre[^>]*data-language="graphql"[^>]*>(.*?)</pre>',
        re.DOTALL | re.IGNORECASE,
    ),
)

_HTML_ENTITY_RE = re.compile(r"&(amp|lt|gt|quot|#x27|#39);")
_HTML_ENTITIES = {
    "amp": "&", "lt": "<", "gt": ">", "quot": '"',
    "#x27": "'", "#39": "'",
}
_TAG_RE = re.compile(r"<[^>]+>")


def _decode_entities(s: str) -> str:
    return _HTML_ENTITY_RE.sub(lambda m: _HTML_ENTITIES.get(m.group(1), m.group(0)), s)


def extract_code_blocks(html: str) -> List[str]:
    """Pull GraphQL code blocks out of HTML, decoding entities.

    Falls back to a permissive `<pre>...</pre>` scan when no language-tagged
    block is found AND the body looks like GraphQL (contains SDL keywords or
    a query/mutation header).
    """
    if not html:
        return []

    blocks: List[str] = []
    seen: set[str] = set()

    for pattern in _CODE_BLOCK_PATTERNS:
        for m in pattern.finditer(html):
            text = _TAG_RE.sub("", m.group(1))
            text = _decode_entities(text).strip()
            if text and text not in seen:
                seen.add(text)
                blocks.append(text)

    if blocks:
        return blocks

    # Permissive fallback: any <pre> whose contents look like GraphQL
    pre_re = re.compile(r"<pre[^>]*>(.*?)</pre>", re.DOTALL | re.IGNORECASE)
    for m in pre_re.finditer(html):
        body = _TAG_RE.sub("", m.group(1))
        body = _decode_entities(body).strip()
        if not body:
            continue
        if _looks_like_graphql(body) and body not in seen:
            seen.add(body)
            blocks.append(body)
    return blocks


_GRAPHQL_HEURISTIC_RE = re.compile(
    r"\b(?:query|mutation|subscription|type|fragment|scalar|interface|union|enum)\b",
    re.IGNORECASE,
)


def _looks_like_graphql(text: str) -> bool:
    if "{" not in text:
        return False
    return bool(_GRAPHQL_HEURISTIC_RE.search(text))


# ---------------------------------------------------------------------------
# SDL parsing
# ---------------------------------------------------------------------------

# `type Foo { ... }` or `type Foo implements Bar { ... }`
_SDL_TYPE_RE = re.compile(
    r"\btype\s+(\w+)(?:\s+implements\s+[\w\s&]+)?\s*\{([^{}]*(?:\{[^{}]*\}[^{}]*)*)\}",
    re.DOTALL,
)
_SDL_ENUM_RE = re.compile(r"\benum\s+(\w+)\s*\{([^{}]*)\}", re.DOTALL)
_SDL_SCALAR_RE = re.compile(r"\bscalar\s+(\w+)")
_SDL_INPUT_RE = re.compile(
    r"\binput\s+(\w+)\s*\{([^{}]*)\}",
    re.DOTALL,
)

# field with optional args + return type:
#   name: Type
#   name(arg: Type, arg2: Type = default): Type
_SDL_FIELD_RE = re.compile(
    r"^\s*(\w+)\s*"                       # field name
    r"(?:\(([^)]*)\))?\s*"                # optional args
    r":\s*([^\s,#]+(?:!|\s*\]\s*!?)?)\s*$",  # return type (greedy enough for [T!]!)
    re.MULTILINE,
)


def _parse_args(args_str: str) -> List[GraphQLArgument]:
    if not args_str.strip():
        return []
    out: List[GraphQLArgument] = []
    # Split on commas at depth 0 (don't break inside [...] or default values)
    parts: List[str] = []
    buf = []
    depth = 0
    for ch in args_str:
        if ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf).strip())

    for p in parts:
        if not p or ":" not in p:
            continue
        head, _, rest = p.partition(":")
        name = head.strip()
        # Default value (if any)
        default = None
        if "=" in rest:
            type_part, _, default = rest.partition("=")
            default = default.strip().strip(',') or None
        else:
            type_part = rest
        type_part = type_part.strip().rstrip(",").strip()
        if not name or not type_part:
            continue
        type_ref = _parse_sdl_type(type_part)
        out.append(GraphQLArgument(
            name=name,
            type_ref=type_ref,
            default_value=default,
        ))
    return out


def _parse_sdl_type(type_str: str) -> TypeRef:
    """Parse a literal SDL type expression like '[Order!]!' into TypeRef."""
    s = type_str.strip()
    display = s
    required = s.endswith("!")
    is_list = s.startswith("[") or s.startswith("[")
    # Walk inner text to find base name
    inner = s.strip("!")
    while inner.startswith("[") and inner.endswith("]"):
        is_list = True
        inner = inner[1:-1].strip().rstrip("!").strip()
    while inner.endswith("!"):
        inner = inner[:-1].strip()
    base = inner.strip()
    return TypeRef(
        name=base,
        display=display,
        kind="",                           # SDL parsing doesn't know kinds
        required_top_level=required,
        is_list=is_list,
    )


def parse_sdl(sdl_text: str) -> IntrospectionResult:
    """Parse Schema Definition Language text into an IntrospectionResult.

    Handles `type X { ... }`, `enum`, `scalar`, `input`. Subscriptions and
    interfaces are recorded as types but not as standalone operations (apps
    rarely document subscriptions in plain SDL anyway).
    """
    types: Dict[str, GraphQLTypeDef] = {}
    enums: Dict[str, List[str]] = {}
    custom_scalars: List[str] = []

    # Scalars
    for m in _SDL_SCALAR_RE.finditer(sdl_text):
        name = m.group(1)
        if name and name not in {"Int", "Float", "String", "Boolean", "ID"}:
            custom_scalars.append(name)
            types.setdefault(name, GraphQLTypeDef(name=name, kind=KIND_SCALAR))

    # Enums — values may be separated by newlines, commas, or whitespace
    for m in _SDL_ENUM_RE.finditer(sdl_text):
        name = m.group(1)
        body = m.group(2)
        # Strip comment lines first
        body = re.sub(r"#[^\n]*", " ", body)
        candidates = re.split(r"[\s,]+", body)
        values = [v for v in candidates if v and re.fullmatch(r"\w+", v)]
        if name and values:
            enums[name] = values
            types[name] = GraphQLTypeDef(name=name, kind=KIND_ENUM, enum_values=values)

    # Object types
    for m in _SDL_TYPE_RE.finditer(sdl_text):
        type_name = m.group(1)
        body = m.group(2) or ""
        fields = _parse_object_fields(body)
        types[type_name] = GraphQLTypeDef(name=type_name, kind=KIND_OBJECT, fields=fields)

    # Input types — record as types, no fields exposed as operations
    for m in _SDL_INPUT_RE.finditer(sdl_text):
        type_name = m.group(1)
        body = m.group(2) or ""
        fields = _parse_object_fields(body)
        types[type_name] = GraphQLTypeDef(name=type_name, kind="INPUT_OBJECT", fields=fields)

    queries = list(types.get("Query", GraphQLTypeDef(name="Query", kind=KIND_OBJECT)).fields)
    mutations = list(types.get("Mutation", GraphQLTypeDef(name="Mutation", kind=KIND_OBJECT)).fields)
    subscriptions = list(types.get("Subscription", GraphQLTypeDef(name="Subscription", kind=KIND_OBJECT)).fields)

    return IntrospectionResult(
        query_type_name="Query" if queries else None,
        mutation_type_name="Mutation" if mutations else None,
        subscription_type_name="Subscription" if subscriptions else None,
        queries=queries,
        mutations=mutations,
        subscriptions=subscriptions,
        types=types,
        custom_scalars=custom_scalars,
        enums=enums,
    )


def _parse_object_fields(body: str) -> List[GraphQLField]:
    fields: List[GraphQLField] = []
    seen: set[str] = set()
    for m in _SDL_FIELD_RE.finditer(body):
        name = m.group(1)
        args_str = m.group(2) or ""
        type_str = m.group(3) or ""
        if not name or name in seen:
            continue
        seen.add(name)
        fields.append(GraphQLField(
            name=name,
            return_type=_parse_sdl_type(type_str),
            args=_parse_args(args_str),
        ))
    return fields


# ---------------------------------------------------------------------------
# Operation extraction (from example queries embedded in docs)
# ---------------------------------------------------------------------------

# Matches `query Name(args) { selection... }` / `mutation`/`subscription`
_OPERATION_HEAD_RE = re.compile(
    r"\b(query|mutation|subscription)\s+(\w+)?\s*"
    r"(?:\(([^)]*)\))?\s*\{",
    re.IGNORECASE,
)


def extract_operations_from_examples(text: str) -> List[GraphQLField]:
    """Extract operation signatures from example query blocks.

    Doesn't try to parse selection sets (those depend on what types exist).
    Returns one GraphQLField per top-level operation field name encountered,
    with args parsed from the variable signature when present.
    """
    out: List[GraphQLField] = []
    seen: set[Tuple[str, str]] = set()

    for m in _OPERATION_HEAD_RE.finditer(text):
        op_kind = m.group(1).lower()
        var_block = m.group(3) or ""
        # Find the first selection field after `{`
        # `query order($id: ID!) { order(id: $id) { id } }` → "order"
        rest = text[m.end():]
        # Match leading whitespace then a field name
        sel_match = re.match(r"\s*(\w+)\s*(?:\(([^)]*)\))?", rest)
        if not sel_match:
            continue
        field_name = sel_match.group(1)
        field_args = sel_match.group(2) or ""

        key = (op_kind, field_name)
        if key in seen:
            continue
        seen.add(key)

        # Args from the variables signature
        args = _parse_args(_strip_variables(var_block))
        out.append(GraphQLField(
            name=field_name,
            return_type=TypeRef(name="", display="", kind=""),
            args=args,
            description=f"Extracted from {op_kind} example",
        ))
    return out


def _strip_variables(var_block: str) -> str:
    """Convert `$id: ID!, $first: Int = 10` → `id: ID!, first: Int = 10`."""
    return re.sub(r"\$(\w+)", r"\1", var_block)


# ---------------------------------------------------------------------------
# Public combined entry point
# ---------------------------------------------------------------------------


def parse_html_docs(html: str) -> IntrospectionResult:
    """Combined: extract code blocks from HTML, parse SDL + operation examples,
    return an IntrospectionResult.

    Only example queries that appear alongside *real schema anchors* (SDL
    type/enum/scalar/input blocks, or a top-level `schema {` definition) are
    treated as canonical operations. When the page has only example query
    snippets and no schema anchor, we return an empty result — the examples
    might be tutorial fixtures (Contentful's "lessonCollection" / "houseCollection")
    rather than real API operations, and committing them at confidence=0.7
    would ship a connector with hallucinated operations.

    The discoverer's contract logic treats an empty result as "operations
    not yet known" and surfaces a structured refusal_reason, which is the
    correct outcome when we lack evidence.
    """
    blocks = extract_code_blocks(html)
    if not blocks:
        return IntrospectionResult()

    combined_sdl_parts: List[str] = []
    operation_only_parts: List[str] = []

    # Generic SDL detection (any type/enum/scalar/input/schema block) —
    # used to split blocks into SDL vs example-only.
    sdl_block_re = (
        re.compile(r"\btype\s+\w+\s*(?:implements\s+[\w\s&]+)?\s*\{"),
        re.compile(r"\benum\s+\w+\s*\{"),
        re.compile(r"\bscalar\s+\w+"),
        re.compile(r"\binput\s+\w+\s*\{"),
        re.compile(r"\bschema\s*\{"),
    )

    for b in blocks:
        if any(rx.search(b) for rx in sdl_block_re):
            combined_sdl_parts.append(b)
        else:
            operation_only_parts.append(b)

    # Stricter check for "the page documents a real GraphQL API":
    # require a Query/Mutation entry-point declaration OR an explicit
    # `schema { query: ... }` block. A page that only declares object
    # types (e.g. Contentful's tutorial content model with `type
    # LessonCollection { ... }`) is documenting *a* schema, not *the*
    # API's queryable surface — promoting its examples to "operations"
    # ships hallucinated operation names.
    canonical_anchor_re = (
        re.compile(r"\btype\s+(?:Query|Mutation|Subscription)\s*\{"),
        re.compile(r"\bschema\s*\{"),
    )
    has_sdl_anchor = any(
        any(rx.search(b) for rx in canonical_anchor_re)
        for b in combined_sdl_parts
    )

    sdl_blob = "\n\n".join(combined_sdl_parts)
    result = parse_sdl(sdl_blob) if sdl_blob else IntrospectionResult()

    # Augment with example-only operations ONLY when SDL anchors prove the
    # page is documenting the actual schema. Without that anchor we treat
    # the examples as untrustworthy (likely tutorial / fixture).
    if has_sdl_anchor:
        existing = {f.name for f in result.queries} | {f.name for f in result.mutations}
        for example_block in operation_only_parts:
            for op_field in extract_operations_from_examples(example_block):
                if op_field.name in existing:
                    continue
                existing.add(op_field.name)
                result.queries.append(op_field)
                if not result.query_type_name:
                    result.query_type_name = "Query"

    return result
