import os
import sys
from dataclasses import dataclass
from typing import Optional, Dict

import pytest

# Add parent directory for imports (same convention as other tests in this package)
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from utils.url_validator import validate_url, URLValidationError
from utils.html_extractor import extract_and_score, meets_quality_threshold
from utils.docs_fetcher import DocsResearcher, DocSource, SourceResult
from utils.openapi_discovery import (
    OpenAPIDiscoveryResult,
    OpenAPIEndpoint,
    SecurityScheme,
    AuthSchemeType,
    DiscoveryStage,
)


def test_url_validator_blocks_localhost_even_in_dev():
    res = validate_url("https://localhost/docs", service_name="stripe", skip_dns_check=True)
    assert res.valid is False
    assert res.error == URLValidationError.BLOCKED_HOST


def test_url_validator_blocks_metadata_ip():
    res = validate_url("https://169.254.169.254/latest/meta-data", service_name="aws", skip_dns_check=True)
    assert res.valid is False
    # Could be blocked host or private ip depending on parsing
    assert res.error in {URLValidationError.BLOCKED_HOST, URLValidationError.PRIVATE_IP}


def test_html_extractor_quality_score_reasonable_for_api_docs():
    # Ensure we exceed min_chars (500) to avoid length penalty dominating.
    filler = "This documentation describes API authentication and endpoints. " * 30
    html = f"""
    <html>
      <main>
        <h1>Authentication</h1>
        <p>Use the Authorization header: Authorization: Bearer &lt;token&gt;</p>
        <p>GET /users returns a list of users. POST /users creates a user.</p>
        <pre><code>curl -H 'Authorization: Bearer TOKEN' https://api.example.com/users</code></pre>
        <p>{filler}</p>
      </main>
    </html>
    """
    extraction = extract_and_score(html)
    assert extraction.success is True
    assert extraction.quality_score >= 0.5
    assert meets_quality_threshold(extraction) is True


@pytest.mark.asyncio
async def test_docs_race_prefers_openapi_when_available(monkeypatch):
    async def _fake_openapi(*args, **kwargs):
        return SourceResult(
            success=True,
            source=DocSource.OPENAPI,
            documentation="# X\n\n## Endpoints\n- GET /users",
            quality_score=0.9,
            confidence=0.95,
            url="https://api.example.com/openapi.json",
            openapi_result=OpenAPIDiscoveryResult(
                success=True,
                spec_url="https://api.example.com/openapi.json",
                spec_version="openapi3",
                discovery_stage=DiscoveryStage.METADATA,
                security_schemes=[
                    SecurityScheme(
                        name="BearerAuth",
                        scheme_type=AuthSchemeType.HTTP_BEARER,
                        http_scheme="bearer",
                    )
                ],
                endpoints=[
                    OpenAPIEndpoint(path="/users", method="GET", summary="List users"),
                ],
                confidence=0.95,
            ),
            auth_info={"type": "bearer", "header_name": "Authorization", "header_prefix": "Bearer"},
        )

    async def _fake_official(*args, **kwargs):
        return SourceResult(success=False, source=DocSource.OFFICIAL_DOCS, error="no docs")

    async def _fake_context7(*args, **kwargs):
        return SourceResult(success=False, source=DocSource.CONTEXT7, error="no ctx7")

    monkeypatch.setattr(DocsResearcher, "_fetch_openapi", _fake_openapi)
    monkeypatch.setattr(DocsResearcher, "_fetch_official_docs", _fake_official)
    monkeypatch.setattr(DocsResearcher, "_fetch_context7", _fake_context7)

    r = DocsResearcher()
    out = await r.research(service_name="x", category="api_saas")
    assert out.success is True
    assert out.source == DocSource.OPENAPI
    assert out.openapi_result is not None
    assert out.auth_info is not None


def test_tool_generator_has_no_cursor_ide_runtime_paths():
    # We explicitly allow normal DB cursor usage, but disallow references to the Cursor IDE
    # runtime directories like ~/.cursor or /.cursor.
    base = os.path.dirname(os.path.dirname(__file__))  # tool_generator/
    # Build banned substrings without embedding them literally in this file,
    # so grep-based checks on the repo don't flag this test itself.
    dot_cursor = "." + "cursor"
    slash_dot_cursor = "/." + "cursor/"
    backslash_dot_cursor = "\\" + ".cursor" + "\\"
    banned_substrings = [
        slash_dot_cursor,
        backslash_dot_cursor,
        dot_cursor + "/plans",
        dot_cursor + "/projects",
        "agent-" + "transcripts",
    ]

    for root, _dirs, files in os.walk(base):
        for fn in files:
            if not fn.endswith((".py", ".yaml", ".yml", ".j2", ".json")):
                continue
            path = os.path.join(root, fn)
            # Avoid self-referential failure: this test file contains the banned substrings
            # in its own allowlist.
            if os.path.abspath(path) == os.path.abspath(__file__):
                continue
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read()
            except Exception:
                continue
            for banned in banned_substrings:
                assert banned not in content, f"Found Cursor IDE path '{banned}' in {path}"

