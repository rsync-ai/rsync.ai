"""
Tests for QA Feedback Enricher

Verifies that the enricher produces semantically-rich feedback for common failure modes:
- Auth header mismatch
- Auth prefix mismatch
- Duplicate/forbidden auth headers
- Missing dependencies (import errors)
- Context7 contradictions
"""

import pytest
from typing import Dict, Any, List

from agents.tool_generator.utils.qa_feedback_enricher import (
    QAFeedbackEnricher,
    FailureType,
    enrich_qa_feedback,
)


class TestAuthFailureEnrichment:
    """Tests for auth-related failure enrichment."""
    
    def test_auth_duplicate_headers_produces_specific_guidance(self):
        """
        When mock returns 400 (forbidden headers detected),
        enricher should identify auth.duplicate_headers and recommend correct header.
        """
        enricher = QAFeedbackEnricher()
        
        error_details = {
            "expected_auth": {
                "auth_header": "X-API-Key",
                "token_prefix": "",
                "auth_type": "api_key",
            },
            "mock_last_request": {
                "headers": {"Authorization": "Bearer test-token-123"},
                "response_status": 400,
            },
        }
        
        enriched = enricher.enrich(
            error_code="AUTH_FAIL",
            error_message="test_connection failed against mock",
            error_details=error_details,
            test_results=[],
        )
        
        # Should identify correct failure type
        assert enriched.failure_type == FailureType.AUTH_DUPLICATE_HEADERS
        
        # Should have recommended changes
        assert len(enriched.recommended_spec_changes) >= 1
        
        # Should recommend setting auth.header_name to X-API-Key
        header_change = next(
            (c for c in enriched.recommended_spec_changes if c.path == "auth.header_name"),
            None
        )
        assert header_change is not None
        assert header_change.value == "X-API-Key"
        
        # Should have meaningful NL summary mentioning the issue
        assert "X-API-Key" in enriched.natural_language_summary
        assert "Authorization" in enriched.natural_language_summary
    
    def test_auth_prefix_mismatch_bearer_vs_none(self):
        """
        When API expects no prefix but connector sent Bearer,
        enricher should identify auth.prefix_mismatch.
        """
        enricher = QAFeedbackEnricher()
        
        error_details = {
            "expected_auth": {
                "auth_header": "X-Shopify-Access-Token",
                "token_prefix": "",  # No prefix expected
                "auth_type": "api_key",
            },
            "mock_last_request": {
                "headers": {"X-Shopify-Access-Token": "Bearer test-token"},
                "response_status": 401,
            },
        }
        
        enriched = enricher.enrich(
            error_code="AUTH_FAIL",
            error_message="401 Unauthorized",
            error_details=error_details,
            test_results=[],
        )
        
        assert enriched.failure_type == FailureType.AUTH_PREFIX_MISMATCH
        
        # Should recommend setting header_prefix to empty
        prefix_change = next(
            (c for c in enriched.recommended_spec_changes if c.path == "auth.header_prefix"),
            None
        )
        assert prefix_change is not None
        assert prefix_change.value == ""
        
        # NL summary should mention removing Bearer
        assert "Bearer" in enriched.natural_language_summary or "prefix" in enriched.natural_language_summary.lower()
    
    def test_auth_header_mismatch_authorization_vs_custom(self):
        """
        When API expects custom header but connector sent Authorization,
        enricher should identify auth.header_mismatch.
        """
        enricher = QAFeedbackEnricher()
        
        error_details = {
            "expected_auth": {
                "auth_header": "X-API-Token",
                "token_prefix": "",
                "auth_type": "api_key",
            },
            "mock_last_request": {
                "headers": {"Authorization": "Bearer test"},
                "response_status": 401,
            },
        }
        
        enriched = enricher.enrich(
            error_code="AUTH_FAIL",
            error_message="401 Unauthorized",
            error_details=error_details,
            test_results=[],
        )
        
        assert enriched.failure_type == FailureType.AUTH_HEADER_MISMATCH
        
        # Should recommend correct header
        header_change = next(
            (c for c in enriched.recommended_spec_changes if c.path == "auth.header_name"),
            None
        )
        assert header_change is not None
        assert header_change.value == "X-API-Token"


