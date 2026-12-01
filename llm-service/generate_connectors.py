"""
Deterministic connector generation script.

Generates connector code for all vendors in vendor_apis.yaml using the
architect_rest and architect_graphql modules directly (no LLM calls).

Usage:
    cd llm-service
    .test-venv/bin/python generate_connectors.py
    # or
    python3 generate_connectors.py
"""

from __future__ import annotations

import os
import sys
import json
import logging
import traceback
from pathlib import Path

# ---------------------------------------------------------------------------
# sys.path setup — must come before any local imports
# ---------------------------------------------------------------------------
_HERE = Path(os.path.abspath(__file__)).parent
_TOOLGEN = _HERE / "src" / "agents" / "tool_generator"
_SRC = _HERE / "src"

# The tool_generator directory must be on sys.path so that its internal
# packages (schemas, utils, agents, generator, validation) resolve correctly.
# IMPORTANT: Only add _TOOLGEN, NOT _SRC — src/utils exists and would shadow
# the correct tool_generator/utils if _SRC were inserted first.
if str(_TOOLGEN) not in sys.path:
    sys.path.insert(0, str(_TOOLGEN))

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.WARNING,
    format="%(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("generate_connectors")

# ---------------------------------------------------------------------------
# Local imports (after sys.path is set)
# ---------------------------------------------------------------------------
from schemas.contract import Dimension, Fact, FactSource, GenerationContract
from utils.vendor_registry import load_vendors
from agents.architect_rest import build_rest_spec
from agents.architect_graphql import build_graphql_spec
from generator.builder import ConnectorBuilder

# ---------------------------------------------------------------------------
# Output root
# ---------------------------------------------------------------------------
_SHARED_PUBLIC = (
    _HERE.parent / "shared" / "mcp-connectors" / "public"
)

# ---------------------------------------------------------------------------
# REST vendors to generate
# ---------------------------------------------------------------------------
REST_VENDORS = [
    ("stripe", "rest"),
    ("hubspot", "rest-v3"),
    ("slack", "web-api"),
    ("notion", "rest"),
]

# ---------------------------------------------------------------------------
# GraphQL vendors to generate
# ---------------------------------------------------------------------------
GRAPHQL_VENDORS = [
    ("shopify", "admin-graphql"),
    ("github", "graphql-v4"),
    ("linear", "graphql"),
]


# ---------------------------------------------------------------------------
# Contract builder helper
# ---------------------------------------------------------------------------

def _make_contract(
    *,
    api_name: str,
    base_url: str,
    protocol: str,
    auth_type: str,
    runtime_fields: list,
    supported_auth_methods: list,
    rest_resources: list | None = None,
    graphql_operations: list | None = None,
    oauth_provider: str | None = None,
) -> GenerationContract:
    """Build a fully-populated GenerationContract from vendor data."""
    import uuid
    contract = GenerationContract(
        session_id=str(uuid.uuid4()),
        api_name=api_name,
    )

    def fact(dim: Dimension, value, source=FactSource.VENDOR_YAML, confidence=0.98):
        contract.set_fact(Fact(
            dimension=dim,
            value=value,
            confidence=confidence,
            source=source,
            evidence="vendor_apis.yaml",
        ))

    fact(Dimension.BASE_URL, base_url)
    fact(Dimension.PROTOCOL, protocol)
    fact(Dimension.AUTH_TYPE, auth_type)
    fact(Dimension.RUNTIME_FIELDS, runtime_fields)

    # Operations — derive from resources/operations lists
    if rest_resources:
        ops = [r.get("name") or r.get("endpoint", "").lstrip("/") for r in rest_resources]
        fact(Dimension.OPERATIONS, [o for o in ops if o])
    elif graphql_operations:
        ops = [g.get("name") or g.get("operation_name", "") for g in graphql_operations]
        fact(Dimension.OPERATIONS, [o for o in ops if o])
    else:
        fact(Dimension.OPERATIONS, [])

    fact(Dimension.VENDOR, api_name.split()[0].lower())
    fact(Dimension.PAGINATION, "cursor")

    # Metadata
    contract.metadata["supported_auth_methods"] = supported_auth_methods
    if rest_resources:
        contract.metadata["vendor_rest_resources"] = rest_resources
    if graphql_operations:
        contract.metadata["vendor_graphql_operations"] = graphql_operations
    if oauth_provider:
        contract.metadata["oauth_provider"] = oauth_provider

    contract.evaluate()
    return contract


