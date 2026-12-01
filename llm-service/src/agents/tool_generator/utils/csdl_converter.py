"""
CSDL / EDMX ($metadata) -> OpenAPI converter.

OData services (Microsoft Dynamics 365 / Dataverse, SAP Gateway, and any OData
v4 endpoint) do NOT publish an OpenAPI/Swagger document — they publish a CSDL
(Conceptual Schema Definition Language) ``$metadata`` XML document (EDMX). The
tool-generator is spec-first over OpenAPI, so without this converter a user
would have to hand-author an OpenAPI spec for every OData API.

``csdl_to_openapi(xml)`` maps the CSDL to a minimal OpenAPI 3.0 dict that rides
the EXISTING discovery pipeline unchanged:

  * each ``EntitySet``            -> a collection ``GET /{EntitySet}`` list route
  * ``EntityType`` properties     -> the item schema (JSON-Schema types)
  * the key ``PropertyRef``       -> marked ``x-primary-key`` so the existing
                                     ``_infer_id_field`` picks it deterministically
  * the list 2xx response schema  -> the OData envelope
                                     ``{"@odata.context", "@odata.nextLink",
                                       "@odata.count", "value": [ item ]}`` so
                                     the merged #433 ``@odata.``-annotation
                                     discount recognises ``value`` as the records
                                     array and runtime ``@odata.nextLink`` cursor
                                     pagination arms itself (pagination defaults
                                     to cursor in the architect).

Scope (v1): read-only SOURCE routes only — one collection ``GET`` per entity
set. OData item addressing is ``EntitySet(key)`` (parenthesised key predicate),
which differs from the generator's REST ``/EntitySet/{id}`` item convention, so
per-record GET / write ops (POST/PATCH/DELETE, governed by CSDL
Insert/Update/DeleteRestrictions annotations) are a deliberate follow-up. Batch
source export uses the collection route + cursor pagination, which this covers.

Only OData **v4** is supported: v1–v3 (SAP Gateway et al.) use a different
runtime envelope (``{"d":{"results":[…]}}``) and version header, so a non-v4
EDMX is rejected (``None``) rather than silently mis-converted to the v4
``{value:[…]}`` shape.

Microsoft Dynamics / Dataverse is detected from the schema namespace and gets an
Azure AD (Entra) ``client_credentials`` security scheme stamped with the Entra
token URL (``login.microsoftonline.com/{tenant}/oauth2/v2.0/token``); generic
OData leaves auth to the normal spec-silence path.

Pure-stdlib (xml.etree). Defence-in-depth against XXE / entity-expansion: the
whole document is rejected if it declares a DOCTYPE or ENTITY (the only vector
for internal-entity expansion), and stdlib ElementTree additionally never
resolves external entities and raises on undefined ones. Fail-soft: returns
``None`` on anything it cannot parse so callers fall through cleanly.

VERSION: 1.0.0
"""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Defend against XXE / billion-laughs: OData $metadata never carries a DOCTYPE or
# custom ENTITY declaration, so their presence anywhere is a red flag — reject
# before handing bytes to the XML parser. Scanned over the WHOLE document (not a
# leading window) so a declaration pushed past a large comment cannot slip past.
_DANGEROUS_XML_RE = re.compile(r"<!\s*(?:doctype|entity)", re.IGNORECASE)

# Absolute ceiling — the HTTP spec-route body cap (~2MB) is the primary guard;
# this is a defensive backstop for the pasted-inline path.
_MAX_CSDL_BYTES = 16 * 1024 * 1024

# Cap entity sets converted so a pathological multi-thousand-entity Dataverse org
# metadata does not explode path generation; downstream F14 op-capping (40) and
# importance ranking still apply on top.
_MAX_ENTITY_SETS = 300

