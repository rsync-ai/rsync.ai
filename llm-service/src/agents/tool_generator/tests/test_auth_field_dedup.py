"""Regression tests: the REST auth-field merge must not emit two input boxes for one secret.

Bug: `_merge_auth_config_fields` deduped credential fields by exact NAME only, so a
vendor field (e.g. Notion's `integration_token`) plus the generic `access_token` field
— interchangeable `config_keys` for the SAME Bearer secret — both landed in config_fields,
showing the user two token inputs. The merge is now alias-aware: it skips a single-secret
field when any of the method's config_keys is already surfaced, while leaving Basic auth's
DISTINCT username/password fields alone.

The auth object is driven with lightweight stubs (the function only reads .type,
.supported_methods[].{method,config_keys} and .extra_required_headers) to isolate it from
AuthConfig's unrelated model validators (OAuth2-requires-provider, etc.).
"""

from types import SimpleNamespace

from agents.tool_generator.agents.architect_rest import _merge_auth_config_fields
from agents.tool_generator.schemas.spec import AuthType, ConfigField, ParameterType


def _cf(name, required=True, secret=True):
    return ConfigField(
        name=name, type=ParameterType.STRING, required=required, secret=secret, description=""
    )


def _auth(default_type, *methods):
    return SimpleNamespace(
        type=default_type,
        supported_methods=[
            SimpleNamespace(method=m, config_keys=list(keys)) for m, keys in methods
        ],
        extra_required_headers=[],
    )


def test_bearer_vendor_field_not_duplicated_by_generic_access_token():
    # Notion-like: the vendor `integration_token` field is already surfaced, and the
    # bearer method's config_keys list it as an interchangeable alias.
    existing = [_cf("integration_token", required=True)]
    auth = _auth(AuthType.BEARER, (AuthType.BEARER, ["access_token", "token", "integration_token"]))
    names = [f.name for f in _merge_auth_config_fields(existing, auth)]
    assert names.count("integration_token") == 1
    assert "access_token" not in names  # the redundant second box is gone


def test_bearer_without_vendor_field_still_surfaces_a_credential():
    # A custom API with no vendor field must still get a credential input.
    auth = _auth(AuthType.BEARER, (AuthType.BEARER, ["access_token", "token"]))
    names = [f.name for f in _merge_auth_config_fields([], auth)]
    assert "access_token" in names


def test_api_key_vendor_field_not_duplicated():
    existing = [_cf("api_key", required=True)]
    auth = _auth(AuthType.API_KEY, (AuthType.API_KEY, ["api_key"]))
    names = [f.name for f in _merge_auth_config_fields(existing, auth)]
    assert names.count("api_key") == 1


def test_basic_auth_keeps_both_username_and_password():
    # config_keys for basic are DISTINCT required fields, not aliases — never collapse.
    auth = _auth(AuthType.BASIC, (AuthType.BASIC, ["username", "password"]))
    names = [f.name for f in _merge_auth_config_fields([], auth)]
    assert "username" in names
    assert "password" in names


def test_multi_auth_surfaces_one_field_per_distinct_method():
    auth = _auth(
        AuthType.API_KEY,
        (AuthType.API_KEY, ["api_key"]),
        (AuthType.OAUTH2, ["access_token"]),
    )
    names = [f.name for f in _merge_auth_config_fields([], auth)]
    assert "api_key" in names
    assert "access_token" in names