def _api_to_contract(vendor_id: str, api_variant) -> GenerationContract:
    """Convert a vendor ApiVariant into a GenerationContract."""
    # Resolve base_url — fill non-secret placeholders with canonical defaults
    base_url = api_variant.endpoint_template
    # Fill {version} with a fixed default to avoid placeholder URLs
    base_url = base_url.replace("{version}", "2024-10")

    # For Shopify, {shop} must remain (it's a runtime field) but we keep the
    # template string as-is so the generated connector can substitute at
    # connection time.  Other placeholders are left as-is.

    # Auth type: prefer the first supported method or fall back to auth_preset
    if api_variant.supported_auth_methods:
        auth_type = api_variant.supported_auth_methods[0].method
    elif api_variant.auth_preset:
        auth_type = api_variant.auth_preset
    else:
        auth_type = "bearer"

    # Runtime fields → plain dicts
    runtime_fields = [
        {
            "name": rf.name,
            "required": rf.required,
            "secret": rf.secret,
            "default": rf.default,
            "description": rf.description,
            "validation_regex": rf.validation_regex,
        }
        for rf in api_variant.runtime_config_fields
    ]

    # Supported auth methods → plain dicts
    supported_auth_methods = [
        {
            "method": sa.method,
            "header_name": sa.header_name,
            "header_prefix": sa.header_prefix,
            "config_keys": list(sa.config_keys),
            "description": sa.description,
        }
        for sa in api_variant.supported_auth_methods
    ]

    # GraphQL operations → plain dicts
    graphql_ops = [
        {
            "name": go.name,
            "operation_name": go.operation_name,
            "operation_type": go.operation_type,
            "query_template": go.query_template,
            "description": go.description,
            "return_type": go.return_type,
        }
        for go in api_variant.graphql_operations
    ] if api_variant.graphql_operations else None

    # REST resources → plain dicts
    rest_resources = [
        {
            "name": rr.name,
            "endpoint": rr.endpoint,
            "method": rr.method,
            "pagination_type": rr.pagination_type,
            "pagination_param": rr.pagination_param,
            "limit_param": rr.limit_param,
            "max_page_size": rr.max_page_size,
            "response_data_key": rr.response_data_key,
            "cursor_path": rr.cursor_path,
            "cursor_mode": rr.cursor_mode,
            "id_field": rr.id_field,
            "supports_create": rr.supports_create,
            "supports_update": rr.supports_update,
            "supports_delete": rr.supports_delete,
            "supports_incremental": rr.supports_incremental,
            "incremental_param": rr.incremental_param,
            "incremental_field": rr.incremental_field,
            "description": rr.description,
        }
        for rr in api_variant.rest_resources
    ] if api_variant.rest_resources else None

    display_name = f"{vendor_id.title()} {api_variant.name}"

    return _make_contract(
        api_name=display_name,
        base_url=base_url,
        protocol=api_variant.protocol,
        auth_type=auth_type,
        runtime_fields=runtime_fields,
        supported_auth_methods=supported_auth_methods,
        rest_resources=rest_resources,
        graphql_operations=graphql_ops,
        oauth_provider=api_variant.oauth_provider,
    )


# ---------------------------------------------------------------------------
# Main generation loop
# ---------------------------------------------------------------------------

