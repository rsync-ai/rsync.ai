"""
GraphQL architect — converts a `GenerationContract` (and optional
`IntrospectionResult`) into a fully-formed `ConnectorSpec`.

Sibling to `architect.py` (which handles REST). The orchestrator routes
to whichever architect matches `contract.protocol`. The two architects do
NOT share code paths: REST is path/method-shaped and GraphQL is
operation/query-shaped, and forcing them through one prompt was the source
of the original Shopify-generation failures.

Design:
  - Pure function: contract + introspection in → ConnectorSpec out
  - No LLM calls; deterministic. Any LLM-fill happens upstream in the
    discoverer (which adds facts to the contract).
  - Lazy-mode flag set on spec.metadata when >LAZY_THRESHOLD operations
    are present (Phase 6 template branches on it).

VERSION: 1.0.0
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional

from schemas.contract import (
    Dimension,
    GenerationContract,
)

from ._helpers import get_str as _get_str, preset_to_header as _preset_to_header
from schemas.spec import (
    AuthConfig,
    AuthType,
    ConfigField,
    ConnectorCategory,
    ConnectorSpec,
    GraphQLOperation,
    GraphQLOperationType,
    OperationConfig,
    OperationType,
    ParameterDefinition,
    ParameterType,
    Protocol,
    SupportedAuthMethod,
)
from utils.graphql_introspection import (
    GraphQLArgument,
    GraphQLField,
    IntrospectionResult,
    map_scalar_to_param_type,
)

logger = logging.getLogger(__name__)


# Connectors with more operations than this threshold get lazy-mode rendering
# (a generic `query(name, variables)` method backed by an operation registry,
# rather than ~N Python methods).  Tunable via spec.metadata.
LAZY_OPS_THRESHOLD = 50


# Required core operations every api_saas connector must declare.
_REQUIRED_CORE_OPS = (
    ("test_connection", "Test connectivity"),
    ("validate_config", "Validate configuration"),
    ("discover_schema", "Discover the upstream schema"),
    ("get_capabilities", "Return connector capabilities"),
)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def build_graphql_spec(
    contract: GenerationContract,
    introspection: Optional[IntrospectionResult] = None,
    *,
    connector_name: Optional[str] = None,
    display_name: Optional[str] = None,
    description: str = "",
) -> ConnectorSpec:
    """Materialize a `ConnectorSpec` from a discovery contract.

    `introspection` is preferred when available — it carries authoritative
    type info for query templates and parameter mapping. Without it, we
    fall back to the operation names in `contract.facts[OPERATIONS]`.
    """
    name = (connector_name or contract.api_name).strip().lower().replace(" ", "_")
    if not name:
        raise ValueError("connector_name or contract.api_name required")

    base_url = _get_str(contract, Dimension.BASE_URL) or ""
    if not base_url:
        raise ValueError("contract is missing base_url; cannot build spec")

    auth = _build_auth_config(contract)
    config_fields = _build_config_fields(contract)

    operations = list(_build_core_operations())
    operations.extend(_build_graphql_operations(contract, introspection))

    spec_metadata: Dict[str, Any] = {
        "lazy_ops": len(_graphql_only(operations)) > LAZY_OPS_THRESHOLD,
        "graphql_operation_count": len(_graphql_only(operations)),
    }
    if introspection is not None:
        spec_metadata["custom_scalars"] = list(introspection.custom_scalars)
        spec_metadata["enums"] = list(introspection.enums.keys())

    # Phase 4 (audit #12): record the vendor entry hash so the auto-regen
    # sweep can spot connectors generated from a stale vendor_apis.yaml.
    # GenerationContract has no top-level `vendor_id`/`api_variant_id`
    # attributes — those live in `facts[Dimension.{VENDOR,API_VARIANT}]`.
    # The previous access raised AttributeError under pydantic strict mode
    # the moment a vendor-backed fast path actually reached this line.
    vendor_fact = contract.get(Dimension.VENDOR) if hasattr(contract, "get") else None
    variant_fact = contract.get(Dimension.API_VARIANT) if hasattr(contract, "get") else None
    vendor_id = vendor_fact.value if (vendor_fact and vendor_fact.is_present) else None
    api_variant_id = variant_fact.value if (variant_fact and variant_fact.is_present) else None
    if vendor_id and api_variant_id:
        try:
            from utils.vendor_registry import vendor_entry_hash
            h = vendor_entry_hash(vendor_id, api_variant_id)
            if h:
                spec_metadata["vendor_id"] = vendor_id
                spec_metadata["api_variant_id"] = api_variant_id
                spec_metadata["source_hash"] = h
        except Exception:
            # Hash computation is best-effort; never fail generation on it.
            pass

    spec = ConnectorSpec(
        name=name,
        display_name=display_name or contract.api_name.title(),
        description=description or f"GraphQL connector for {contract.api_name}",
        category=ConnectorCategory.API_SAAS,
        protocol=Protocol.GRAPHQL,
        base_url=base_url,
        auth=auth,
        config_fields=config_fields,
        operations=operations,
        supports_source=True,
        supports_destination=_has_mutations(introspection, contract),
        destination_modes=_destination_modes_graphql(operations),
        metadata=spec_metadata,
    )
    return spec


# ---------------------------------------------------------------------------
# Auth + config-fields
# ---------------------------------------------------------------------------


def _build_auth_config(contract: GenerationContract) -> AuthConfig:
    """Map the contract's auth fact to a real AuthConfig.

    Phase 12 multi-auth: when the contract metadata declares
    `supported_auth_methods`, we populate `auth.supported_methods`. The
    runtime template's auth dispatcher handles per-request method selection
    based on `config["auth_method"]`. The legacy single-auth `auth.type`
    becomes the default when the user doesn't pick.
    """
    supported = _build_supported_methods(contract)

    raw_auth = _get_str(contract, Dimension.AUTH_TYPE)
    default_type = AuthType.BEARER
    header_name = "Authorization"
    header_prefix = "Bearer"
    query_param: Optional[str] = None
    env_var = "MCP_API_KEY"

    if raw_auth:
        raw = raw_auth.strip().lower()
        try:
            default_type = AuthType(raw)
        except ValueError:
            # Vendor preset — fall through to preset-based header
            default_type = AuthType.CUSTOM_HEADER
            header_name = _preset_to_header(raw)
            header_prefix = ""
            env_var = f"{raw.upper().replace('-', '_')}_TOKEN"

    # If supported methods include the default type, surface its wire info
    # (header name/prefix, or query param for api_key_query) so the legacy
    # single-auth path renders correctly.
    if supported:
        # Prefer the first supported method matching the default type
        for sm in supported:
            if sm.method == default_type:
                header_name = sm.header_name or header_name
                header_prefix = (sm.header_prefix or "").rstrip()
                query_param = sm.query_param or query_param
                break
        else:
            # No exact match — fall back to first declared method
            first = supported[0]
            default_type = first.method
            header_name = first.header_name
            header_prefix = (first.header_prefix or "").rstrip()
            query_param = first.query_param

    # api_key_query MUST carry a query-parameter name (AuthConfig validation);
    # fall back to the canonical credential key when none was supplied.
    if default_type == AuthType.API_KEY_QUERY and not query_param:
        query_param = "api_key"

    # Always-emit (canonical auth contract): a credentialed connector MUST declare
    # at least one supported_auth_method, else the connection modal falls back to
    # brittle per-connector inference and the template emits a null
    # supported_auth_methods. GraphQL introspection rarely reveals auth, so a
    # generated GraphQL connector commonly arrives here with no declared methods —
    # synthesize one from the resolved default auth. No-op for auth_type=none.
    if not supported and default_type != AuthType.NONE:
        supported.append(SupportedAuthMethod(
            method=default_type,
            header_name=header_name,
            header_prefix=header_prefix,
            query_param=query_param,
            config_keys=_canonical_config_keys(default_type, []),
        ))

    # Pull the OAuth provider id from the contract when the vendor declares
    # oauth2 as a supported method. Empty/None otherwise — leaving it unset
    # keeps the legacy single-auth path unchanged for connectors that don't
    # support OAuth.
    oauth_provider = contract.metadata.get("oauth_provider") or None
    has_oauth2 = default_type == AuthType.OAUTH2 or any(
        sm.method == AuthType.OAUTH2 for sm in supported
    )
    if oauth_provider and not has_oauth2:
        # Defensive: the field only makes sense when oauth2 is actually
        # offered. Drop it otherwise to avoid misleading metadata.
        oauth_provider = None
    # Generic provider linkage (the "pipedrive gap"), registry-gated on EXACT
    # membership so we never emit a provider id that 400s at authorize time.
    # GraphQL introspection can't reveal oauth2, so this fires only when a vendor
    # contract declares it (e.g. a linear connector) — a name match then links
    # the Connect flow instead of leaving a dead paste-token box.
    if has_oauth2 and not oauth_provider:
        try:
            from utils.auth_inferrer import registered_oauth_provider
        except ImportError:  # pragma: no cover - import-context fallback
            from ..utils.auth_inferrer import registered_oauth_provider
        oauth_provider = registered_oauth_provider(contract.api_name)
    # Mirror the resolved provider onto the oauth2 supported-method so the modal
    # resolves it per method (method.oauth_provider ?? connector.oauth_provider).
    if oauth_provider:
        for sm in supported:
            if sm.method == AuthType.OAUTH2 and not sm.oauth_provider:
                sm.oauth_provider = oauth_provider

    kwargs: Dict[str, Any] = dict(
        type=default_type,
        header_name=header_name,
        header_prefix=header_prefix,
        query_param=query_param,
        env_var=env_var,
        supported_methods=supported,
        oauth_provider=oauth_provider,
    )
    # AuthConfig.validate_auth_config requires username_env/password_env for BASIC
    # (mirrors the REST architect). Without these a basic-auth GraphQL connector
    # fails validation outright.
    if default_type == AuthType.BASIC:
        kwargs["username_env"] = "BASIC_AUTH_USERNAME"
        kwargs["password_env"] = "BASIC_AUTH_PASSWORD"
    return AuthConfig(**kwargs)


# Canonical credential field(s) per auth method, mirroring the REST architect's
# _CANONICAL_CONFIG_KEYS (the two architects are intentionally parallel). Used to
# give a synthesized single method (the always-emit fix) the right config_keys so
# the connection modal labels the credential field correctly.
_CANONICAL_CONFIG_KEYS: Dict[AuthType, List[str]] = {
    AuthType.API_KEY: ["api_key"],
    AuthType.API_KEY_QUERY: ["api_key"],
    AuthType.BEARER: ["access_token", "token"],
    AuthType.OAUTH2: ["access_token"],
    AuthType.CUSTOM_HEADER: ["access_token"],
    AuthType.BASIC: ["username", "password"],
}


def _canonical_config_keys(method: AuthType, existing: List[str]) -> List[str]:
    """Canonical credential field(s) first, keeping any extra keys as fallbacks."""
    canonical = _CANONICAL_CONFIG_KEYS.get(method)
    if not canonical:
        return existing
    extras = [k for k in existing if k not in canonical]
    return canonical + extras


def _build_supported_methods(contract: GenerationContract) -> List[SupportedAuthMethod]:
    raw = contract.metadata.get("supported_auth_methods") or []
    out: List[SupportedAuthMethod] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        method = (entry.get("method") or "").strip().lower()
        try:
            method_enum = AuthType(method)
        except ValueError:
            continue
        out.append(SupportedAuthMethod(
            method=method_enum,
            header_name=str(entry.get("header_name") or "Authorization"),
            header_prefix=str(entry.get("header_prefix") or ""),
            query_param=entry.get("query_param") or None,
            config_keys=[str(k) for k in (entry.get("config_keys") or [])],
            description=str(entry.get("description") or ""),
        ))
    return out


def _build_config_fields(contract: GenerationContract) -> List[ConfigField]:
    """Convert the contract's RUNTIME_FIELDS fact into ConfigField objects."""
    out: List[ConfigField] = []
    fact = contract.get(Dimension.RUNTIME_FIELDS)
    if fact is None or not fact.is_present:
        return out

    seen: set[str] = set()
    for raw in fact.value or []:
        if not isinstance(raw, dict):
            continue
        name = (raw.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        out.append(ConfigField(
            name=name,
            type=ParameterType.STRING,
            required=bool(raw.get("required", True)),
            secret=bool(raw.get("secret", False)),
            default=raw.get("default"),
            description=str(raw.get("description") or ""),
            validation_regex=raw.get("validation_regex") or None,
        ))

    # Audit #13: expose a connection-time query-override field so users can
    # trim/widen the auto-generated selection set without regenerating the
    # connector. Optional; lives in the form's "Advanced settings" group
    # because it's a power-user knob.
    if "query_overrides" not in seen:
        out.append(ConfigField(
            name="query_overrides",
            type=ParameterType.STRING,
            required=False,
            secret=False,
            default=None,
            description=(
                "Optional JSON object overriding specific GraphQL operation "
                "queries. Shape: {\"operation_name\": \"query MyQuery(...) {...}\"}. "
                "Useful for trimming wide selection sets (e.g. Shopify Product) "
                "or adding fragments without regenerating the connector."
            ),
        ))
    return out


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------


def _build_core_operations() -> List[OperationConfig]:
    """Always-present core ops every api_saas connector declares."""
    return [
        OperationConfig(
            name=name,
            type=OperationType.CORE,
            description=desc,
        )
        for name, desc in _REQUIRED_CORE_OPS
    ]


def _build_graphql_operations(
    contract: GenerationContract,
    introspection: Optional[IntrospectionResult],
) -> List[OperationConfig]:
    """One OperationConfig per GraphQL field; plus a generic `query` dispatch
    when the count exceeds LAZY_OPS_THRESHOLD.

    Names are normalized to snake_case to satisfy `OperationConfig.name`'s
    validator. Original camelCase preserved in `graphql.operation_name`.

    When introspection is unavailable we check ``contract.metadata`` for
    ``vendor_graphql_operations`` — a list of pre-defined query templates
    injected from ``vendor_apis.yaml`` by the session fast-path. These replace
    the ``_minimal_query_template`` fallback and ensure generated connectors
    have correct, production-ready query documents on first use.
    """
    out: List[OperationConfig] = []

    # Always include `export` as a SOURCE operation alias to the dispatcher
    # — required by the api_saas validator.
    out.append(OperationConfig(
        name="export",
        type=OperationType.SOURCE,
        description="Generic GraphQL query dispatcher",
        parameters=[
            ParameterDefinition(name="operation_name", type=ParameterType.STRING, required=True),
            ParameterDefinition(name="variables", type=ParameterType.OBJECT, required=False),
        ],
    ))

    # When the schema exposes mutations, the spec sets supports_destination=True
    # (see _has_mutations below). The connector template implements a generic
    # `import_data` dispatcher (invoke a mutation per record), and the
    # pre-generation validator REQUIRES a literal `import_data` operation
    # whenever supports_destination is True. Emit it here so the GraphQL path
    # matches REST (architect_rest emits import_data the same way) instead of
    # failing validation with "supports_destination=True but import_data
    # operation is missing".
    if _has_mutations(introspection, contract):
        out.append(OperationConfig(
            name="import_data",
            type=OperationType.DESTINATION,
            description="Invoke a GraphQL mutation per record (destination dispatcher)",
            parameters=[
                ParameterDefinition(name="operation_name", type=ParameterType.STRING, required=True,
                                    description="The GraphQL mutation to run for each record"),
                ParameterDefinition(name="records", type=ParameterType.ARRAY, required=True,
                                    description="Records to import (one mutation invocation each)"),
            ],
        ))

    # Per-operation entries
    if introspection is not None:
        out.extend(_ops_from_introspection(introspection))
    else:
        # Check for vendor-curated operation templates first (injected by the
        # session fast-path from vendor_apis.yaml graphql_operations entries).
        # These have correct field selections and avoid "Field must have
        # selections" errors that bare _minimal_query_template stubs cause.
        vendor_ops: List[dict] = contract.metadata.get("vendor_graphql_operations") or []

        if vendor_ops:
            for vop in vendor_ops:
                name = _snake_case(vop.get("name") or "")
                op_name = vop.get("operation_name") or name
                qt = vop.get("query_template") or _minimal_query_template(op_name)
                if not name or any(o.name == name for o in out):
                    continue
                op_type_str = (vop.get("operation_type") or "query").lower()
                graphql_kind = {
                    "query": GraphQLOperationType.QUERY,
                    "mutation": GraphQLOperationType.MUTATION,
                    "subscription": GraphQLOperationType.SUBSCRIPTION,
                }.get(op_type_str, GraphQLOperationType.QUERY)
                otype = (
                    OperationType.SOURCE if op_type_str == "query"
                    else OperationType.DESTINATION
                )
                out.append(OperationConfig(
                    name=name,
                    type=otype,
                    description=vop.get("description") or f"GraphQL operation '{op_name}'",
                    graphql=GraphQLOperation(
                        operation_type=graphql_kind,
                        operation_name=op_name,
                        query_template=qt,
                        return_type=vop.get("return_type") or None,
                        selected_fields=_selected_record_fields(qt),
                    ),
                ))
        else:
            # Fallback: operation names from the contract (lower fidelity)
            ops_fact = contract.get(Dimension.OPERATIONS)
            if ops_fact and ops_fact.is_present:
                for op_name in ops_fact.value or []:
                    if not isinstance(op_name, str) or not op_name:
                        continue
                    snake = _snake_case(op_name)
                    if not snake or any(o.name == snake for o in out):
                        continue
                    out.append(OperationConfig(
                        name=snake,
                        type=OperationType.SOURCE,
                        description=f"GraphQL operation '{op_name}' (signature unknown — pass variables dict)",
                        graphql=GraphQLOperation(
                            operation_type=GraphQLOperationType.QUERY,
                            operation_name=op_name,
                            query_template=_minimal_query_template(op_name),
                            selected_fields=_selected_record_fields(_minimal_query_template(op_name)),
                        ),
                    ))
    return out


def _ops_from_introspection(intro: IntrospectionResult) -> List[OperationConfig]:
    """Convert each Query/Mutation field into an OperationConfig.

    For each field:
      - `name` = snake_case(field name) — guaranteed unique within the spec
      - `type` = SOURCE for queries, DESTINATION for mutations
      - `parameters` = ParameterDefinition per GraphQL arg (mapped via custom-scalar table)
      - `graphql` = full GraphQLOperation with auto-generated query_template
    """
    used_names: set[str] = {"export"}
    out: List[OperationConfig] = []

    for kind, field in intro.all_operations():
        snake = _snake_case(field.name)
        if not snake:
            continue
        # Disambiguate name collisions (e.g., `order` query + `order` field on input type)
        candidate = snake
        suffix = 1
        while candidate in used_names:
            suffix += 1
            candidate = f"{snake}_{suffix}"
        used_names.add(candidate)

        op_type = (
            OperationType.SOURCE if kind == "query"
            else OperationType.DESTINATION if kind == "mutation"
            else OperationType.SOURCE
        )

        graphql_kind = {
            "query": GraphQLOperationType.QUERY,
            "mutation": GraphQLOperationType.MUTATION,
            "subscription": GraphQLOperationType.SUBSCRIPTION,
        }[kind]

        params = [
            _arg_to_param(arg) for arg in field.args
        ]
        params = [p for p in params if p is not None]

        # A root field is a default EXPORT resource only when it can run
        # parameterless. Singular lookups that REQUIRE an argument
        # (e.g. country(code: ID!), continent, language) cannot be exported as
        # a list — surfacing them as default tables yields a
        # missing-required-argument error. Flag them so discover_schema hides
        # them from the table list while keeping them callable via export()
        # with explicit variables. Parameterless / optional-arg fields
        # (countries, continents, viewer) stay exportable_default=True.
        exportable_default = not any(
            getattr(arg, "required", False) for arg in field.args
        )

        query_template = generate_query_template(
            kind=kind,
            field=field,
            intro=intro,
        )

        out.append(OperationConfig(
            name=candidate,
            type=op_type,
            description=(field.description or "").strip(),
            parameters=params,
            graphql=GraphQLOperation(
                operation_type=graphql_kind,
                operation_name=field.name,
                query_template=query_template,
                return_type=field.return_type.display or field.return_type.name or None,
                selection_set=None,
                exportable_default=exportable_default,
                selected_fields=_selected_record_fields(query_template),
            ),
        ))
    return out


def _arg_to_param(arg: GraphQLArgument) -> Optional[ParameterDefinition]:
    """Convert a GraphQLArgument to ParameterDefinition.

    Type mapping uses the custom-scalar table from Phase 3. Lists become
    ARRAY; named types map per scalar; objects/enums become STRING (will
    be JSON-encoded in the query envelope at runtime).
    """
    snake = _snake_case(arg.name)
    if not snake:
        return None
    if arg.type_ref.is_list:
        ptype = ParameterType.ARRAY
    elif arg.type_ref.kind == "ENUM":
        ptype = ParameterType.STRING
    elif arg.type_ref.kind in {"OBJECT", "INPUT_OBJECT", "INTERFACE", "UNION"}:
        ptype = ParameterType.OBJECT
    else:
        py_type = map_scalar_to_param_type(arg.type_ref.name)
        ptype = ParameterType(py_type) if py_type in {"string", "integer", "float", "boolean", "object"} else ParameterType.STRING

    return ParameterDefinition(
        name=snake,
        type=ptype,
        required=arg.required,
        default=arg.default_value,
        description=arg.description.strip(),
    )


# ---------------------------------------------------------------------------
# Query template generation
# ---------------------------------------------------------------------------

# Cap on how many fields we expand per type to avoid massive query strings
# for objects with hundreds of scalar fields. Tunable.
MAX_FIELDS_PER_TYPE = 25
MAX_NESTED_DEPTH = 2


def generate_query_template(
    *,
    kind: str,
    field: GraphQLField,
    intro: IntrospectionResult,
) -> str:
    """Produce a ready-to-send GraphQL document string for an operation.

    Conventions:
      - Variable names match arg names (snake_case) for parameter dict keys
      - Selection set: scalars + enums one level deep + ID for nested objects
      - Capped at MAX_FIELDS_PER_TYPE / MAX_NESTED_DEPTH to keep payloads sane

    Example output for `order(id: ID!) → Order`:

        query order($id: ID!) {
          order(id: $id) {
            id
            name
            createdAt
          }
        }
    """
    op_keyword = {"query": "query", "mutation": "mutation", "subscription": "subscription"}[kind]
    op_name_pascal = _pascal_case(field.name) or "Op"

    # Variable signature: $name: GqlType!
    var_decls: List[str] = []
    arg_passthrough: List[str] = []
    for arg in field.args:
        if not arg.type_ref.display:
            continue
        var_decls.append(f"${arg.name}: {arg.type_ref.display}")
        arg_passthrough.append(f"{arg.name}: ${arg.name}")

    var_signature = f"({', '.join(var_decls)})" if var_decls else ""
    arg_call = f"({', '.join(arg_passthrough)})" if arg_passthrough else ""

    selection = _build_selection_set(field.return_type.name, intro, depth=1)

    if not selection:
        # Scalar return type — no selection set needed
        return f"{op_keyword} {op_name_pascal}{var_signature} {{ {field.name}{arg_call} }}"

    return (
        f"{op_keyword} {op_name_pascal}{var_signature} {{\n"
        f"  {field.name}{arg_call} {{\n"
        f"{selection}"
        f"  }}\n"
        f"}}"
    )


# ---------------------------------------------------------------------------
# F6 — record-column list derived from the query_template (generation-time).
#
# discover_schema must advertise EXACTLY the columns export() returns. export()
# runs the query_template, so the record columns are the fields selected at the
# top level of the record node — the body of `node { ... }` for a Relay query,
# otherwise the selection of the operation's first root field. Live-introspecting
# the full return type instead advertises fields export() never selects, building
# the destination too wide. Parsed HERE (at generation) and baked into the
# operation registry; the generated connector never re-parses the query.
# ---------------------------------------------------------------------------

def _mask_string_literals(s: str) -> str:
    """Return ``s`` with every character inside a GraphQL string literal — regular
    ``"..."`` and block ``\"\"\"...\"\"\"`` — plus the delimiting quotes replaced by a
    space, preserving length (and newlines) so downstream offset-based parsing is
    unaffected. Neutralizes in-string ``{}()#`` and identifier characters so a decoy
    like ``search(query: "nodes { hidden }")`` can't be mistaken for a selection
    set. Escapes (``\\"``, and ``\\"\"\"`` inside block strings) are consumed so an
    escaped quote never terminates the literal early. Never raises."""
    out = list(s)
    i, n = 0, len(s)
    while i < n:
        if s.startswith('"""', i):  # block string
            out[i] = out[i + 1] = out[i + 2] = " "
            i += 3
            while i < n:
                if s.startswith('"""', i):
                    out[i] = out[i + 1] = out[i + 2] = " "
                    i += 3
                    break
                if s[i] == "\\" and i + 1 < n:
                    out[i] = out[i + 1] = " "
                    i += 2
                    continue
                if s[i] != "\n":
                    out[i] = " "
                i += 1
            continue
        if s[i] == '"':  # regular string
            out[i] = " "
            i += 1
            while i < n and s[i] != '"':
                if s[i] == "\\" and i + 1 < n:
                    out[i] = out[i + 1] = " "
                    i += 2
                    continue
                if s[i] != "\n":
                    out[i] = " "
                i += 1
            if i < n:  # closing quote
                out[i] = " "
                i += 1
            continue
        i += 1
    return "".join(out)


def _matching_brace_body(s: str, open_idx: int) -> Optional[str]:
    """Content between ``s[open_idx]`` ('{') and its matching '}', paren-aware
    (braces inside ``(...)`` argument lists — e.g. input objects — are ignored)
    and comment-aware (a '#'-to-end-of-line comment can't corrupt brace depth).
    None when unbalanced."""
    if open_idx < 0 or open_idx >= len(s) or s[open_idx] != "{":
        return None
    depth = 0
    pd = 0
    start = open_idx + 1
    i, n = open_idx, len(s)
    while i < n:
        c = s[i]
        if c == "#" and pd == 0:  # comment → skip to EOL ('#' inside a "…" arg is a literal)
            while i < n and s[i] != "\n":
                i += 1
            continue
        if c == "(":
            pd += 1
        elif c == ")":
            pd = max(0, pd - 1)
        elif pd == 0 and c == "{":
            depth += 1
        elif pd == 0 and c == "}":
            depth -= 1
            if depth == 0:
                return s[start:i]
        i += 1
    return None


def _first_brace_at_paren_zero(s: str, from_idx: int) -> Optional[int]:
    """Index of the first '{' at paren-depth 0 at/after ``from_idx`` (comment- and
    paren-aware, so a '{' inside a '#' comment or an argument list is skipped)."""
    pd = 0
    i, n = from_idx, len(s)
    while i < n:
        c = s[i]
        if c == "#" and pd == 0:
            while i < n and s[i] != "\n":
                i += 1
            continue
        if c == "(":
            pd += 1
        elif c == ")":
            pd = max(0, pd - 1)
        elif c == "{" and pd == 0:
            return i
        i += 1
    return None


def _top_level_field_names(body: str) -> List[str]:
    """Field names selected at the top level of ``body`` (a selection set's
    inner text). Nested sub-selections are skipped — they arrive as one
    JSON-valued column, matching the record dict export() builds. Alias-aware
    (``total: totalCount`` → the key is ``total``). Order-preserving, de-duped."""
    names: List[str] = []
    seen = set()
    i, n = 0, len(body)
    depth = 0
    # An identifier is skipped (not a record key) when it is an aliased field
    # name (after ':') or a field-directive name (after '@').
    skip_next_ident = False
    while i < n:
        c = body[i]
        if c == "(":  # skip a balanced argument list wholesale ('#'/'@' inside are literals)
            pd = 1
            i += 1
            while i < n and pd:
                if body[i] == "(":
                    pd += 1
                elif body[i] == ")":
                    pd -= 1
                i += 1
            continue
        if c == "#":  # comment → skip to EOL (arg-string '#' already consumed by the paren branch)
            while i < n and body[i] != "\n":
                i += 1
            continue
        if c == "{":
            depth += 1
            i += 1
            continue
        if c == "}":
            depth -= 1
            i += 1
            continue
        if depth == 0 and c in ":@":
            # ':' → next ident is the aliased field; '@' → next ident is the
            # directive name. Either way the following identifier is not a key.
            skip_next_ident = True
            i += 1
            continue
        if depth == 0 and (c.isalpha() or c == "_"):
            j = i
            while j < n and (body[j].isalnum() or body[j] == "_"):
                j += 1
            tok = body[i:j]
            if skip_next_ident:
                skip_next_ident = False  # aliased field name — key is the alias
            elif tok not in ("on",) and tok not in seen:  # skip inline-fragment 'on'
                seen.add(tok)
                names.append(tok)
            i = j
            continue
        i += 1
    return names


def _selected_record_fields(query_template: str) -> List[str]:
    """Record columns export() returns for ``query_template``: the top-level
    field names of the record node. Handles both Relay record shapes — the
    ``node { ... }`` body of ``edges { node { ... } }`` AND the ``nodes { ... }``
    shortcut (both yield the same record dict at runtime) — else the first root
    field's selection (single-object queries like ``viewer { ... }``).

    Returns ``[]`` (→ discover_schema falls back to FULL introspection, the SAFE
    over-report direction) whenever the record selection can't be statically
    enumerated: no selection found, or it contains fragment spreads / inline
    fragments (``...``) whose fields live in a separate definition or a union
    member. Guessing fields there would UNDER-report — silently dropping a
    returned column, the one thing F6 must never do; over-advertising via
    introspection never drops data. Comments (``#``) and field directives
    (``@``) ARE handled precisely (skipped) and do not force a fallback. Parsed
    at GENERATION time only."""
    if not query_template or "{" not in query_template:
        return []
    # Mask string literals FIRST so a `node {` / `...` / stray brace inside an
    # argument value (e.g. `search(query: "nodes { hidden }")`) can't be mistaken
    # for a selection set. Length-preserving, so every offset below stays valid.
    q = _mask_string_literals(query_template)
    body: Optional[str] = None
    # Relay: records live in `node {...}` (edges form) or `nodes {...}` (shortcut).
    m = re.search(r"\bnodes?\b\s*\{", q)
    if m:
        body = _matching_brace_body(q, m.end() - 1)
    if body is None:  # non-Relay: selection of the first root field
        op_open = _first_brace_at_paren_zero(q, 0)
        if op_open is not None:
            field_open = _first_brace_at_paren_zero(q, op_open + 1)
            if field_open is not None:
                body = _matching_brace_body(q, field_open)
    if not body:
        return []
    # Fragment spreads / inline fragments can't be statically resolved → fall back
    # to full introspection rather than risk under-reporting (see docstring).
    if "..." in body:
        return []
    fields = _top_level_field_names(body)
    # Safety net: if every "field" is Relay scaffolding, we grabbed a connection
    # body, not the record node — return [] so discover_schema falls back to full
    # introspection (safe over-report) rather than advertising scaffolding columns.
    if fields and all(f in ("nodes", "edges", "pageInfo") for f in fields):
        return []
    return fields


def _is_connection_type(type_name: Optional[str], intro: IntrospectionResult) -> bool:
    """Relay Connection detection.

    A type is a Connection when it is named ``*Connection`` or exposes the
    Relay marker fields (``edges`` / ``pageInfo``). Such fields require a
    first/last pagination argument and are paginated sub-resources, so they
    must not be inlined into a generic selection set.
    """
    if not type_name:
        return False
    if type_name.endswith("Connection"):
        return True
    t = intro.types.get(type_name)
    if t is None:
        return False
    field_names = {f.name for f in t.fields}
    return "edges" in field_names or "pageInfo" in field_names


def _build_selection_set(
    type_name: str,
    intro: IntrospectionResult,
    depth: int,
) -> str:
    """Recursively build a selection set up to MAX_NESTED_DEPTH.

    Returns indented lines (each ending with \\n) suitable for direct
    embedding inside `{...}` blocks.
    """
    if depth > MAX_NESTED_DEPTH or not type_name:
        return ""

    type_def = intro.types.get(type_name)
    if type_def is None or type_def.kind != "OBJECT":
        return ""

    indent = "    " + "  " * (depth - 1)
    lines: List[str] = []
    expanded = 0
    for sub_field in type_def.fields:
        if expanded >= MAX_FIELDS_PER_TYPE:
            break
        if sub_field.deprecated:
            continue
        # Skip fields that themselves require arguments — at ANY depth. An
        # auto-generated selection set can't supply per-field args, so selecting
        # such a field (e.g. GitHub `viewer { gist(name:...) }` or
        # `canReceive...(login:...)`) makes the whole query invalid
        # ("missing required arguments"). The operation's OWN root args are
        # handled separately via var_decls/arg_passthrough.
        if any(arg.required for arg in sub_field.args):
            continue
        kind = (sub_field.return_type.kind or "").upper()
        if kind in {"SCALAR", "ENUM", ""}:
            lines.append(f"{indent}{sub_field.name}")
            expanded += 1
        elif kind == "OBJECT" and _is_connection_type(sub_field.return_type.name, intro):
            # Skip NESTED Relay Connection fields. They require a first/last
            # pagination argument (GitHub enforces "must provide a `first` or
            # `last` value" at runtime even though the arg is nullable in the
            # schema), and they represent a separate paginated sub-resource that
            # belongs in its own query — inlining them makes the whole document
            # invalid. The top-level list operation still expands its OWN
            # connection (edges/nodes/pageInfo); this only affects connections
            # reached THROUGH an entity (e.g. Repository.assignableUsers).
            continue
        elif kind == "OBJECT" and depth < MAX_NESTED_DEPTH:
            inner = _build_selection_set(sub_field.return_type.name, intro, depth + 1)
            if inner:
                lines.append(f"{indent}{sub_field.name} {{")
                lines.append(inner.rstrip("\n"))
                lines.append(f"{indent}}}")
                expanded += 1
        elif kind == "OBJECT":
            # At max depth, just include the id field if present
            sub_def = intro.types.get(sub_field.return_type.name)
            if sub_def and any(f.name == "id" for f in sub_def.fields):
                lines.append(f"{indent}{sub_field.name} {{ id }}")
                expanded += 1

    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def _minimal_query_template(operation_name: str) -> str:
    """Fallback when we have no introspection — generate a minimal but
    syntactically valid query with field selections.

    Two heuristics based on the operation name:
      - Plural names (e.g. products, orders, customers) likely return Relay
        Connection types; use the edges/node pattern so Shopify-style APIs
        don't raise "Field must have selections" on the connection wrapper.
      - Singular names (e.g. shop, order, customer) return a single object;
        use direct field selection with the most common scalar fields.

    This avoids the "Field must have selections" GraphQL error that a bare
    ``query Products { products }`` stub would cause at runtime.
    """
    pascal = _pascal_case(operation_name) or "Op"
    # Heuristic: plural snake_case names (trailing 's' after stripping
    # underscores) are typically list / Relay-connection operations.
    name_stripped = operation_name.rstrip("_")
    if name_stripped.endswith("s") and len(name_stripped) > 2:
        # Relay Connection pattern: edges { node { id name } } + pageInfo
        body = (
            f"{operation_name} {{"
            f" edges {{ node {{ id name }} }}"
            f" pageInfo {{ hasNextPage }}"
            f" }}"
        )
    else:
        # Single-object pattern: direct scalar selection
        body = f"{operation_name} {{ id name }}"
    return f"query {pascal} {{ {body} }}"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _has_mutations(
    intro: Optional[IntrospectionResult],
    contract: GenerationContract,
) -> bool:
    if intro is not None and intro.mutations:
        return True
    summary = (contract.metadata.get("operations_summary") or {})
    return bool(summary.get("mutations"))


def _graphql_only(ops: List[OperationConfig]) -> List[OperationConfig]:
    return [o for o in ops if o.graphql is not None]


# Mutation-name → destination-mode keyword tables. GraphQL has no generic
# PUT-on-id/DELETE-on-id surface like REST; each mutation is its own named
# operation. So `destination_modes` honestly advertises WHICH categories of
# mutations the schema exposes, derived from the mutation field names.
_GQL_APPEND_KW = ("create", "add", "insert", "new", "append", "register")
_GQL_UPSERT_KW = ("update", "upsert", "edit", "modify", "patch", "set", "save", "change")
_GQL_DELETE_KW = ("delete", "remove", "destroy", "archive", "clear", "drop")


def _destination_modes_graphql(operations: List[OperationConfig]) -> List[str]:
    """Classify the DESTINATION (mutation) operations into append/upsert/delete
    by keyword. A mutation whose name matches none stays uncategorised (it's
    still callable as its own op, just not summarised as a standard mode).
    Stable order: append, upsert, delete."""
    names = [
        (op.name or "").lower()
        for op in operations
        if getattr(op, "type", None) == OperationType.DESTINATION
        or (getattr(op, "graphql", None) is not None
            and getattr(op.graphql, "operation_type", None) == GraphQLOperationType.MUTATION)
    ]
    modes: List[str] = []
    if any(any(k in n for k in _GQL_APPEND_KW) for n in names):
        modes.append("append")
    if any(any(k in n for k in _GQL_UPSERT_KW) for n in names):
        modes.append("upsert")
    if any(any(k in n for k in _GQL_DELETE_KW) for n in names):
        modes.append("delete")
    return modes


_SNAKE_RE_1 = None
_SNAKE_RE_2 = None


def _snake_case(s: str) -> str:
    """camelCase / PascalCase / kebab-case → snake_case identifier.

    Strips characters that aren't [a-z0-9_] after conversion. Returns "" if
    nothing usable remains.
    """
    global _SNAKE_RE_1, _SNAKE_RE_2
    if not s:
        return ""
    if _SNAKE_RE_1 is None:
        import re as _re
        _SNAKE_RE_1 = _re.compile(r"(.)([A-Z][a-z]+)")
        _SNAKE_RE_2 = _re.compile(r"([a-z0-9])([A-Z])")
    import re as _re
    s = s.replace("-", "_")
    s = _SNAKE_RE_1.sub(r"\1_\2", s)
    s = _SNAKE_RE_2.sub(r"\1_\2", s)
    s = _re.sub(r"[^a-z0-9_]", "_", s.lower())
    s = _re.sub(r"_+", "_", s).strip("_")
    # Operation names must start with a letter
    if s and s[0].isdigit():
        s = "op_" + s
    return s


def _pascal_case(s: str) -> str:
    if not s:
        return ""
    parts = _snake_case(s).split("_")
    return "".join(p.capitalize() for p in parts if p)
