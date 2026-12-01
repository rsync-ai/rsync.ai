"""QA exercises a generated connector against the local mock, never the vendor.

Why this matters for LLM privacy: a failing test's error text goes, scrubbed,
into the next generation prompt (architect._build_retry_context reads the QA
feedback's ``error_message``; its ``response_sample`` stays in the evidence and
is not read there). That text stays synthetic only because the config QA hands
the connector points at ``localhost`` and carries dummy credentials. If
``_get_test_config`` ever passed ``spec.base_url`` through, real API answers
could reach the model. This pins it for every auth type.
"""

from urllib.parse import urlparse

import pytest

from agents.tool_generator.agents.qa import QAAgent
from agents.tool_generator.schemas.spec import (
    AuthConfig,
    AuthType,
    ConfigField,
    ConnectorCategory,
    ConnectorSpec,
    ResourceConfig,
    create_api_operations,
)

VENDOR_HOST = "api.stripe.com"
MOCK_PORT = 18765
DUMMY_VALUES = {"test-token-123", "test-refresh-token-456", "test_user", "test_pass", "test", "Bearer", 3600}
# What each auth type's validator requires on top of ``type``.
AUTH_EXTRAS = {
    AuthType.BASIC: {"username_env": "MCP_USERNAME", "password_env": "MCP_PASSWORD"},
    AuthType.OAUTH2: {"oauth_provider": "stripe"},
    AuthType.API_KEY_QUERY: {"query_param": "api_key"},
}


def _spec(auth_type: AuthType) -> ConnectorSpec:
    return ConnectorSpec(
        name="qa_mock_only",
        display_name="QA Mock Only",
        version="1.0.0",
        description="qa mock only",
        category=ConnectorCategory.API_SAAS,
        supports_source=True,
        supports_destination=False,
        supports_cdc=False,
        base_url=f"https://{VENDOR_HOST}/v1",
        auth=AuthConfig(type=auth_type, env_var="MCP_API_KEY", **AUTH_EXTRAS.get(auth_type, {})),
        config_fields=[
            ConfigField(name="api_key", required=True, secret=True),
            ConfigField(name="account_id", required=True),
        ],
        operations=create_api_operations(),
        resources=[ResourceConfig(name="customers", endpoint="/customers")],
    )


def _leaves(value):
    if isinstance(value, dict):
        for v in value.values():
            yield from _leaves(v)
    else:
        yield value


@pytest.mark.parametrize("auth_type", list(AuthType))
def test_qa_config_points_at_the_local_mock_with_dummy_credentials(auth_type):
    config = QAAgent()._get_test_config(_spec(auth_type), MOCK_PORT)

    base = urlparse(config["base_url"])
    assert (base.hostname, base.port, base.path) == ("localhost", MOCK_PORT, "/v1")

    rest = {k: v for k, v in config.items() if k != "base_url"}
    assert rest, "QA filled no config at all -- the check below would pass vacuously"
    for value in _leaves(rest):
        assert value in DUMMY_VALUES, f"{value!r} is not a known QA dummy"
        assert VENDOR_HOST not in str(value)