def generate_vendor(
    vendor_id: str,
    api_id: str,
    vendors: dict,
    builder: ConnectorBuilder,
    output_base: Path,
) -> dict:
    """
    Generate a single connector.
    Returns a result dict with keys: vendor_id, api_id, success, path, errors, warnings.
    """
    result = {
        "vendor_id": vendor_id,
        "api_id": api_id,
        "success": False,
        "path": None,
        "errors": [],
        "warnings": [],
        "connector_name": None,
    }

    vendor = vendors.get(vendor_id)
    if vendor is None:
        result["errors"].append(f"Vendor '{vendor_id}' not found in registry")
        return result

    api = vendor.get_api(api_id)
    if api is None:
        result["errors"].append(f"API '{api_id}' not found for vendor '{vendor_id}'")
        return result

    try:
        contract = _api_to_contract(vendor_id, api)
    except Exception as e:
        result["errors"].append(f"Contract build failed: {e}")
        return result

    if not contract.can_generate:
        result["errors"].append(f"Contract cannot generate: {contract.refusal_reason}")
        return result

    # Derive connector name: vendor_id (or vendor_id + api_id for multi-API vendors)
    # Use the vendor display name as the folder name (matching existing convention)
    folder_name = vendor_id
    if api_id not in ("rest", "rest-v3", "web-api"):
        # GraphQL or non-default REST: use api_id as folder name
        folder_name = f"{vendor_id}-{api_id}" if "-" not in vendor_id else api_id
        # Special cases to match existing folder names
        if vendor_id == "shopify" and api_id == "admin-graphql":
            folder_name = "shopify-admin-graphql"
        elif vendor_id == "github" and api_id == "graphql-v4":
            folder_name = "github"
        elif vendor_id == "linear" and api_id == "graphql":
            folder_name = "linear"

    connector_name = folder_name.replace("-", "_")
    result["connector_name"] = connector_name

    try:
        if api.protocol == "graphql":
            spec = build_graphql_spec(
                contract,
                connector_name=connector_name,
                display_name=vendor.display_name,
                description=f"GraphQL connector for {vendor.display_name}",
            )
        else:
            spec = build_rest_spec(
                contract,
                connector_name=connector_name,
                display_name=vendor.display_name,
                description=f"REST connector for {vendor.display_name}",
            )
    except Exception as e:
        result["errors"].append(f"Spec build failed: {e}\n{traceback.format_exc()}")
        return result

    try:
        generated = builder.build(spec)
    except Exception as e:
        result["errors"].append(f"Builder.build() failed: {e}\n{traceback.format_exc()}")
        return result

    if not generated.is_valid:
        result["errors"].extend(generated.validation_errors)
        result["warnings"].extend(generated.validation_warnings)
        # Still write the code even if validation fails — useful for debugging
        if not generated.code:
            return result

    output_dir = output_base / folder_name
    output_dir.mkdir(parents=True, exist_ok=True)

    (output_dir / "connector.py").write_text(generated.code)
    (output_dir / "metadata.json").write_text(generated.metadata)
    (output_dir / "requirements.txt").write_text(generated.requirements)

    result["success"] = True
    result["path"] = str(output_dir)
    result["warnings"].extend(generated.validation_warnings)
    return result


