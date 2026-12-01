"""Generated metadata must declare config_aliases so the orchestrator's pre-start
gate accepts every credential key the connector runtime accepts.

Background (KI-CONN-AUTHKEY-MISMATCH follow-up, after PR #496):
The generator forces the generic canonical (access_token / api_key) to the FRONT
of a method's ``config_keys`` (``_canonical_config_keys``), but the dedup keeps the
VENDOR field (integration_token / bot_token / api_token) as the sole
configuration_schema property + required_config entry. The connector RUNTIME
(``connector.py.j2 _get_headers``) reads the token from the FIRST-present config_key,
so any interchangeable key authenticates. But the orchestrator's PRE-START gate
(``missingRequiredConfig`` in backend-orchestrator server_manager.go) only accepts
the required key OR a declared alias — with ``config_aliases`` empty it rejected a
raw-API submission under ``access_token`` ("missing required config: integration_token").

``build_config_aliases`` derives the alias map (mirroring the frontend's
``splitMethodCredentialKeys``): the schema-backed key is canonical (== required_config
entry); its interchangeable, NON-schema config_keys are aliases. Multi-secret methods
(aws-s3 access_key_id + secret_access_key — BOTH schema-backed) get NO aliases: their
keys are distinct required inputs, not interchangeable names for one secret.
"""

from types import SimpleNamespace

# Canonical import layout for tool_generator tests; conftest puts llm-service/src on the path.
from agents.tool_generator.schemas.spec import build_config_aliases


def _method(method, config_keys):
    return SimpleNamespace(method=method, config_keys=config_keys)


def _field(name, required=True):
    return SimpleNamespace(name=name, required=required)


def _missing_required_config(required, aliases, config):
    """Faithful port of Go ``missingRequiredConfig`` (server_manager.go:1121): a
    required field is satisfied by its own key OR any declared alias key."""
    missing = []
    for field in required:
        if field in config:
            continue
        if any(alias in config for alias in (aliases or {}).get(field, [])):
            continue
        missing.append(field)
    return missing


def test_notion_bearer_vendor_key_gets_aliases():
    methods = [_method("bearer", ["access_token", "token", "integration_token"])]
    fields = [_field("integration_token", required=True), _field("base_url", required=False)]
    aliases = build_config_aliases(methods, fields)
    assert aliases == {"integration_token": ["access_token", "token"]}
    # The key the OLD modal / a raw-API caller submits (config_keys[0]) now passes the gate.
    assert _missing_required_config(["integration_token"], aliases, {"access_token": "x"}) == []
    assert _missing_required_config(["integration_token"], aliases, {"token": "x"}) == []


def test_slack_bearer_bot_token():
    methods = [_method("bearer", ["access_token", "token", "bot_token"])]
    fields = [_field("bot_token", required=True)]
    aliases = build_config_aliases(methods, fields)
    assert aliases == {"bot_token": ["access_token", "token"]}
    assert _missing_required_config(["bot_token"], aliases, {"access_token": "x"}) == []


def test_pipedrive_api_key_query_api_token():
    methods = [_method("api_key_query", ["api_key", "api_token"])]
    fields = [_field("api_token", required=True)]
    aliases = build_config_aliases(methods, fields)
    assert aliases == {"api_token": ["api_key"]}
    assert _missing_required_config(["api_token"], aliases, {"api_key": "x"}) == []


def test_multi_secret_method_is_not_aliased():
    # aws-s3 api_key: two DISTINCT schema-backed secrets — NOT interchangeable aliases.
    methods = [_method("api_key", ["access_key_id", "secret_access_key"])]
    fields = [
        _field("access_key_id", required=True),
        _field("secret_access_key", required=True),
        _field("region", required=True),
        _field("bucket", required=True),
    ]
    aliases = build_config_aliases(methods, fields)
    assert aliases == {}
    # Submitting only the first secret is STILL (correctly) missing the second.
    assert _missing_required_config(
        ["access_key_id", "secret_access_key"], aliases, {"access_key_id": "x"}
    ) == ["secret_access_key"]


def test_basic_and_oauth_methods_are_skipped():
    # basic (username+password distinct) + oauth2 (Connect flow owns the token) → no aliases.
    methods = [
        _method("basic", ["username", "password"]),
        _method("oauth2", ["oauth_token_id", "access_token"]),
    ]
    fields = [_field("username", required=True), _field("password", required=True)]
    assert build_config_aliases(methods, fields) == {}


def test_canonical_equals_config_keys_first_no_op_but_aliases_extras():
    # linear/hubspot shape: config_keys[0] already IS the required key → no gate bug,
    # but the interchangeable extra key is still surfaced as an alias (matches runtime).
    methods = [_method("api_key", ["api_key", "token"])]
    fields = [_field("api_key", required=True)]
    aliases = build_config_aliases(methods, fields)
    assert aliases == {"api_key": ["token"]}


def test_optional_credential_canonical_not_emitted():
    # A single-secret method whose canonical is NOT required → gate never checks it,
    # so no alias entry is emitted (keeps metadata lean; azure-blob only maps `bucket`).
    methods = [_method("bearer", ["access_token", "token"])]
    fields = [_field("access_token", required=False)]
    assert build_config_aliases(methods, fields) == {}
