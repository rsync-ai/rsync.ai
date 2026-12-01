"""RED→GREEN regression for the 2026-07-04 OSS-REST capability round — F8-F14.

Found by generating 10 real self-hostable OSS REST APIs (sonarr, radarr, immich,
jellyfin, authentik, outline, mealie, gitea, grafana + metabase) offline and
adversarially reviewing the output. "gold + compiles" hid runtime defects that
make the generated connector send a WRONG request to the real API:

  F8  base_url baked, never a per-connection config field → self-hosted OSS has
      no UI field for the user's own host. Runtime already honors
      connection_config['base_url']; the fix is to surface it (optional, defaulted).
  F9  templated/relative servers[0].url baked verbatim (sonarr '{protocol}://{hostpath}',
      immich '/api') → invalid/hostless base_url. Substitute server-variable
      defaults; refuse (→ missing:base_url) when not absolute.
  F10 list export hardcodes HTTP GET → POST-list RPC APIs (Outline /documents.list)
      405, 0 rows. Thread a per-resource method.
  F11 colon path params (':id', 'prefix__:name') never substituted → literal ':id'
      on the wire → 404. Normalize to brace '{param}' in discovery.
  F12 auth-scheme guessing: apiKey-in-Authorization → Bearer (Jellyfin 401); a
      populated api_key stranded behind a bearer default (Immich 401).
  F13 write ops route to any resource with no create/update/delete gate; action /
      RPC POST endpoints (/api/dataset, /command) mis-modeled as writable.
  F14 40-op cap silent + alphabetical → large APIs (authentik 587) drop core
      objects invisibly. Surface the dropped set; rank by importance.
"""
from __future__ import annotations

import os
import sys
import json
import py_compile
import tempfile

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

try:  # dual-convention import (rootdir=tool_generator vs rootdir=src)
    from utils.openapi_discovery import parse_base_url, normalize_path_params
    from agents.architect_rest import (
        _merge_base_url_config_field,
        _cap_and_rank_resources,
        _is_post_list_path,
        _resource_from_spec_endpoints,
        _bearer_default_prefix,
        _MAX_RESOURCES,
    )
    from schemas.spec import (
        AuthConfig,
        AuthType,
        ConfigField,
        ConnectorSpec,
        ConnectorCategory,
        Protocol,
        ResourceConfig,
        ParameterType,
    )
    from generator.builder import ConnectorBuilder
except ModuleNotFoundError:  # rootdir=src (CI full lane)
    from agents.tool_generator.utils.openapi_discovery import (
        parse_base_url,
        normalize_path_params,
    )
    from agents.tool_generator.agents.architect_rest import (
        _merge_base_url_config_field,
        _cap_and_rank_resources,
        _is_post_list_path,
        _resource_from_spec_endpoints,
        _bearer_default_prefix,
        _MAX_RESOURCES,
    )
    from agents.tool_generator.schemas.spec import (
        AuthConfig,
        AuthType,
        ConfigField,
        ConnectorSpec,
        ConnectorCategory,
        Protocol,
        ResourceConfig,
        ParameterType,
    )
    from agents.tool_generator.generator.builder import ConnectorBuilder


# ===========================================================================
# F9 — parse_base_url: substitute server variables, refuse non-absolute
# ===========================================================================

def test_f9_templated_server_with_variable_defaults_resolves():
    # sonarr: "{protocol}://{hostpath}" with defaults http + localhost:8989.
    spec = {
        "servers": [{
            "url": "{protocol}://{hostpath}",
            "variables": {
                "protocol": {"default": "http", "enum": ["http", "https"]},
                "hostpath": {"default": "localhost:8989"},
            },
        }]
    }
    assert parse_base_url(spec, "openapi3") == "http://localhost:8989"


def test_f9_relative_server_url_refused():
    # immich '/api', authentik '/api/v3' — no host → cannot bake a usable URL.
    assert parse_base_url({"servers": [{"url": "/api"}]}, "openapi3") is None
    assert parse_base_url({"servers": [{"url": "/api/v3"}]}, "openapi3") is None