def generate_acme_crm_example() -> dict:
    """
    Step 5: demonstrate an unknown (non-registry) REST API.
    Returns a result dict like generate_vendor().
    """
    result = {
        "vendor_id": "acme_crm",
        "api_id": "rest",
        "success": False,
        "path": None,
        "errors": [],
        "warnings": [],
        "connector_name": "acme_crm",
    }

    contract = _make_contract(
        api_name="Acme CRM",
        base_url="https://api.acmecrm.com/v2",
        protocol="rest",
        auth_type="bearer",
        runtime_fields=[
            {"name": "api_key", "required": True, "secret": True,
             "description": "Acme CRM API key", "default": None,
             "validation_regex": None},
        ],
        supported_auth_methods=[
            {
                "method": "bearer",
                "header_name": "Authorization",
                "header_prefix": "Bearer ",
                "config_keys": ["api_key"],
                "description": "Bearer token auth",
            }
        ],
        rest_resources=[
            {
                "name": "contacts",
                "endpoint": "/contacts",
                "method": "GET",
                "pagination_type": "cursor",
                "pagination_param": "after",
                "limit_param": "limit",
                "max_page_size": 100,
                "response_data_key": "data",
                "cursor_path": "next_cursor",
                "cursor_mode": "response",
                "id_field": "id",
                "supports_create": True,
                "supports_update": True,
                "supports_delete": False,
                "supports_incremental": False,
                "incremental_param": "updated_since",
                "incremental_field": "updated_at",
                "description": "Acme CRM contacts",
            },
            {
                "name": "deals",
                "endpoint": "/deals",
                "method": "GET",
                "pagination_type": "cursor",
                "pagination_param": "after",
                "limit_param": "limit",
                "max_page_size": 100,
                "response_data_key": "data",
                "cursor_path": "next_cursor",
                "cursor_mode": "response",
                "id_field": "id",
                "supports_create": True,
                "supports_update": True,
                "supports_delete": False,
                "supports_incremental": False,
                "incremental_param": "updated_since",
                "incremental_field": "updated_at",
                "description": "Acme CRM deals",
            },
            {
                "name": "companies",
                "endpoint": "/companies",
                "method": "GET",
                "pagination_type": "cursor",
                "pagination_param": "after",
                "limit_param": "limit",
                "max_page_size": 100,
                "response_data_key": "data",
                "cursor_path": "next_cursor",
                "cursor_mode": "response",
                "id_field": "id",
                "supports_create": True,
                "supports_update": True,
                "supports_delete": False,
                "supports_incremental": False,
                "incremental_param": "updated_since",
                "incremental_field": "updated_at",
                "description": "Acme CRM companies",
            },
        ],
    )

    from generator.builder import ConnectorBuilder
    from agents.architect_rest import build_rest_spec
    builder = ConnectorBuilder()

    try:
        spec = build_rest_spec(
            contract,
            connector_name="acme_crm",
            display_name="Acme CRM",
            description="REST connector for Acme CRM (unknown vendor example)",
        )
    except Exception as e:
        result["errors"].append(f"Spec build failed: {e}")
        return result

    try:
        generated = builder.build(spec)
    except Exception as e:
        result["errors"].append(f"Builder.build() failed: {e}")
        return result

    if not generated.is_valid:
        result["errors"].extend(generated.validation_errors)

    # Save to output
    output_dir = _SHARED_PUBLIC / "acme-crm"
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "connector.py").write_text(generated.code)
    (output_dir / "metadata.json").write_text(generated.metadata)
    (output_dir / "requirements.txt").write_text(generated.requirements)

    result["success"] = generated.is_valid
    result["path"] = str(output_dir)
    result["spec_base_url"] = spec.base_url
    result["resource_count"] = len(spec.resources) if spec.resources else 0
    return result


# ---------------------------------------------------------------------------
# Audit helpers
# ---------------------------------------------------------------------------

def _compile_check(path: str) -> tuple[bool, str]:
    """Run python3 -m py_compile on a file."""
    import subprocess
    r = subprocess.run(
        [sys.executable, "-m", "py_compile", path],
        capture_output=True, text=True,
    )
    if r.returncode == 0:
        return True, ""
    return False, (r.stderr or "").strip()


