import os
import asyncio
import time
from typing import Dict, Any, List, Tuple

import pytest
import requests

from agents.tool_generator.agents.qa import QAAgent, ValidationTest
from agents.tool_generator.schemas.mock import MockProfile, MockEndpoint, MockResponse, ChaosConfig, HttpMethod
from agents.tool_generator.schemas.spec import (
    ConnectorSpec,
    ConnectorCategory,
    AuthConfig,
    AuthType,
    ConfigField,
    ResourceConfig,
    create_api_operations,
)


def _base_mock_profile(name: str = "auth-e2e") -> MockProfile:
    """
    Minimal mock profile. QAAgent will:
    - disable chaos for determinism
    - add a safe root endpoint and prefix endpoints to match spec.base_url path
    - attach auth enforcement derived from spec.auth
    """
    return MockProfile(
        name=name,
        base_url="http://localhost:9999",
        endpoints=[
            MockEndpoint(
                path="/items",
                methods=[HttpMethod.GET],
                response=MockResponse(status_code=200, body={"ok": True}),
            ),
        ],
        chaos_config=ChaosConfig(enabled=False),
    )

def _connector_code_for_spec(spec: ConnectorSpec) -> str:
    """
    Minimal connector implementation that exercises the same auth fields the
    real templates rely on, but does NOT require jinja2 (so tests can run in
    lightweight dev environments).
    """
    auth = spec.auth
    auth_type = getattr(getattr(auth, "type", None), "value", str(getattr(auth, "type", ""))).lower()
    header_name = (getattr(auth, "header_name", None) or "").strip()
    header_prefix = getattr(auth, "header_prefix", None)
    env_var = (getattr(auth, "env_var", None) or "MCP_API_KEY").strip()
    oauth_provider = (getattr(auth, "oauth_provider", None) or "").strip()

    # Default headers by auth type when not explicitly set in spec
    if not header_name:
        if auth_type in ("bearer", "oauth2", "oauth"):
            header_name = "Authorization"
        elif auth_type in ("api_key", "apikey"):
            header_name = "X-API-Key"
        else:
            header_name = "Authorization"

    # Preserve empty-string prefixes (critical for Shopify-style headers).
    if auth_type == "bearer":
        default_prefix = "Bearer"
    elif auth_type in ("api_key", "apikey"):
        default_prefix = ""
    elif auth_type in ("oauth2", "oauth"):
        default_prefix = "Bearer"
    else:
        default_prefix = ""

    # NOTE: header_prefix can be "", None, or a real prefix.
    # Only default when it's explicitly None.
    prefix_expr = (header_prefix if header_prefix is not None else default_prefix) or ""

    # Python code string
    return f"""\
import os
from typing import Dict, Any
import requests

from base_connector import BaseMCPConnector

AUTH_TYPE = {auth_type!r}
HEADER_NAME = {header_name!r}
HEADER_PREFIX = {prefix_expr!r}
ENV_VAR = {env_var!r}
OAUTH_PROVIDER = {oauth_provider!r}


class {spec.class_name}(BaseMCPConnector):
    def __init__(self):
        super().__init__()
        self.connector_type = {spec.connector_type!r}
        self.connector_category = "api_saas"
        self.supports_source = True
        self.supports_destination = False
        self.supports_cdc = False

    def validate_config(self, params=None):
        # Keep this permissive; QAAgent separately validates config field presence.
        return {{"valid": True, "errors": [], "warnings": []}}

    def _get_headers(self, config: Dict[str, Any]):
        # Mirror the templates' token selection behavior.
        if AUTH_TYPE in ("oauth2", "oauth"):
            oauth_token = config.get("oauth_token") or {{}}
            token = (
                config.get("access_token")
                or oauth_token.get("access_token")
                or config.get("token")
                or os.getenv(ENV_VAR, "")
            )
            return {{
                "Authorization": f"Bearer {{token}}".strip(),
                "Content-Type": "application/json",
                "Accept": "application/json",
            }}

        if AUTH_TYPE == "bearer":
            token = (
                config.get("access_token")
                or config.get("token")
                or config.get("api_key")
                or os.getenv(ENV_VAR, "")
            )
            prefix = (HEADER_PREFIX or "Bearer").strip()
            value = f"{{prefix}} {{token}}".strip() if prefix else (token or "")
            return {{
                HEADER_NAME or "Authorization": value,
                "Content-Type": "application/json",
                "Accept": "application/json",
            }}

        # api_key / default
        if OAUTH_PROVIDER and config.get("access_token"):
            # Optional OAuth override (matches template behavior).
            return {{
                "Authorization": f"Bearer {{config.get('access_token')}}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            }}

        token = config.get("api_key") or config.get("token") or os.getenv(ENV_VAR, "")
        prefix = (HEADER_PREFIX or "").strip()
        value = f"{{prefix}} {{token}}".strip() if prefix else (token or "")
        return {{
            HEADER_NAME or "X-API-Key": value,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }}

    def test_connection(self, params=None):
        cfg = (params or {{}}).get("config") or {{}}
        base_url = (cfg.get("base_url") or "").rstrip("/")
        url = base_url + "/items"
        headers = self._get_headers(cfg)
        r = requests.get(url, headers=headers, timeout=5)
        if r.status_code == 200:
            return {{"success": True, "message": "ok"}}
        return {{"success": False, "error": f"HTTP {{r.status_code}}"}}

    def discover_schema(self, params=None):
        return {{"success": True, "tables": [{{"name": "items", "endpoint": "/items"}}], "total_tables": 1}}

    def export(self, params=None):
        return {{"success": True, "data": [], "columns": [], "row_count": 0, "has_more": False}}


if __name__ == "__main__":
    {spec.class_name}().run()
"""