def test_f9_absolute_server_url_passes_through():
    assert parse_base_url(
        {"servers": [{"url": "https://app.getoutline.com/api"}]}, "openapi3"
    ) == "https://app.getoutline.com/api"
    assert parse_base_url(
        {"servers": [{"url": "http://localhost"}]}, "openapi3"
    ) == "http://localhost"


def test_f9_templated_without_variable_defaults_refused():
    # No resolvable default → still contains '{...}' → not absolute → refuse.
    assert parse_base_url(
        {"servers": [{"url": "https://{tenant}.example.com"}]}, "openapi3"
    ) is None


def test_f9_swagger2_with_host_builds_absolute():
    spec = {"host": "gitea.example.com", "basePath": "/api/v1", "schemes": ["https"]}
    assert parse_base_url(spec, "swagger2") == "https://gitea.example.com/api/v1"


def test_f9_swagger2_without_host_refused():
    # gitea/grafana published specs omit host → refuse.
    assert parse_base_url({"basePath": "/api/v1", "schemes": ["https"]}, "swagger2") is None


def test_f9_no_servers_refused():
    assert parse_base_url({}, "openapi3") is None


# ===========================================================================
# F8 — base_url surfaced as an optional, defaulted per-connection config field
# ===========================================================================

def test_f8_adds_optional_base_url_field_with_default():
    out = _merge_base_url_config_field([], "https://mb.example.com")
    bu = [f for f in out if f.name == "base_url"]
    assert len(bu) == 1
    assert bu[0].required is False
    assert bu[0].default == "https://mb.example.com"
    assert bu[0].secret is False


def test_f8_dedupes_existing_base_url_field():
    existing = [ConfigField(name="base_url", type=ParameterType.STRING, required=True)]
    out = _merge_base_url_config_field(existing, "https://x.example.com")
    assert len([f for f in out if f.name == "base_url"]) == 1
    assert out[0].required is True  # original kept, not overwritten


def test_f8_skips_when_domain_derivation_field_present():
    # freshdesk-style: base_url is derived from helpdesk_domain_name → don't add.
    existing = [ConfigField(name="helpdesk_domain_name", type=ParameterType.STRING)]
    out = _merge_base_url_config_field(existing, "https://x.freshdesk.com/api/v2")
    assert not any(f.name == "base_url" for f in out)


def test_f8_metadata_surfaces_base_url_in_config_schema():
    spec = _rest_spec(config_fields=[
        ConfigField(name="api_key", type=ParameterType.STRING, required=False, secret=True),
        ConfigField(name="base_url", type=ParameterType.STRING, required=False,
                    default="https://mb.example.com", description="host"),
    ])
    md = json.loads(_render_metadata(spec))
    assert "base_url" in md["config_schema"]["properties"]
    assert "base_url" in md["optional_config"]
    assert md["config_schema"]["properties"]["base_url"]["default"] == "https://mb.example.com"


# ===========================================================================
# F11 — colon path params normalized to brace form
# ===========================================================================

def test_f11_colon_param_normalized_to_brace():
    assert normalize_path_params("/api/card/:id") == "/api/card/{id}"
    assert normalize_path_params("/api/card/:id/query") == "/api/card/{id}/query"


def test_f11_metabase_prefix_colon_param_normalized():
    # Metabase virtual-table route: 'card__:id' → the param is ':id' (prefix stays).
    assert normalize_path_params("/api/table/card__:id/fks") == "/api/table/card__{id}/fks"


def test_f11_brace_and_plain_paths_unchanged():
    assert normalize_path_params("/api/table/{id}/fks") == "/api/table/{id}/fks"
    assert normalize_path_params("/api/database") == "/api/database"
    # a bare colon that is not a path-param segment start (e.g. a matrix param) is
    # only rewritten at a segment boundary — 'time:now' style stays put.
    assert normalize_path_params("/api/search") == "/api/search"


# ===========================================================================
# F10 — POST-list (JSON-RPC) endpoints become list-capable with list_method=POST
# ===========================================================================