# EDM primitive type -> JSON Schema {type[, format]}.
_EDM_TYPE_MAP: Dict[str, Dict[str, str]] = {
    "edm.string": {"type": "string"},
    "edm.boolean": {"type": "boolean"},
    "edm.byte": {"type": "integer"},
    "edm.sbyte": {"type": "integer"},
    "edm.int16": {"type": "integer", "format": "int32"},
    "edm.int32": {"type": "integer", "format": "int32"},
    "edm.int64": {"type": "integer", "format": "int64"},
    "edm.decimal": {"type": "number"},
    "edm.double": {"type": "number", "format": "double"},
    "edm.single": {"type": "number", "format": "float"},
    "edm.guid": {"type": "string", "format": "uuid"},
    "edm.date": {"type": "string", "format": "date"},
    "edm.datetimeoffset": {"type": "string", "format": "date-time"},
    "edm.time": {"type": "string"},
    "edm.timeofday": {"type": "string"},
    "edm.duration": {"type": "string"},
    "edm.binary": {"type": "string", "format": "byte"},
    "edm.stream": {"type": "string"},
}

_ENTRA_TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"


def looks_like_csdl(content: Optional[str]) -> bool:
    """Cheap sniff: does *content* look like an OData CSDL/EDMX ``$metadata`` doc?

    Requires the document to actually START as XML (``<?xml`` / ``<edmx`` /
    ``<Edmx`` / ``<Schema`` after leading whitespace) AND carry an EDMX/EDM
    marker in its head. Gating on the XML root is what makes this safe to run
    before the JSON/YAML parse in ``parse_openapi_spec``: an OpenAPI JSON/YAML
    spec begins with ``{`` or a YAML key — never ``<`` — so one that merely
    mentions ``<Schema>``/``EntityType`` in a description is not hijacked.
    """
    if not content or not isinstance(content, str):
        return False
    stripped = content.lstrip()
    root64 = stripped[:64].lower()
    if not (
        root64.startswith("<?xml")
        or root64.startswith("<edmx")
        or root64.startswith("<schema")
    ):
        return False
    head = stripped[:8192].lower()
    return (
        "edmx" in head
        or "docs.oasis-open.org/odata" in head  # OData v4 EDM/EDMX namespaces
        or "schemas.microsoft.com/ado" in head  # OData v1-v3 (legacy) namespaces
        or ("<schema" in head and "entitytype" in head)
    )


def _local(tag: str) -> str:
    """Strip an ``{namespace}`` prefix from an ElementTree tag -> local name."""
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _edm_property_schema(edm_type: str) -> Dict[str, Any]:
    """Map an EDM property Type to a JSON-Schema fragment.

    Collection(...) -> array; a non-primitive (entity/complex/enum) type falls
    back to ``string`` (v1 keeps the item schema flat — nested expansion is not
    needed for list export / id inference)."""
    t = (edm_type or "").strip()
    if t.lower().startswith("collection(") and t.endswith(")"):
        inner = t[len("Collection("):-1]
        return {"type": "array", "items": _edm_property_schema(inner)}
    return dict(_EDM_TYPE_MAP.get(t.lower(), {"type": "string"}))