def _check_rest_connector(connector_py: str, vendor_id: str, vendor_display: str) -> list[str]:
    """Audit a REST connector.py and return a list of PASS/FAIL lines."""
    lines = []
    code = Path(connector_py).read_text()

    expectations = {
        "stripe":  {"base_url": "https://api.stripe.com/v1",
                    "pagination_type": "cursor",
                    "cursor_mode": "last_item_id",
                    "response_data_key": "data",
                    "cursor_path_absent": True},  # Stripe uses last_item_id, no cursor_path
        "hubspot": {"base_url": "https://api.hubapi.com",
                    "pagination_type": "cursor",
                    "cursor_mode": "response",
                    "response_data_key": "results",
                    "cursor_path": "paging.next.after"},
        "slack":   {"base_url": "https://slack.com/api",
                    "pagination_type": "cursor",
                    "cursor_mode": "response",
                    "response_data_key": "channels",
                    "cursor_path": "response_metadata.next_cursor"},
        "notion":  {"base_url": "https://api.notion.com/v1",
                    "pagination_type": "cursor",
                    "cursor_mode": "response",
                    "response_data_key": "results",
                    "cursor_path": "next_cursor"},
    }

    exp = expectations.get(vendor_id, {})

    # 1. base_url
    expected_base = exp.get("base_url", "")
    if expected_base and expected_base in code:
        lines.append(f"  PASS  base_url = {expected_base!r}")
    elif expected_base:
        lines.append(f"  FAIL  base_url: expected {expected_base!r} — not found in connector")
    else:
        lines.append(f"  INFO  base_url not checked for {vendor_id}")

    # 2. No localhost
    if "localhost" not in code and "127.0.0.1" not in code:
        lines.append("  PASS  No localhost/127.0.0.1 in connector")
    else:
        lines.append("  FAIL  localhost or 127.0.0.1 found in connector!")

    # 3. pagination_type
    if exp.get("pagination_type") and f"pagination_type" in code and exp["pagination_type"] in code:
        lines.append(f"  PASS  pagination_type={exp['pagination_type']} present")
    else:
        lines.append(f"  FAIL  pagination_type={exp.get('pagination_type')!r} not found in connector")

    # 4. response_data_key
    rdk = exp.get("response_data_key", "")
    if rdk and rdk in code:
        lines.append(f"  PASS  response_data_key={rdk!r} present")
    elif rdk:
        lines.append(f"  FAIL  response_data_key={rdk!r} not found in connector")

    # 5. cursor_path
    cp = exp.get("cursor_path", "")
    if cp and cp in code:
        lines.append(f"  PASS  cursor_path={cp!r} present")
    elif exp.get("cursor_path_absent"):
        lines.append(f"  INFO  cursor_path absent (expected for last_item_id mode)")
    elif cp:
        lines.append(f"  FAIL  cursor_path={cp!r} not found in connector")

    # 6. cursor_mode
    cm = exp.get("cursor_mode", "")
    if cm and cm in code:
        lines.append(f"  PASS  cursor_mode={cm!r} present")
    elif cm:
        lines.append(f"  FAIL  cursor_mode={cm!r} not found")

    # 7. Auth header uses Authorization Bearer
    if "Authorization" in code and ("Bearer" in code):
        lines.append("  PASS  Auth: Authorization Bearer present")
    else:
        lines.append("  FAIL  Auth: Authorization/Bearer not found")

    # 8. export() method
    if "def export(" in code:
        lines.append("  PASS  export() method present")
    else:
        lines.append("  FAIL  export() method missing")

    # 9. Required methods
    for mname in ["test_connection", "validate_config", "discover_schema", "get_capabilities"]:
        if f"def {mname}(" in code:
            lines.append(f"  PASS  {mname}() present")
        else:
            lines.append(f"  FAIL  {mname}() missing")

    # 10. SUPPORTED_AUTH_METHODS
    if "SUPPORTED_AUTH_METHODS" in code:
        lines.append("  PASS  SUPPORTED_AUTH_METHODS declared")
    else:
        lines.append("  WARN  SUPPORTED_AUTH_METHODS not declared (may be single-auth)")

    # 11. Syntax check
    ok, err = _compile_check(connector_py)
    if ok:
        lines.append("  PASS  Python syntax valid (py_compile)")
    else:
        lines.append(f"  FAIL  Python syntax error: {err}")

    return lines