class TestImportFailureEnrichment:
    """Tests for import/dependency failure enrichment."""
    
    def test_missing_module_produces_dependency_recommendation(self):
        """
        When smoke test fails with ModuleNotFoundError,
        enricher should identify deps.missing_package and suggest pip package.
        """
        enricher = QAFeedbackEnricher()
        
        enriched = enricher.enrich(
            error_code="IMPORT_ERROR",
            error_message="ModuleNotFoundError: No module named 'requests'",
            error_details={},
            test_results=[],
        )
        
        assert enriched.failure_type == FailureType.DEPS_MISSING_PACKAGE
        
        # Should recommend adding requests to dependencies
        dep_change = next(
            (c for c in enriched.recommended_spec_changes if c.path == "python_dependencies"),
            None
        )
        assert dep_change is not None
        assert dep_change.action == "append"
        assert "requests" in dep_change.value
        
        # Evidence should include missing module
        assert enriched.evidence.get("missing_module") == "requests"
    
    def test_missing_google_cloud_module(self):
        """
        When google.cloud.bigquery is missing, should suggest correct package.
        """
        enricher = QAFeedbackEnricher()
        
        enriched = enricher.enrich(
            error_code="IMPORT_ERROR",
            error_message="ModuleNotFoundError: No module named 'google.cloud.bigquery'",
            error_details={},
            test_results=[],
        )
        
        assert enriched.failure_type == FailureType.DEPS_MISSING_PACKAGE
        
        dep_change = next(
            (c for c in enriched.recommended_spec_changes if c.path == "python_dependencies"),
            None
        )
        assert dep_change is not None
        assert "google-cloud-bigquery" in dep_change.value
    
    def test_missing_module_in_test_results(self):
        """
        When module error is in test_results rather than error_message,
        enricher should still find it.
        """
        enricher = QAFeedbackEnricher()
        
        test_results = [
            {
                "test": "smoke_import",
                "passed": False,
                "error": "ModuleNotFoundError: No module named 'boto3'",
            }
        ]
        
        enriched = enricher.enrich(
            error_code="IMPORT_ERROR",
            error_message="Smoke test failed",
            error_details={},
            test_results=test_results,
        )
        
        assert enriched.failure_type == FailureType.DEPS_MISSING_PACKAGE
        assert enriched.evidence.get("missing_module") == "boto3"


class TestContext7ContradictionEnrichment:
    """Tests for Context7 capability contradiction enrichment."""
    
    def test_auth_contradiction_produces_recommendation(self):
        """
        When Context7 docs indicate different auth than spec,
        enricher should identify and recommend change.
        """
        enricher = QAFeedbackEnricher()
        
        error_details = {
            "auth_expected": "oauth2",
            "auth_actual": "bearer",
            "endpoint_mismatches": [],
            "param_mismatches": [],
        }
        
        enriched = enricher.enrich(
            error_code="OPERATION_FAILED",
            error_message="context7 capability validation failed",
            error_details=error_details,
            test_results=[],
        )
        
        assert enriched.failure_type == FailureType.CONTEXT7_AUTH_CONTRADICTION
        
        # Should recommend changing auth.type
        auth_change = next(
            (c for c in enriched.recommended_spec_changes if c.path == "auth.type"),
            None
        )
        assert auth_change is not None
        assert auth_change.value == "oauth2"
    
    def test_endpoint_contradiction_suggests_removal(self):
        """
        When resources have endpoints not in docs,
        enricher should suggest removal.
        """
        enricher = QAFeedbackEnricher()
        
        error_details = {
            "auth_expected": None,
            "auth_actual": None,
            "endpoint_mismatches": [
                {"resource": "contacts", "endpoint": "/api/contacts"},
                {"resource": "deals", "endpoint": "/api/deals"},
            ],
            "param_mismatches": [],
        }
        
        enriched = enricher.enrich(
            error_code="OPERATION_FAILED",
            error_message="context7 capability validation failed",
            error_details=error_details,
            test_results=[],
        )
        
        assert enriched.failure_type == FailureType.CONTEXT7_ENDPOINT_CONTRADICTION
        
        # Should have removal recommendations
        removals = [c for c in enriched.recommended_spec_changes if c.action == "remove"]
        assert len(removals) >= 1


class TestConvenienceFunction:
    """Tests for the enrich_qa_feedback convenience function."""
    
    def test_returns_tuple_of_dict_and_string(self):
        """
        The convenience function should return (dict, str).
        """
        structured, nl_summary = enrich_qa_feedback(
            error_code="AUTH_FAIL",
            error_message="test failed",
            error_details={},
            test_results=[],
        )
        
        assert isinstance(structured, dict)
        assert isinstance(nl_summary, str)
        
        # Structured should have expected keys
        assert "type" in structured
        assert "recommended_spec_changes" in structured
        assert "evidence" in structured
    
    def test_handles_empty_inputs(self):
        """
        Should not crash on empty inputs.
        """
        structured, nl_summary = enrich_qa_feedback(
            error_code="",
            error_message="",
            error_details={},
            test_results=[],
        )
        
        assert structured["type"] == "unknown"
        assert nl_summary  # Should have some summary


class TestGenericFallback:
    """Tests for unrecognized failure types."""
    
    def test_unknown_error_code_falls_back_gracefully(self):
        """
        Unknown error codes should produce generic feedback without crashing.
        """
        enricher = QAFeedbackEnricher()
        
        enriched = enricher.enrich(
            error_code="UNKNOWN_CODE",
            error_message="Something unexpected happened",
            error_details={"random": "data"},
            test_results=[],
        )
        
        assert enriched.failure_type == FailureType.UNKNOWN
        assert enriched.natural_language_summary  # Should have some summary
        assert "UNKNOWN_CODE" in enriched.natural_language_summary