def _run_stdio_ops_and_logs(
    *,
    spec: ConnectorSpec,
    code: str,
    operations: List[str],
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    qa = QAAgent()
    mock_profile = _base_mock_profile(name=f"{spec.name}-mock")

    try:
        # Configure mock auth rules + path prefixing based on spec
        qa._prepare_mock_profile_for_offline_auth(spec, mock_profile)

        mock_port = asyncio.run(qa._start_mock_server(mock_profile))
        asyncio.run(qa._setup_test_environment(spec, code))

        results: Dict[str, Dict[str, Any]] = {}
        for op in operations:
            vt = ValidationTest(name=op, operation=op, params={})
            results[op] = asyncio.run(qa._run_stdio_operation_against_mock(spec, mock_port, vt))

        # Give the server a moment to flush logs (threaded uvicorn)
        time.sleep(0.1)
        logs_resp = requests.get(f"http://localhost:{mock_port}/_logs", timeout=2.0)
        logs = (logs_resp.json() or {}).get("logs") if logs_resp.status_code == 200 else []
        logs = logs if isinstance(logs, list) else []

        return results, logs
    finally:
        asyncio.run(qa._cleanup())


def _build_api_spec(*, name: str, auth: AuthConfig, base_url: str) -> ConnectorSpec:
    """
    Build a minimal API/SaaS spec that can be rendered by ConnectorBuilder and
    exercised by QAAgent against the mock server.
    """
    # Keep a minimal but valid set of config fields so validate_config passes in QA.
    config_fields = [
        # Common token fields (QA will fill based on required fields + auth type)
        ConfigField(name="api_key", required=False, secret=True),
        ConfigField(name="access_token", required=False, secret=True),
        ConfigField(name="client_id", required=False, secret=True),
        ConfigField(name="client_secret", required=False, secret=True),
    ]

    return ConnectorSpec(
        name=name,
        display_name=name.replace("_", " ").title(),
        version="1.0.0",
        description="qa auth e2e",
        category=ConnectorCategory.API_SAAS,
        supports_source=True,
        supports_destination=False,
        supports_cdc=False,
        base_url=base_url,
        auth=auth,
        config_fields=config_fields,
        operations=create_api_operations(),
        resources=[ResourceConfig(name="items", endpoint="/items")],
    )


def test_qa_auth_bearer_end_to_end():
    spec = _build_api_spec(
        name="qa_auth_bearer",
        auth=AuthConfig(type=AuthType.BEARER, header_name="Authorization", header_prefix="Bearer", env_var="MCP_API_KEY"),
        base_url="https://api.example.com/v1",
    )
    code = _connector_code_for_spec(spec)

    results, _logs = _run_stdio_ops_and_logs(spec=spec, code=code, operations=["validate_config", "test_connection"])
    assert results["validate_config"]["passed"] is True, results["validate_config"]
    assert results["test_connection"]["passed"] is True, results["test_connection"]


def test_qa_auth_api_key_custom_header_empty_prefix_end_to_end():
    """
    Shopify-style: custom header with NO prefix.
    Ensures the template preserves empty-string header_prefix and QA enforces it.
    """
    spec = _build_api_spec(
        name="qa_auth_custom_header",
        auth=AuthConfig(
            type=AuthType.API_KEY,
            header_name="X-Shopify-Access-Token",
            header_prefix="",  # critical: must not default to "Bearer"
            env_var="SHOPIFY_TOKEN",
        ),
        base_url="https://api.example.com",
    )
    code = _connector_code_for_spec(spec)

    results, _logs = _run_stdio_ops_and_logs(spec=spec, code=code, operations=["validate_config", "test_connection"])
    assert results["validate_config"]["passed"] is True, results["validate_config"]
    assert results["test_connection"]["passed"] is True, results["test_connection"]


def test_qa_auth_api_key_with_oauth_provider_prefers_api_key_in_qa():
    """
    Pipedrive-style: API-key header auth with optional OAuth support.
    Offline QA should validate the primary API-key path and not accidentally
    trigger the OAuth override (Authorization: Bearer) unless explicitly provided.
    """
    spec = _build_api_spec(
        name="qa_auth_api_key_oauth_provider",
        auth=AuthConfig(
            type=AuthType.API_KEY,
            header_name="x-api-token",
            header_prefix="",
            env_var="PIPEDRIVE_API_TOKEN",
            oauth_provider="pipedrive",
        ),
        base_url="https://api.example.com/v1",
    )
    code = _connector_code_for_spec(spec)

    results, _logs = _run_stdio_ops_and_logs(spec=spec, code=code, operations=["validate_config", "test_connection"])
    assert results["validate_config"]["passed"] is True, results["validate_config"]
    assert results["test_connection"]["passed"] is True, results["test_connection"]


def test_qa_auth_oauth2_end_to_end():
    spec = _build_api_spec(
        name="qa_auth_oauth2",
        auth=AuthConfig(
            type=AuthType.OAUTH2,
            oauth_provider="hubspot",
            header_name="Authorization",
            header_prefix="Bearer",
            env_var="MCP_API_KEY",
        ),
        base_url="https://api.example.com/v3",
    )
    code = _connector_code_for_spec(spec)

    results, _logs = _run_stdio_ops_and_logs(spec=spec, code=code, operations=["validate_config", "test_connection"])
    assert results["validate_config"]["passed"] is True, results["validate_config"]
    assert results["test_connection"]["passed"] is True, results["test_connection"]


def test_qa_auth_respects_base_url_path_prefix_in_mock_routing():
    """
    Regression test: base_url path prefixes (e.g., /api/v2) must be respected.
    QA config sets base_url=http://localhost:<port>/api/v2 and mock endpoints
    must be available under that prefix to avoid false-negative 404s.
    """
    spec = _build_api_spec(
        name="qa_auth_prefix",
        auth=AuthConfig(type=AuthType.BEARER, header_name="Authorization", header_prefix="Bearer", env_var="MCP_API_KEY"),
        base_url="https://api.example.com/api/v2",
    )
    code = _connector_code_for_spec(spec)

    results, logs = _run_stdio_ops_and_logs(spec=spec, code=code, operations=["test_connection"])
    assert results["test_connection"]["passed"] is True, results["test_connection"]

    # Verify at least one request hit the prefixed path ("/api/v2/...") on the mock server.
    paths = [str((l or {}).get("path") or "") for l in (logs or []) if isinstance(l, dict)]
    assert any(p.startswith("/api/v2") for p in paths), {"paths_tail": paths[-10:]}


def test_qa_auth_fail_closed_when_connector_sends_authorization_for_custom_header():
    """
    Negative test: if spec requires a custom auth header (non-Authorization),
    the mock forbids Authorization to catch template/config bugs.
    """
    qa = QAAgent()
    spec = _build_api_spec(
        name="qa_auth_negative",
        auth=AuthConfig(type=AuthType.API_KEY, header_name="X-API-Key", header_prefix="", env_var="MCP_API_KEY"),
        base_url="https://api.example.com/v1",
    )

    # Minimal connector that (incorrectly) uses Authorization header
    bad_code = """\
import requests
from base_connector import BaseMCPConnector


class QaAuthNegativeMCPServer(BaseMCPConnector):
    def __init__(self):
        super().__init__()
        self.connector_type = "qa-auth-negative"
        self.connector_category = "api_saas"
        self.supports_source = True
        self.supports_destination = False
        self.supports_cdc = False

    def validate_config(self, params=None):
        return {"valid": True, "errors": [], "warnings": []}

    def test_connection(self, params=None):
        cfg = (params or {}).get("config") or {}
        base_url = cfg.get("base_url")
        # BUG: uses Authorization even though the spec requires X-API-Key.
        headers = {"Authorization": "Bearer test-token-123"}
        r = requests.get(base_url + "/items", headers=headers, timeout=5)
        if r.status_code == 200:
            return {"success": True}
        return {"success": False, "error": f"HTTP {r.status_code}"}

    def discover_schema(self, params=None):
        return {"success": True, "tables": [], "total_tables": 0}

    def export(self, params=None):
        return {"success": True, "data": [], "columns": [], "row_count": 0, "has_more": False}


if __name__ == "__main__":
    QaAuthNegativeMCPServer().run()
"""

    mock_profile = _base_mock_profile(name="qa-auth-negative-mock")
    qa._prepare_mock_profile_for_offline_auth(spec, mock_profile)
    mock_port = asyncio.run(qa._start_mock_server(mock_profile))

    try:
        asyncio.run(qa._setup_test_environment(spec, bad_code))
        res = asyncio.run(qa._test_api_auth_against_mock_stdio(spec, mock_port))
        assert res["passed"] is False
        # Forbidden auth header should produce 400 in mock server.
        assert "HTTP 400" in (res.get("error") or "") or "400" in (res.get("error") or "")
    finally:
        asyncio.run(qa._cleanup())


def test_qa_feedback_includes_enriched_fields_on_auth_failure():
    """
    Verify that QAFeedback includes structured_feedback and natural_language_summary
    when authentication fails against the mock server.
    
    This tests the enrichment pipeline end-to-end.
    """
    from agents.tool_generator.agents.qa import QAFeedback, QAErrorCode
    from agents.tool_generator.schemas.mock import MockProfile, ChaosConfig
    
    # Create a mock QAFeedback as if it came from a failed auth validation
    feedback = QAFeedback(
        success=False,
        error_code=QAErrorCode.AUTH_FAIL,
        error_message="test_connection failed against mock",
        error_details={
            "expected_auth": {
                "auth_header": "X-API-Key",
                "token_prefix": "",
                "auth_type": "api_key",
            },
            "mock_last_request": {
                "headers": {"Authorization": "Bearer test-token"},
                "response_status": 400,
            },
        },
    )
    
    # Enrich the feedback (simulating what QA agent does)
    from agents.tool_generator.utils.qa_feedback_enricher import enrich_qa_feedback
    
    structured, nl_summary = enrich_qa_feedback(
        error_code=feedback.error_code.value,
        error_message=feedback.error_message,
        error_details=feedback.error_details,
        test_results=[],
    )
    
    feedback.structured_feedback = structured
    feedback.natural_language_summary = nl_summary
    
    # Verify enriched fields are present and meaningful
    assert feedback.structured_feedback is not None
    assert isinstance(feedback.structured_feedback, dict)
    assert "type" in feedback.structured_feedback
    assert feedback.structured_feedback["type"] == "auth.duplicate_headers"
    
    # Verify recommended changes include auth.header_name
    changes = feedback.structured_feedback.get("recommended_spec_changes", [])
    assert len(changes) >= 1
    header_change = next((c for c in changes if c.get("path") == "auth.header_name"), None)
    assert header_change is not None
    assert header_change.get("value") == "X-API-Key"
    
    # Verify natural language summary is informative
    assert feedback.natural_language_summary
    assert "X-API-Key" in feedback.natural_language_summary or "Authorization" in feedback.natural_language_summary
    
    # Verify to_dict includes the new fields
    feedback_dict = feedback.to_dict()
    assert "structured_feedback" in feedback_dict
    assert "natural_language_summary" in feedback_dict


def test_qa_feedback_includes_enriched_fields_on_import_failure():
    """
    Verify that QAFeedback includes correct enrichment for import errors.
    """
    from agents.tool_generator.agents.qa import QAFeedback, QAErrorCode
    from agents.tool_generator.utils.qa_feedback_enricher import enrich_qa_feedback
    
    feedback = QAFeedback(
        success=False,
        error_code=QAErrorCode.IMPORT_ERROR,
        error_message="ModuleNotFoundError: No module named 'google.cloud.bigquery'",
        error_details={},
    )
    
    structured, nl_summary = enrich_qa_feedback(
        error_code=feedback.error_code.value,
        error_message=feedback.error_message,
        error_details=feedback.error_details,
        test_results=[],
    )
    
    feedback.structured_feedback = structured
    feedback.natural_language_summary = nl_summary
    
    # Verify it's identified as missing dependency
    assert feedback.structured_feedback["type"] == "deps.missing_package"
    
    # Verify it recommends the correct package
    changes = feedback.structured_feedback.get("recommended_spec_changes", [])
    dep_change = next((c for c in changes if c.get("path") == "python_dependencies"), None)
    assert dep_change is not None
    assert "google-cloud-bigquery" in dep_change.get("value", "")
    
    # Verify evidence includes the module name
    assert feedback.structured_feedback.get("evidence", {}).get("missing_module") == "google.cloud.bigquery"