def _parse_schemas(root: ET.Element) -> Tuple[Dict[str, Dict[str, Any]], List[Tuple[str, str]], List[str]]:
    """Walk EDMX -> collect entity types (indexed by every FQN/alias/bare name),
    entity sets ``[(setName, entityTypeRef)]``, and the schema namespaces seen."""
    entity_types: Dict[str, Dict[str, Any]] = {}
    entity_sets: List[Tuple[str, str]] = []
    namespaces: List[str] = []

    for schema in root.iter():
        if _local(schema.tag) != "Schema":
            continue
        ns = schema.get("Namespace") or ""
        alias = schema.get("Alias") or ""
        if ns:
            namespaces.append(ns)

        for child in list(schema):
            lname = _local(child.tag)
            if lname == "EntityType":
                name = child.get("Name") or ""
                if not name:
                    continue
                props: Dict[str, Any] = {}
                key_fields: List[str] = []
                for sub in child.iter():
                    sl = _local(sub.tag)
                    if sl == "PropertyRef":
                        kf = sub.get("Name")
                        if kf:
                            key_fields.append(kf)
                    elif sl == "Property":
                        pn = sub.get("Name")
                        if pn:
                            props[pn] = _edm_property_schema(sub.get("Type") or "")
                info = {
                    "name": name,
                    "properties": props,
                    "key": key_fields,
                    "base_type": child.get("BaseType") or "",
                }
                # Index by fully-qualified name, alias-qualified name, and bare
                # name so an EntitySet's EntityType ref resolves regardless of how
                # it was written.
                for key in filter(None, (f"{ns}.{name}" if ns else "", f"{alias}.{name}" if alias else "", name)):
                    entity_types[key] = info
            elif lname == "EntityContainer":
                for es in list(child):
                    if _local(es.tag) == "EntitySet":
                        sn = es.get("Name")
                        et = es.get("EntityType") or ""
                        if sn:
                            entity_sets.append((sn, et))
    return entity_types, entity_sets, namespaces


def _resolve_entity_type(ref: str, entity_types: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Resolve an EntitySet's EntityType ref to a parsed type (FQN, alias, or
    bare Name)."""
    if not ref:
        return None
    if ref in entity_types:
        return entity_types[ref]
    bare = ref.rsplit(".", 1)[-1]
    return entity_types.get(bare)


def _item_schema(etype: Dict[str, Any], entity_types: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Build the item object schema from an entity type, folding in BaseType
    properties (best-effort) and marking the key property ``x-primary-key`` so
    ``_infer_id_field`` picks it."""
    props: Dict[str, Any] = {}
    keys: List[str] = []

    # Fold base-type chain (Dataverse entities derive from crmbaseentity, etc.).
    chain: List[Dict[str, Any]] = []
    seen = set()
    cur: Optional[Dict[str, Any]] = etype
    while cur and cur["name"] not in seen:
        seen.add(cur["name"])
        chain.append(cur)
        cur = _resolve_entity_type(cur.get("base_type") or "", entity_types)
    for node in reversed(chain):  # base first so derived overrides
        props.update({k: dict(v) for k, v in node.get("properties", {}).items()})
        keys = node.get("key") or keys

    for kf in keys:
        if kf in props and isinstance(props[kf], dict):
            props[kf]["x-primary-key"] = True

    return {"type": "object", "properties": props}


def _is_dynamics(namespaces: List[str]) -> bool:
    """Microsoft Dataverse / Dynamics 365 CRM schema namespaces."""
    joined = " ".join(namespaces).lower()
    return (
        "microsoft.dynamics.crm" in joined
        or "mscrm" in joined
        or "microsoft.dynamics" in joined
    )


