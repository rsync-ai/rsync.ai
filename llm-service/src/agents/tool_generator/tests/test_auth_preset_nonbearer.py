"""TG-AuthPresetVerify — the vendor-auth-PRESET path must emit the correct
non-Bearer credential header.

KI-TG5 was closed NOT-A-BUG only because all five generated REST connectors
happened to use Bearer. The preset path in `_build_auth_config`
(architect_rest.py:1148 / architect_graphql.py:184) — where `AUTH_TYPE` is a
vendor NAME that is not a valid `AuthType` enum, so it maps through
`preset_to_header()` to a custom header — had never been asserted for a
non-Bearer vendor. This locks that behaviour in before the first non-Bearer
vendor (Shopify `X-Shopify-Access-Token`) actually lands in `vendor_apis.yaml`.

Contract-tier (no network, no LLM): builds a contract whose AUTH_TYPE fact is a
preset name with NO supported_auth_methods + NO parsed OpenAPI schemes, so the
preset branch alone decides the header.

Bootstrap: `_TOOLGEN` on sys.path (same convention as test_multi_auth_phase_12) —
the architects import `schemas`/`agents` as TOP-LEVEL packages, which collides
with the repo-root `agents` package in the full CI llm-service lane. So, exactly
like test_multi_auth_phase_12.py / test_oauth_flow_capture_integration.py, this
file is in the ci.yml `--ignore` list and runs via the in-container Tier-1 loop,
not the llm-service-unit lane.

VERSION: 1.0.0
"""

from __future__ import annotations

import os
import sys

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from schemas.contract import Dimension, Fact, FactSource, empty_contract
from schemas.spec import AuthType
from agents.architect_rest import _build_auth_config as build_auth_rest
from agents.architect_graphql import _build_auth_config as build_auth_gql


def _contract_with_preset(preset: str, protocol: str):
    """Minimal contract carrying ONLY a vendor-preset AUTH_TYPE (no
    supported_auth_methods, no openapi_auth_schemes), so `_build_auth_config`'s
    preset branch is the sole decider of the credential header."""
    c = empty_contract("s", preset)
    c.set_fact(Fact(dimension=Dimension.PROTOCOL, value=protocol,
                    confidence=1.0, source=FactSource.VENDOR_YAML))
    base = ("https://api.example.com/graphql" if protocol == "graphql"
            else "https://api.example.com")
    c.set_fact(Fact(dimension=Dimension.BASE_URL, value=base,
                    confidence=1.0, source=FactSource.VENDOR_YAML))
    c.set_fact(Fact(dimension=Dimension.OPERATIONS, value=["ping"],
                    confidence=1.0, source=FactSource.DOC_PARSE))
    # The preset: a vendor name that is NOT a member of the AuthType enum.
    c.set_fact(Fact(dimension=Dimension.AUTH_TYPE, value=preset,
                    confidence=1.0, source=FactSource.USER_PROVIDED))
    return c


class TestNonBearerPreset:
    def test_shopify_preset_rest_custom_header(self):
        cfg = build_auth_rest(_contract_with_preset("shopify", "rest"))
        assert cfg.type == AuthType.CUSTOM_HEADER
        assert cfg.header_name == "X-Shopify-Access-Token"
        # A non-Bearer custom header must NOT carry the "Bearer" prefix.
        assert (cfg.header_prefix or "") == ""

    def test_shopify_preset_graphql_custom_header(self):
        cfg = build_auth_gql(_contract_with_preset("shopify", "graphql"))
        assert cfg.type == AuthType.CUSTOM_HEADER
        assert cfg.header_name == "X-Shopify-Access-Token"

    def test_shopify_storefront_preset_rest(self):
        cfg = build_auth_rest(_contract_with_preset("shopify-storefront", "rest"))
        assert cfg.type == AuthType.CUSTOM_HEADER
        assert cfg.header_name == "X-Shopify-Storefront-Access-Token"

    def test_bearer_family_preset_stays_authorization(self):
        # Control: a preset in the Authorization/Bearer family (github) must map
        # back to the Authorization header — proving the mapping is
        # preset-specific, not a blanket "everything becomes X-Shopify".
        cfg = build_auth_rest(_contract_with_preset("github", "rest"))
        assert cfg.header_name == "Authorization"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
