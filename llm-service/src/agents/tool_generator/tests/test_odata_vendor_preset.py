"""
Fix #3 — OData vendor preset: is_odata() detection, CSDL ingestion through
parse_openapi_spec, client_credentials flow preference, $metadata URL routing,
and the architect's OData request-header injection.
"""
import os
import sys
from types import SimpleNamespace

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

# Dual collection conventions (rootdir=tool_generator vs rootdir=src, CI full
# lane) — mirrors test_nasa_pagination_and_shape_fixes.py.
try:
    from utils.openapi_discovery import (  # noqa: E402
        is_odata,
        parse_openapi_spec,
        oauth_flow_from_schemes,
        SecurityScheme,
        AuthSchemeType,
    )
    from agents._helpers import is_direct_spec_url  # noqa: E402
    from agents.architect_rest import _aggregate_default_headers  # noqa: E402
except ModuleNotFoundError:  # rootdir=src (CI full lane)
    from agents.tool_generator.utils.openapi_discovery import (  # noqa: E402
        is_odata,
        parse_openapi_spec,
        oauth_flow_from_schemes,
        SecurityScheme,
        AuthSchemeType,
    )
    from agents.tool_generator.agents._helpers import (  # noqa: E402
        is_direct_spec_url,
    )
    from agents.tool_generator.agents.architect_rest import (  # noqa: E402
        _aggregate_default_headers,
    )


# ---------------------------------------------------------------- is_odata() ---

def test_is_odata_true_for_odata_envelope_schema():
    spec = {
        "openapi": "3.0.0",
        "components": {
            "schemas": {
                "AccountList": {
                    "type": "object",
                    "properties": {
                        "@odata.context": {"type": "string"},
                        "@odata.nextLink": {"type": "string"},
                        "value": {"type": "array", "items": {"type": "object"}},
                    },
                }
            }
        },
    }
    assert is_odata(spec) is True


def test_is_odata_true_for_dataverse_server_url():
    spec = {
        "openapi": "3.0.0",
        "servers": [{"url": "https://org.crm.dynamics.com/api/data/v9.2"}],
        "paths": {},
    }
    assert is_odata(spec) is True


def test_is_odata_true_for_explicit_marker():
    assert is_odata({"openapi": "3.0.0", "x-odata": True}) is True
    assert is_odata({"openapi": "3.0.0", "info": {"x-odata-version": "4.0"}}) is True


def test_is_odata_false_for_plain_rest():
    spec = {
        "openapi": "3.0.0",
        "servers": [{"url": "https://api.example.com/v1"}],
        "components": {"schemas": {"Widget": {"type": "object", "properties": {"id": {"type": "string"}}}}},
    }
    assert is_odata(spec) is False


def test_is_odata_url_signal_is_anchored_not_substring():
    # review fix [C]: a non-OData REST API mounted under /api/data/ (no version
    # segment) must NOT be classified as OData — that would flip its OAuth grant.
    not_odata = {
        "openapi": "3.0.0",
        "servers": [{"url": "https://api.acme.com/api/data/lookup"}],
        "paths": {},
    }
    assert is_odata(not_odata) is False
    # the genuine versioned Dataverse root still matches
    dataverse = {
        "openapi": "3.0.0",
        "servers": [{"url": "https://org.crm.dynamics.com/api/data/v9.2"}],
        "paths": {},
    }
    assert is_odata(dataverse) is True


def test_is_odata_excludes_jsonld():
    # JSON-LD @graph/@context are DATA, not OData metadata — must not be OData.
    spec = {
        "openapi": "3.0.0",
        "servers": [{"url": "https://api.example.com/graph"}],
        "components": {
            "schemas": {
                "Doc": {
                    "type": "object",
                    "properties": {
                        "@context": {"type": "string"},
                        "@graph": {"type": "array", "items": {"type": "object"}},
                    },
                }
            }
        },
    }
    assert is_odata(spec) is False


# ------------------------------------------------ CSDL through the pipeline ---

