"""
Fix #4 — CSDL/EDMX ($metadata) -> OpenAPI conversion for OData (Dynamics 365 /
Dataverse). Microsoft/SAP publish only CSDL, not OpenAPI; these tests pin the
converter contract that lets the spec-first generator ingest $metadata directly.
"""
import json
import os
import sys

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

# Dual collection conventions (rootdir=tool_generator vs rootdir=src, CI full
# lane) — mirrors test_nasa_pagination_and_shape_fixes.py.
try:
    from utils.csdl_converter import looks_like_csdl, csdl_to_openapi  # noqa: E402
except ModuleNotFoundError:  # rootdir=src (CI full lane)
    from agents.tool_generator.utils.csdl_converter import (  # noqa: E402
        looks_like_csdl,
        csdl_to_openapi,
    )


# A compact but realistic Dynamics 365 / Dataverse $metadata (OData v4 EDMX).
DYNAMICS_CSDL = """<?xml version="1.0" encoding="utf-8"?>
<edmx:Edmx Version="4.0" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
  <edmx:DataServices>
    <Schema Namespace="Microsoft.Dynamics.CRM" Alias="mscrm"
            xmlns="http://docs.oasis-open.org/odata/ns/edm">
      <EntityType Name="crmbaseentity" Abstract="true">
        <Property Name="versionnumber" Type="Edm.Int64"/>
      </EntityType>
      <EntityType Name="account" BaseType="Microsoft.Dynamics.CRM.crmbaseentity">
        <Key><PropertyRef Name="accountid"/></Key>
        <Property Name="accountid" Type="Edm.Guid"/>
        <Property Name="name" Type="Edm.String"/>
        <Property Name="revenue" Type="Edm.Decimal"/>
        <Property Name="numberofemployees" Type="Edm.Int32"/>
        <Property Name="createdon" Type="Edm.DateTimeOffset"/>
        <NavigationProperty Name="primarycontactid" Type="Microsoft.Dynamics.CRM.contact"/>
      </EntityType>
      <EntityType Name="contact">
        <Key><PropertyRef Name="contactid"/></Key>
        <Property Name="contactid" Type="Edm.Guid"/>
        <Property Name="fullname" Type="Edm.String"/>
        <Property Name="emailaddress1" Type="Edm.String"/>
      </EntityType>
      <EntityContainer Name="System">
        <EntitySet Name="accounts" EntityType="Microsoft.Dynamics.CRM.account"/>
        <EntitySet Name="contacts" EntityType="Microsoft.Dynamics.CRM.contact"/>
      </EntityContainer>
    </Schema>
  </edmx:DataServices>
</edmx:Edmx>
"""

# Generic (non-Microsoft) OData service — no Dynamics namespace.
GENERIC_ODATA_CSDL = """<?xml version="1.0" encoding="utf-8"?>
<edmx:Edmx Version="4.0" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
  <edmx:DataServices>
    <Schema Namespace="ODataDemo" xmlns="http://docs.oasis-open.org/odata/ns/edm">
      <EntityType Name="Product">
        <Key><PropertyRef Name="ID"/></Key>
        <Property Name="ID" Type="Edm.Int32"/>
        <Property Name="Name" Type="Edm.String"/>
      </EntityType>
      <EntityContainer Name="Container">
        <EntitySet Name="Products" EntityType="ODataDemo.Product"/>
      </EntityContainer>
    </Schema>
  </edmx:DataServices>
</edmx:Edmx>
"""


def test_looks_like_csdl_true_for_metadata():
    assert looks_like_csdl(DYNAMICS_CSDL) is True
    assert looks_like_csdl(GENERIC_ODATA_CSDL) is True


def test_looks_like_csdl_false_for_openapi_and_yaml():
    assert looks_like_csdl(json.dumps({"openapi": "3.0.0", "paths": {}})) is False
    assert looks_like_csdl("openapi: 3.0.0\npaths: {}\n") is False
    assert looks_like_csdl("") is False
    assert looks_like_csdl(None) is False


def test_converts_entitysets_to_collection_paths():
    spec = csdl_to_openapi(DYNAMICS_CSDL)
    assert spec is not None
    assert spec["openapi"].startswith("3.")
    assert "/accounts" in spec["paths"]
    assert "/contacts" in spec["paths"]
    # SOURCE scope: only the collection GET list route (no broken OData
    # `(key)` item route).
    assert set(spec["paths"]["/accounts"].keys()) == {"get"}


