"""
Resource sanitization + dedup — defend against the no-spec/LLM path that
tokenizes resources out of description prose and ships garbage endpoints
(e.g. '/will', '/data.', '/table,', '/table;') plus duplicate names that
silently collide in the generated connector's resource dict literal.

ResourceConfig.endpoint must strip trailing punctuation and ensure a leading
slash; ConnectorSpec must drop duplicate resources by name (keep first) so the
template never renders a colliding dict key.

VERSION: 1.0.0
"""

from __future__ import annotations

from schemas.spec import (
    AuthConfig,
    AuthType,
    ConnectorCategory,
    ConnectorSpec,
    OperationConfig,
    OperationType,
    Protocol,
    ResourceConfig,
)


class TestEndpointSanitization:
    def test_strips_trailing_punctuation(self):
        assert ResourceConfig(name="t", endpoint="/table;").endpoint == "/table"
        assert ResourceConfig(name="d", endpoint="/data.").endpoint == "/data"
        assert ResourceConfig(name="c", endpoint="/table,").endpoint == "/table"

    def test_adds_leading_slash(self):
        assert ResourceConfig(name="u", endpoint="users").endpoint == "/users"

    def test_strips_surrounding_whitespace(self):
        assert ResourceConfig(name="w", endpoint="  /deals  ").endpoint == "/deals"

    def test_clean_path_unchanged(self):
        ep = "/repos/{owner}/{repo}/commits"
        assert ResourceConfig(name="x", endpoint=ep).endpoint == ep


def _spec_with_resources(resources):
    core = ("test_connection", "validate_config", "discover_schema", "get_capabilities")
    return ConnectorSpec(
        name="x",
        display_name="X",
        category=ConnectorCategory.API_SAAS,
        protocol=Protocol.REST,
        base_url="https://api.example.com",
        auth=AuthConfig(type=AuthType.BEARER),
        operations=[OperationConfig(name=n, type=OperationType.CORE) for n in core]
        + [OperationConfig(name="export", type=OperationType.SOURCE)],
        resources=resources,
    )


class TestResourceDedup:
    def test_duplicate_names_collapsed_keep_first(self):
        spec = _spec_with_resources([
            ResourceConfig(name="table", endpoint="/table"),
            ResourceConfig(name="table", endpoint="/other"),
            ResourceConfig(name="deals", endpoint="/deals"),
        ])
        names = [r.name for r in spec.resources]
        assert names == ["table", "deals"]
        # the kept 'table' is the FIRST one
        table = next(r for r in spec.resources if r.name == "table")
        assert table.endpoint == "/table"

    def test_no_duplicates_unchanged(self):
        spec = _spec_with_resources([
            ResourceConfig(name="deals", endpoint="/deals"),
            ResourceConfig(name="persons", endpoint="/persons"),
        ])
        assert [r.name for r in spec.resources] == ["deals", "persons"]