DYNAMICS_CSDL = """<?xml version="1.0" encoding="utf-8"?>
<edmx:Edmx Version="4.0" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
  <edmx:DataServices>
    <Schema Namespace="Microsoft.Dynamics.CRM" Alias="mscrm"
            xmlns="http://docs.oasis-open.org/odata/ns/edm">
      <EntityType Name="account">
        <Key><PropertyRef Name="accountid"/></Key>
        <Property Name="accountid" Type="Edm.Guid"/>
        <Property Name="name" Type="Edm.String"/>
      </EntityType>
      <EntityContainer Name="System">
        <EntitySet Name="accounts" EntityType="Microsoft.Dynamics.CRM.account"/>
      </EntityContainer>
    </Schema>
  </edmx:DataServices>
</edmx:Edmx>
"""


def test_parse_openapi_spec_ingests_csdl():
    result = parse_openapi_spec(DYNAMICS_CSDL)
    assert result.success is True
    assert result.is_odata is True
    paths = {e.path for e in result.endpoints}
    assert "/accounts" in paths
    # Dynamics -> oauth2 client_credentials scheme was stamped by the converter.
    assert any(s.scheme_type == AuthSchemeType.OAUTH2 for s in result.security_schemes)


def test_parse_openapi_spec_plain_openapi_not_odata():
    import json
    result = parse_openapi_spec(json.dumps({
        "openapi": "3.0.0",
        "info": {"title": "X", "version": "1"},
        "servers": [{"url": "https://api.example.com"}],
        "paths": {"/widgets": {"get": {"responses": {"200": {"description": "ok"}}}}},
    }))
    assert result.success is True
    assert result.is_odata is False


# ----------------------------------------------------- $metadata URL routing ---

def test_is_direct_spec_url_recognizes_metadata():
    assert is_direct_spec_url("https://org.crm.dynamics.com/api/data/v9.2/$metadata") is True
    assert is_direct_spec_url("https://svc.example.com/odata/$metadata?x=1") is True
    # still true for regular specs, false for HTML docs
    assert is_direct_spec_url("https://api.example.com/openapi.json") is True
    assert is_direct_spec_url("https://api.example.com/docs") is False


# ----------------------------------------- client_credentials flow preference ---

def _oauth_scheme_both_flows():
    return SecurityScheme(
        name="oauth2",
        scheme_type=AuthSchemeType.OAUTH2,
        oauth2_flows={
            "authorizationCode": {
                "authorizationUrl": "https://login.example.com/authorize",
                "tokenUrl": "https://login.example.com/token",
                "scopes": {"read": "r"},
            },
            "clientCredentials": {
                "tokenUrl": "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
                "scopes": {},
            },
        },
    )


def test_flow_defaults_to_authorization_code_when_both_present():
    flow = oauth_flow_from_schemes([_oauth_scheme_both_flows()])
    assert flow["flow_type"] == "authorization_code"  # no regression for non-OData


def test_flow_prefers_client_credentials_for_odata():
    flow = oauth_flow_from_schemes([_oauth_scheme_both_flows()], prefer_client_credentials=True)
    assert flow["flow_type"] == "client_credentials"
    assert "login.microsoftonline.com" in flow["token_url"]


# ------------------------------------------------- architect header injection ---

def _contract(is_odata_flag: bool):
    return SimpleNamespace(metadata={"is_odata": is_odata_flag, "operations_summary": {"endpoints": []}})


def _auth():
    return SimpleNamespace(header_name="Authorization")


def test_odata_contract_injects_request_headers():
    default_headers, _ = _aggregate_default_headers(_contract(True), _auth())
    assert default_headers.get("OData-Version") == "4.0"
    assert default_headers.get("OData-MaxVersion") == "4.0"
    assert default_headers.get("Prefer") == "odata.maxpagesize=100"


def test_non_odata_contract_has_no_odata_headers():
    default_headers, _ = _aggregate_default_headers(_contract(False), _auth())
    assert "OData-Version" not in default_headers
    assert "Prefer" not in default_headers