def test_list_response_is_odata_envelope_with_value_array():
    spec = csdl_to_openapi(DYNAMICS_CSDL)
    schema = spec["paths"]["/accounts"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    props = schema["properties"]
    assert "@odata.nextLink" in props        # arms runtime cursor pagination
    assert props["value"]["type"] == "array"  # records array for the discount
    item = props["value"]["items"]
    assert item["type"] == "object"
    assert "accountid" in item["properties"]
    assert "name" in item["properties"]


def test_key_property_marked_x_primary_key():
    spec = csdl_to_openapi(DYNAMICS_CSDL)
    item = spec["paths"]["/accounts"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]["properties"]["value"]["items"]
    assert item["properties"]["accountid"].get("x-primary-key") is True
    # a non-key property is not marked
    assert "x-primary-key" not in item["properties"]["name"]


def test_edm_types_mapped_to_json_schema():
    spec = csdl_to_openapi(DYNAMICS_CSDL)
    props = spec["paths"]["/accounts"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]["properties"]["value"]["items"]["properties"]
    assert props["accountid"]["type"] == "string"
    assert props["accountid"]["format"] == "uuid"
    assert props["revenue"]["type"] == "number"
    assert props["numberofemployees"]["type"] == "integer"
    assert props["createdon"] == {"type": "string", "format": "date-time"}


def test_base_type_properties_are_folded_in():
    # account derives from crmbaseentity — its inherited `versionnumber` must
    # appear on the item schema.
    spec = csdl_to_openapi(DYNAMICS_CSDL)
    props = spec["paths"]["/accounts"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]["properties"]["value"]["items"]["properties"]
    assert "versionnumber" in props


def test_odata_markers_present():
    spec = csdl_to_openapi(DYNAMICS_CSDL)
    assert spec.get("x-odata") is True
    assert spec["info"].get("x-odata-version") == "4.0"


def test_dynamics_gets_azure_ad_client_credentials():
    spec = csdl_to_openapi(DYNAMICS_CSDL)
    schemes = spec["components"]["securitySchemes"]
    azure = schemes["azure_ad"]
    assert azure["type"] == "oauth2"
    cc = azure["flows"]["clientCredentials"]
    assert "login.microsoftonline.com" in cc["tokenUrl"]
    assert "{tenant}" in cc["tokenUrl"]


def test_generic_odata_has_no_hardcoded_azure_auth():
    # A non-Microsoft OData service must NOT be stamped with Entra auth.
    spec = csdl_to_openapi(GENERIC_ODATA_CSDL)
    assert spec is not None
    assert "/Products" in spec["paths"]
    assert "components" not in spec or "securitySchemes" not in spec.get("components", {})


def test_doctype_is_rejected_xxe_guard():
    hostile = (
        '<?xml version="1.0"?>\n'
        '<!DOCTYPE edmx:Edmx [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>\n'
        + DYNAMICS_CSDL.split("?>", 1)[1]
    )
    assert csdl_to_openapi(hostile) is None


def test_non_csdl_and_empty_return_none():
    assert csdl_to_openapi("not xml at all") is None
    assert csdl_to_openapi("") is None
    assert csdl_to_openapi(None) is None
    # valid XML but no EntitySets -> unusable
    assert csdl_to_openapi('<?xml version="1.0"?><root><a/></root>') is None


# ------------------------------- review fix [A]: reject non-v4 OData -----------

# A realistic OData v2 (SAP Gateway style) $metadata: EDMX Version="1.0" + the
# legacy Microsoft ADO namespaces. Structurally parseable, but its runtime
# envelope is {"d":{"results":[]}}, NOT {value:[]} — converting it as v4 would
# silently transfer 0 rows, so it must be rejected.
ODATA_V2_CSDL = """<?xml version="1.0" encoding="utf-8"?>
<edmx:Edmx Version="1.0" xmlns:edmx="http://schemas.microsoft.com/ado/2007/06/edmx">
  <edmx:DataServices xmlns:m="http://schemas.microsoft.com/ado/2007/08/dataservices/metadata" m:DataServiceVersion="2.0">
    <Schema Namespace="GWSAMPLE_BASIC" xmlns="http://schemas.microsoft.com/ado/2008/09/edm">
      <EntityType Name="Product">
        <Key><PropertyRef Name="ProductID"/></Key>
        <Property Name="ProductID" Type="Edm.String"/>
        <Property Name="Name" Type="Edm.String"/>
      </EntityType>
      <EntityContainer Name="GWSAMPLE_BASIC_Entities">
        <EntitySet Name="ProductSet" EntityType="GWSAMPLE_BASIC.Product"/>
      </EntityContainer>
    </Schema>
  </edmx:DataServices>
</edmx:Edmx>
"""


def test_legacy_odata_v2_is_rejected_not_misconverted():
    # Would otherwise be silently converted to a v4 {value:[]} spec -> 0 rows.
    assert csdl_to_openapi(ODATA_V2_CSDL) is None


def test_odata_v401_accepted():
    v401 = DYNAMICS_CSDL.replace('Version="4.0"', 'Version="4.01"')
    assert csdl_to_openapi(v401) is not None


# ------------------------- review fix [B]: XXE guard scans whole document -------

def test_doctype_past_64kb_is_still_rejected():
    # Push the DOCTYPE past a 64KB leading comment — a fixed leading-window scan
    # would miss it; the full-document scan must still reject.
    filler = "<!-- " + ("x" * 70000) + " -->\n"
    hostile = (
        '<?xml version="1.0"?>\n'
        + filler
        + '<!DOCTYPE edmx:Edmx [ <!ENTITY xxe "boom"> ]>\n'
        + DYNAMICS_CSDL.split("?>", 1)[1]
    )
    assert csdl_to_openapi(hostile) is None


# ------------------ review fix [D]: looks_like_csdl requires an XML root --------

def test_looks_like_csdl_false_for_openapi_mentioning_schema_in_prose():
    # A valid OpenAPI JSON whose description mentions <Schema>/EntityType must not
    # be mistaken for CSDL (it would then hard-fail the JSON parse path).
    openapi_json = (
        '{"openapi":"3.0.0",'
        '"info":{"title":"X","version":"1","description":'
        '"Upload your <Schema>; each EntityType maps to a table"},'
        '"paths":{}}'
    )
    assert looks_like_csdl(openapi_json) is False