def _check_graphql_connector(connector_py: str, vendor_id: str) -> list[str]:
    """Audit a GraphQL connector.py and return PASS/FAIL lines."""
    lines = []
    code = Path(connector_py).read_text()

    expectations = {
        "shopify": {
            "base_url": "https://{shop}.myshopify.com/admin/api/2024-10/graphql.json",
            "edges_node": True,
        },
        "github":  {
            "base_url": "https://api.github.com/graphql",
            "edges_node": True,
        },
        "linear":  {
            "base_url": "https://api.linear.app/graphql",
            "edges_node": True,
        },
    }

    exp = expectations.get(vendor_id, {})

    # 1. base_url
    expected_base = exp.get("base_url", "")
    if expected_base and expected_base in code:
        lines.append(f"  PASS  base_url = {expected_base!r}")
    elif expected_base:
        lines.append(f"  FAIL  base_url: expected {expected_base!r} not found")
    else:
        lines.append(f"  INFO  base_url not checked for {vendor_id}")

    # 2. No localhost
    if "localhost" not in code and "127.0.0.1" not in code:
        lines.append("  PASS  No localhost in connector")
    else:
        lines.append("  FAIL  localhost found in connector!")

    # 3. GRAPHQL_OPERATIONS dict
    if "GRAPHQL_OPERATIONS" in code:
        lines.append("  PASS  GRAPHQL_OPERATIONS dict present")
    else:
        lines.append("  FAIL  GRAPHQL_OPERATIONS dict missing")

    # 4. edges { node pattern (for Shopify-style Relay pagination)
    if exp.get("edges_node") and "edges" in code and "node" in code:
        lines.append("  PASS  edges/node pattern found in queries")
    elif exp.get("edges_node"):
        lines.append("  FAIL  edges/node pattern not found (expected for Relay pagination)")

    # 5. Not just stub queries
    if "query Products { products }" in code:
        lines.append("  FAIL  Stub query 'query Products { products }' found — not real queries")
    else:
        lines.append("  PASS  No bare stub queries found")

    # 6. _extract_connection_rows or _normalize_to_rows
    has_extract = "_extract_connection_rows" in code
    has_normalize = "_normalize_to_rows" in code
    if has_extract or has_normalize:
        lines.append(f"  PASS  Relay pagination helpers found ({'_extract_connection_rows' if has_extract else ''} {'_normalize_to_rows' if has_normalize else ''})")
    else:
        lines.append("  WARN  _extract_connection_rows / _normalize_to_rows not found (may be in template base)")

    # 7. export() with Optional[Dict] params
    if "def export(" in code:
        lines.append("  PASS  export() method present")
    else:
        lines.append("  FAIL  export() method missing")

    # 8. Required methods
    for mname in ["test_connection", "validate_config", "discover_schema", "get_capabilities"]:
        if f"def {mname}(" in code:
            lines.append(f"  PASS  {mname}() present")
        else:
            lines.append(f"  FAIL  {mname}() missing")

    # 9. Syntax check
    ok, err = _compile_check(connector_py)
    if ok:
        lines.append("  PASS  Python syntax valid (py_compile)")
    else:
        lines.append(f"  FAIL  Python syntax error: {err}")

    return lines


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    print("=" * 70)
    print("DETERMINISTIC CONNECTOR GENERATION")
    print("=" * 70)
    print()

    # Load vendors
    vendors = load_vendors()
    print(f"Loaded {len(vendors)} vendors from vendor_apis.yaml\n")

    builder = ConnectorBuilder()
    results = []

    # --- Generate REST connectors ---
    print(">>> Generating REST connectors ...")
    for vendor_id, api_id in REST_VENDORS:
        r = generate_vendor(vendor_id, api_id, vendors, builder, _SHARED_PUBLIC)
        results.append(r)
        status = "OK" if r["success"] else "FAILED"
        folder = Path(r["path"]).name if r["path"] else "n/a"
        print(f"  [{status}] {vendor_id}/{api_id} → {folder}")
        if r["errors"]:
            for e in r["errors"]:
                print(f"         ERROR: {e}")

    print()

    # --- Generate GraphQL connectors ---
    print(">>> Generating GraphQL connectors ...")
    for vendor_id, api_id in GRAPHQL_VENDORS:
        r = generate_vendor(vendor_id, api_id, vendors, builder, _SHARED_PUBLIC)
        results.append(r)
        status = "OK" if r["success"] else "FAILED"
        folder = Path(r["path"]).name if r["path"] else "n/a"
        print(f"  [{STATUS}] {vendor_id}/{api_id} → {folder}" if False else
              f"  [{status}] {vendor_id}/{api_id} → {folder}")
        if r["errors"]:
            for e in r["errors"]:
                print(f"         ERROR: {e}")

    print()

    # --- Step 5: Acme CRM (unknown vendor) ---
    print(">>> Step 5: Generating Acme CRM (non-registry vendor) ...")
    acme = generate_acme_crm_example()
    print(f"  [{'OK' if acme['success'] else 'FAILED'}] acme_crm → acme-crm")
    if acme.get("spec_base_url"):
        print(f"         base_url = {acme['spec_base_url']!r}")
    if acme.get("resource_count") is not None:
        print(f"         resources = {acme['resource_count']}")
    if acme["errors"]:
        for e in acme["errors"]:
            print(f"         ERROR: {e}")

    print()
    print("=" * 70)
    print("AUDIT REPORT")
    print("=" * 70)

    all_checks = []

    def _connector_py(base_path: str) -> str:
        """Resolve <base>/versions/<current_version>/connector.py (canonical),
        falling back to <base>/connector.py for any flat-layout path."""
        direct = os.path.join(base_path, "connector.py")
        if os.path.exists(direct):
            return direct
        latest = os.path.join(base_path, "latest.json")
        if os.path.exists(latest):
            try:
                cv = (json.load(open(latest)).get("current_version") or "").strip()
            except Exception:
                cv = ""
            if cv:
                vp = os.path.join(base_path, "versions", cv, "connector.py")
                if os.path.exists(vp):
                    return vp
        return direct

    # Audit each generated connector
    for r in results:
        if not r["success"] or not r["path"]:
            print(f"\n[SKIP AUDIT] {r['vendor_id']}/{r['api_id']} — generation failed")
            continue

        connector_py = _connector_py(r["path"])
        if not os.path.exists(connector_py):
            print(f"\n[SKIP AUDIT] {r['vendor_id']}/{r['api_id']} — connector.py not found")
            continue

        vendor_id = r["vendor_id"]
        print(f"\n--- {vendor_id.upper()} ({r['api_id']}) ---")

        # Determine REST vs GraphQL
        is_graphql = r["api_id"] in ("graphql-v4", "graphql", "admin-graphql")
        if is_graphql:
            lines = _check_graphql_connector(connector_py, vendor_id)
        else:
            lines = _check_rest_connector(connector_py, vendor_id, vendor_id.title())

        for line in lines:
            print(line)
            all_checks.append(line)

    # Audit Acme CRM
    if acme["success"] and acme.get("path"):
        print(f"\n--- ACME CRM (non-registry REST) ---")
        acme_connector = _connector_py(acme["path"])
        if os.path.exists(acme_connector):
            code = Path(acme_connector).read_text()
            acme_lines = []
            acme_lines.append("  PASS  base_url=https://api.acmecrm.com/v2" if "api.acmecrm.com" in code else
                               "  FAIL  base_url=https://api.acmecrm.com/v2 not found")
            acme_lines.append("  PASS  No localhost" if "localhost" not in code else
                               "  FAIL  localhost found!")
            n_resources = code.count('"endpoint"') + code.count("'endpoint'") + code.count("endpoint=")
            acme_lines.append(f"  INFO  resource count indicators: {n_resources}")
            for mname in ["contacts", "deals", "companies"]:
                acme_lines.append(f"  PASS  resource '{mname}' endpoint in connector" if mname in code else
                                  f"  WARN  resource '{mname}' not explicitly found")
            ok, err = _compile_check(acme_connector)
            acme_lines.append("  PASS  Python syntax valid" if ok else f"  FAIL  Syntax error: {err}")
            for line in acme_lines:
                print(line)
                all_checks.append(line)

    print()
    print("=" * 70)
    total = len(all_checks)
    passed = sum(1 for c in all_checks if "PASS" in c)
    failed = sum(1 for c in all_checks if "FAIL" in c)
    warned = sum(1 for c in all_checks if "WARN" in c or "INFO" in c)
    print(f"SUMMARY: {passed}/{total} checks PASSED | {failed} FAILED | {warned} WARN/INFO")
    print("=" * 70)

    # List generated files
    print("\nGenerated connectors:")
    for r in results:
        if r["success"] and r["path"]:
            connector_py = _connector_py(r["path"])
            size = os.path.getsize(connector_py) if os.path.exists(connector_py) else 0
            print(f"  {r['path']} ({size:,} bytes)")
    if acme.get("path") and acme["success"]:
        connector_py = os.path.join(acme["path"], "connector.py")
        size = os.path.getsize(connector_py) if os.path.exists(connector_py) else 0
        print(f"  {acme['path']} ({size:,} bytes)  [acme-crm example]")


if __name__ == "__main__":
    main()