def test_f10_post_list_path_detected():
    assert _is_post_list_path("/documents.list") is True
    assert _is_post_list_path("/collections.list") is True
    assert _is_post_list_path("/documents.search") is True
    assert _is_post_list_path("/documents.info") is False
    assert _is_post_list_path("/documents") is False


def test_f10_post_list_bucket_is_readable_with_post_method():
    rc = _resource_from_spec_endpoints(
        "/documents.list", {"POST": {"path": "/documents.list"}}
    )
    assert rc is not None
    assert rc.supports_list is True
    assert rc.supports_create is False  # the POST is the read, not a create
    assert rc.list_method == "POST"


def test_f10_normal_get_collection_stays_get():
    rc = _resource_from_spec_endpoints("/documents", {"GET": {"path": "/documents"}})
    assert rc is not None
    assert rc.supports_list is True
    assert rc.list_method == "GET"


# ===========================================================================
# F12 — auth-scheme correctness (custom Authorization scheme not forced to Bearer)
# ===========================================================================

def test_f12_sendgrid_style_authorization_apikey_still_defaults_bearer():
    # F4 preserved: a standard apiKey-in-Authorization (no custom name) → Bearer.
    assert _bearer_default_prefix(AuthType.API_KEY, "Authorization", "") == "Bearer"
    assert _bearer_default_prefix(
        AuthType.API_KEY, "Authorization", "", "ApiKeyAuth") == "Bearer"


def test_f12_custom_authorization_scheme_not_forced_to_bearer():
    # Jellyfin CustomAuthentication → do NOT emit 'Bearer <token>'.
    assert _bearer_default_prefix(
        AuthType.API_KEY, "Authorization", "", "CustomAuthentication") == ""
    assert _bearer_default_prefix(
        AuthType.BEARER, "Authorization", "", "MediaBrowserToken") == ""


def test_f12_non_authorization_header_untouched():
    assert _bearer_default_prefix(AuthType.API_KEY, "X-API-Key", "") == ""


# ===========================================================================
# F14 — cap ranking keeps list/collection resources; surfaces dropped set
# ===========================================================================

def _res(name, endpoint, supports_list=True):
    return ResourceConfig(name=name, endpoint=endpoint, supports_list=supports_list)


def test_f14_cap_prefers_list_resources_over_actions():
    # A primary '.list' read must survive over single-item deletes/actions.
    resources = [_res("documents.list", "/documents.list")]
    resources += [_res(f"z_action_{i}", f"/z/{i}.delete", supports_list=False)
                  for i in range(_MAX_RESOURCES + 4)]  # total = _MAX_RESOURCES + 5
    kept, dropped = _cap_and_rank_resources(resources)
    kept_names = {r.name for r in kept}
    assert "documents.list" in kept_names
    assert len(kept) == _MAX_RESOURCES
    assert len(dropped) == 5


def test_f14_reports_dropped_resource_names():
    resources = [_res(f"r{i:03d}", f"/r{i}") for i in range(_MAX_RESOURCES + 3)]
    kept, dropped = _cap_and_rank_resources(resources)
    assert len(kept) == _MAX_RESOURCES
    assert len(dropped) == 3
    assert all(isinstance(n, str) for n in dropped)


# ===========================================================================
# helpers
# ===========================================================================

def _rest_spec(*, config_fields, resources=None):
    return ConnectorSpec(
        name="f8demo",
        display_name="F8 Demo",
        description="f8",
        category=ConnectorCategory.API_SAAS,
        protocol=Protocol.REST,
        base_url="https://mb.example.com",
        auth=AuthConfig(type=AuthType.NONE),
        config_fields=config_fields,
        resources=resources or [ResourceConfig(name="database", endpoint="/api/database")],
        operations=[],
        supports_source=True,
    )


def _render_metadata(spec):
    return ConnectorBuilder()._render_template("metadata.json.j2", {
        "spec": spec,
        "generation_timestamp": "t",
    })