def csdl_to_openapi(xml_text: str) -> Optional[Dict[str, Any]]:
    """Convert an OData CSDL/EDMX ``$metadata`` document to an OpenAPI 3.0 dict.

    Returns ``None`` (fail-soft) on unparseable / non-CSDL / hostile input so the
    caller can fall through to normal spec parsing or a clean error.
    """
    if not xml_text or not isinstance(xml_text, str):
        return None
    if len(xml_text.encode("utf-8", "ignore")) > _MAX_CSDL_BYTES:
        logger.warning("csdl_to_openapi: document exceeds %d bytes; refusing", _MAX_CSDL_BYTES)
        return None
    if _DANGEROUS_XML_RE.search(xml_text):
        logger.warning("csdl_to_openapi: DOCTYPE/ENTITY present — refusing (XXE guard)")
        return None

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        logger.debug("csdl_to_openapi: XML parse failed: %s", e)
        return None

    # Only OData v4 is supported. The EDMX wrapper version is authoritative:
    # v4 services declare <edmx:Edmx Version="4.0"…> (or 4.01); OData v1-v3 (SAP
    # Gateway etc.) declare Version="1.0"/"2.0"/"3.0" and return a different
    # runtime envelope ({"d":{"results":[…]}}). Converting a v2 doc as v4 would
    # emit a {value:[…]} envelope + OData-Version:4.0 header that never match the
    # live service -> silent 0-row transfers. Reject non-v4 cleanly instead.
    edmx_version = root.get("Version") if _local(root.tag) == "Edmx" else None
    if edmx_version is not None and not str(edmx_version).startswith("4"):
        logger.warning(
            "csdl_to_openapi: OData/EDMX version %r is not v4 — unsupported", edmx_version
        )
        return None
    # No <edmx:Edmx> wrapper version (bare <Schema> fragment): fall back to the
    # namespace — the legacy Microsoft ADO namespaces are pre-v4.
    if edmx_version is None and "schemas.microsoft.com/ado" in xml_text[:8192].lower():
        logger.warning("csdl_to_openapi: legacy (pre-v4) CSDL namespace — unsupported")
        return None

    entity_types, entity_sets, namespaces = _parse_schemas(root)
    if not entity_sets:
        logger.debug("csdl_to_openapi: no EntitySets found — not a usable OData service document")
        return None

    if len(entity_sets) > _MAX_ENTITY_SETS:
        logger.warning(
            "csdl_to_openapi: %d entity sets, capping to %d (F14 op-cap still applies downstream)",
            len(entity_sets), _MAX_ENTITY_SETS,
        )
        entity_sets = entity_sets[:_MAX_ENTITY_SETS]

    paths: Dict[str, Any] = {}
    for set_name, et_ref in entity_sets:
        etype = _resolve_entity_type(et_ref, entity_types)
        item = _item_schema(etype, entity_types) if etype else {"type": "object", "properties": {}}
        # OData list envelope — the @odata.* annotations make the merged #433
        # discount recognise `value` as the records array + the key as id_field.
        envelope = {
            "type": "object",
            "properties": {
                "@odata.context": {"type": "string"},
                "@odata.count": {"type": "integer"},
                "@odata.nextLink": {"type": "string"},
                "value": {"type": "array", "items": item},
            },
        }
        paths[f"/{set_name}"] = {
            "get": {
                "operationId": f"list_{set_name}",
                "summary": f"List {set_name}",
                "responses": {
                    "200": {
                        "description": f"Collection of {set_name}",
                        "content": {"application/json": {"schema": envelope}},
                    }
                },
            }
        }

    title = namespaces[0] if namespaces else "OData Service"
    spec: Dict[str, Any] = {
        "openapi": "3.0.0",
        # Markers consulted by is_odata() — deterministic OData classification for
        # a converted spec regardless of server URL.
        "x-odata": True,
        "info": {
            "title": f"{title} (OData)",
            "version": "4.0",
            "x-odata-version": "4.0",
            "description": (
                "Generated from an OData v4 CSDL/EDMX $metadata document. "
                "Set the connection base URL to the OData service root "
                "(e.g. https://<org>.crm.dynamics.com/api/data/v9.2)."
            ),
        },
        "paths": paths,
    }

    # Microsoft Dynamics / Dataverse: stamp Azure AD (Entra) client_credentials so
    # AUTH_TYPE is oauth2 client_credentials (not spec-silence 'none'). The
    # {tenant} placeholder in the token URL is resolved at token-fetch time — a
    # Go api-gateway follow-up (no generic placeholder substitution today).
    if _is_dynamics(namespaces):
        spec["components"] = {
            "securitySchemes": {
                "azure_ad": {
                    "type": "oauth2",
                    "flows": {
                        "clientCredentials": {
                            "tokenUrl": _ENTRA_TOKEN_URL,
                            "scopes": {},
                        }
                    },
                }
            }
        }
        spec["security"] = [{"azure_ad": []}]

    return spec
