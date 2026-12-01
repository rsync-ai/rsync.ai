"""
QA Feedback Enricher

Converts raw QA failures into actionable, semantically-rich feedback for the Architect.

This module produces:
1. Structured feedback with failure taxonomy and recommended spec changes
2. Natural language summaries that guide the LLM to change its hypothesis

Failure taxonomy types:
- auth.header_mismatch: Wrong auth header name
- auth.prefix_mismatch: Wrong/missing header prefix (e.g., "Bearer " vs "")
- auth.duplicate_headers: Sent Authorization when forbidden
- auth.type_mismatch: Wrong auth type (bearer vs api_key vs oauth2)
- context7.auth_contradiction: Docs specify different auth than spec
- context7.endpoint_contradiction: Resource endpoint not in docs
- context7.param_contradiction: Pagination/limit params don't match docs
- deps.missing_package: Import failed due to missing pip dependency
- runtime.exception: General runtime error
- syntax.error: Python syntax error in generated code

VERSION: 1.0.0
"""

import re
import logging
from typing import Dict, Any, List, Optional, Tuple
from dataclasses import dataclass, field
from enum import Enum

logger = logging.getLogger(__name__)


class FailureType(str, Enum):
    """Taxonomy of QA failure types"""
    # Auth failures
    AUTH_HEADER_MISMATCH = "auth.header_mismatch"
    AUTH_PREFIX_MISMATCH = "auth.prefix_mismatch"
    AUTH_DUPLICATE_HEADERS = "auth.duplicate_headers"
    AUTH_TYPE_MISMATCH = "auth.type_mismatch"
    AUTH_GENERIC = "auth.generic"

    # Context7 contradictions
    CONTEXT7_AUTH_CONTRADICTION = "context7.auth_contradiction"
    CONTEXT7_ENDPOINT_CONTRADICTION = "context7.endpoint_contradiction"
    CONTEXT7_PARAM_CONTRADICTION = "context7.param_contradiction"

    # Dependency failures
    DEPS_MISSING_PACKAGE = "deps.missing_package"

    # Runtime/syntax
    SYNTAX_ERROR = "syntax.error"
    RUNTIME_EXCEPTION = "runtime.exception"

    # Response-shape mismatches — the connector ran the operation against
    # the mock but its parsed response was missing a field the test asserted.
    # Most common case in iteration loops; needs its own enrichment so the
    # architect gets actionable diffs instead of empty recommended_changes.
    MISSING_FIELD = "response.missing_field"
    SCHEMA_MISMATCH = "response.schema_mismatch"

    # Generic
    UNKNOWN = "unknown"


@dataclass
class SpecChange:
    """A recommended change to the connector spec"""
    path: str  # e.g., "auth.header_name", "python_dependencies"
    action: str  # "set", "append", "remove"
    value: Any
    reason: str = ""
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path,
            "action": self.action,
            "value": self.value,
            "reason": self.reason,
        }


@dataclass
class EnrichedFeedback:
    """Enriched QA feedback with structured hints and NL summary"""
    failure_type: FailureType
    recommended_spec_changes: List[SpecChange] = field(default_factory=list)
    evidence: Dict[str, Any] = field(default_factory=dict)
    natural_language_summary: str = ""
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "type": self.failure_type.value,
            "recommended_spec_changes": [c.to_dict() for c in self.recommended_spec_changes],
            "evidence": self.evidence,
        }


class QAFeedbackEnricher:
    """
    Enriches raw QA failures into actionable feedback for the Architect.
    
    Usage:
        enricher = QAFeedbackEnricher()
        enriched = enricher.enrich(
            error_code="AUTH_FAIL",
            error_message="test_connection failed against mock",
            error_details={...},
            test_results=[...],
        )
        # enriched.to_dict() -> structured_feedback
        # enriched.natural_language_summary -> NL summary
    """
    
    def enrich(
        self,
        error_code: str,
        error_message: str,
        error_details: Dict[str, Any],
        test_results: List[Dict[str, Any]],
    ) -> EnrichedFeedback:
        """
        Main entry point: analyze failure and produce enriched feedback.
        """
        # Try specialized enrichers in priority order
        enriched = None
        
        # 1. Auth failures (highest signal)
        if error_code == "AUTH_FAIL" or "auth" in error_message.lower():
            enriched = self._enrich_auth_failure(error_details, test_results)
        
        # 2. Import/dependency failures
        elif error_code == "IMPORT_ERROR" or "modulenotfounderror" in error_message.lower():
            enriched = self._enrich_import_failure(error_message, error_details, test_results)
        
        # 3. Syntax errors
        elif error_code == "SYNTAX_ERROR":
            enriched = self._enrich_syntax_failure(error_message, error_details)
        
        # 4. Context7 capability contradictions
        elif error_code == "OPERATION_FAILED":
            # Context7 failures show up as OPERATION_FAILED with structured mismatch fields,
            # and/or the error message mentioning "context7".
            ctx7_keys = {"auth_expected", "auth_actual", "endpoint_mismatches", "param_mismatches"}
            has_ctx7_fields = any(k in (error_details or {}) for k in ctx7_keys)
            mentions_ctx7 = "context7" in (error_message or "").lower()
            if has_ctx7_fields or mentions_ctx7:
                enriched = self._enrich_context7_failure(error_details)

        # 5. Response-shape mismatches (MISSING_FIELD / SCHEMA_MISMATCH).
        # The connector ran the operation but parsed-response was missing a
        # field the mock test asserted. Extract the field name from the
        # error string and tell the architect to align the operation's
        # response_schema. This is the most common failure mode for any
        # connector generated from an OpenAPI spec where the mock profile
        # is richer than what the connector deserializes.
        elif error_code in ("MISSING_FIELD", "SCHEMA_MISMATCH"):
            enriched = self._enrich_response_shape_failure(
                error_code=error_code,
                error_message=error_message,
                error_details=error_details,
                test_results=test_results,
            )

        # 6. Fallback to generic enrichment
        if enriched is None:
            enriched = self._enrich_generic_failure(error_code, error_message, error_details)

        return enriched
    
    # =========================================================================
    # AUTH FAILURE ENRICHMENT
    # =========================================================================
    
    def _enrich_auth_failure(
        self,
        error_details: Dict[str, Any],
        test_results: List[Dict[str, Any]],
    ) -> EnrichedFeedback:
        """
        Enrich auth failures using expected_auth and mock_last_request evidence.
        """
        expected_auth = error_details.get("expected_auth") or {}
        mock_last_request = error_details.get("mock_last_request") or {}
        
        # Extract what was expected vs what was sent
        expected_header = expected_auth.get("auth_header", "")
        expected_prefix = expected_auth.get("token_prefix", "")
        expected_type = expected_auth.get("auth_type", "")
        
        sent_headers = mock_last_request.get("headers") or {}
        response_status = mock_last_request.get("response_status")
        
        # Detect specific auth issues
        failure_type = FailureType.AUTH_GENERIC
        changes: List[SpecChange] = []
        evidence: Dict[str, Any] = {
            "expected": expected_auth,
            "sent_headers": list(sent_headers.keys()) if sent_headers else [],
            "response_status": response_status,
        }
        
        # Check for duplicate/forbidden headers (400 response)
        if response_status == 400:
            # Mock returns 400 when forbidden headers are sent
            if "Authorization" in sent_headers and expected_header.lower() != "authorization":
                failure_type = FailureType.AUTH_DUPLICATE_HEADERS
                changes.append(SpecChange(
                    path="auth.header_name",
                    action="set",
                    value=expected_header,
                    reason=f"API requires '{expected_header}' header, but connector sent 'Authorization'"
                ))
                if not expected_prefix:
                    changes.append(SpecChange(
                        path="auth.header_prefix",
                        action="set",
                        value="",
                        reason="This API uses no prefix (raw token), not 'Bearer '"
                    ))
        
        # Check for header name mismatch (401 with wrong header)
        elif response_status == 401:
            if expected_header and expected_header.lower() != "authorization":
                # Custom header required but Authorization was sent
                has_auth_header = "Authorization" in sent_headers
                has_expected_header = expected_header in sent_headers
                
                if has_auth_header and not has_expected_header:
                    failure_type = FailureType.AUTH_HEADER_MISMATCH
                    changes.append(SpecChange(
                        path="auth.header_name",
                        action="set",
                        value=expected_header,
                        reason=f"API requires '{expected_header}' header, not 'Authorization'"
                    ))
            
            # Check prefix mismatch
            if expected_header and expected_header in sent_headers:
                sent_value = str(sent_headers.get(expected_header, ""))
                if expected_prefix and not sent_value.startswith(expected_prefix.strip()):
                    failure_type = FailureType.AUTH_PREFIX_MISMATCH
                    changes.append(SpecChange(
                        path="auth.header_prefix",
                        action="set",
                        value=expected_prefix.strip(),
                        reason=f"Token should have prefix '{expected_prefix.strip()}'"
                    ))
                elif not expected_prefix and sent_value.lower().startswith("bearer "):
                    failure_type = FailureType.AUTH_PREFIX_MISMATCH
                    changes.append(SpecChange(
                        path="auth.header_prefix",
                        action="set",
                        value="",
                        reason="This API uses no prefix (raw token), remove 'Bearer' prefix"
                    ))
        
        # Determine auth type recommendation if needed
        if expected_type and expected_type not in ["unknown", ""]:
            auth_type_map = {
                "api_key": "api_key",
                "bearer": "bearer",
                "oauth2": "oauth2",
                "oauth": "oauth2",
                "basic": "basic",
            }
            recommended_type = auth_type_map.get(expected_type.lower(), expected_type)
            if recommended_type:
                changes.append(SpecChange(
                    path="auth.type",
                    action="set",
                    value=recommended_type,
                    reason=f"API authentication uses '{recommended_type}' pattern"
                ))
        
        # Generate NL summary
        nl_summary = self._generate_auth_nl_summary(
            failure_type, expected_auth, sent_headers, changes
        )
        
        return EnrichedFeedback(
            failure_type=failure_type,
            recommended_spec_changes=changes,
            evidence=evidence,
            natural_language_summary=nl_summary,
        )
    
    def _generate_auth_nl_summary(
        self,
        failure_type: FailureType,
        expected_auth: Dict[str, Any],
        sent_headers: Dict[str, str],
        changes: List[SpecChange],
    ) -> str:
        """Generate natural language summary for auth failures."""
        parts = []
        
        header = expected_auth.get("auth_header", "")
        prefix = expected_auth.get("token_prefix", "")
        
        if failure_type == FailureType.AUTH_DUPLICATE_HEADERS:
            parts.append(
                f"The connector sent an 'Authorization' header, but this API requires "
                f"authentication via the '{header}' header instead."
            )
            parts.append(
                "The mock server returned HTTP 400 because duplicate/forbidden auth headers were detected."
            )
        elif failure_type == FailureType.AUTH_HEADER_MISMATCH:
            parts.append(
                f"Authentication failed because the connector used the wrong header. "
                f"Expected: '{header}', but 'Authorization' was sent."
            )
        elif failure_type == FailureType.AUTH_PREFIX_MISMATCH:
            if prefix:
                parts.append(
                    f"The auth header value needs the prefix '{prefix.strip()}' but it was missing or different."
                )
            else:
                parts.append(
                    "This API expects the raw token without any prefix (no 'Bearer '), "
                    "but the connector added a 'Bearer' prefix."
                )
        else:
            parts.append("Authentication failed against the mock server.")
        
        # Add recommended changes summary
        if changes:
            parts.append("\n\nRecommended spec changes:")
            for c in changes[:3]:  # Limit to top 3
                parts.append(f"  - Set {c.path} = '{c.value}' ({c.reason})")
        
        return "\n".join(parts)
    
    # =========================================================================
    # IMPORT/DEPENDENCY FAILURE ENRICHMENT
    # =========================================================================
    
    def _enrich_import_failure(
        self,
        error_message: str,
        error_details: Dict[str, Any],
        test_results: List[Dict[str, Any]],
    ) -> EnrichedFeedback:
        """
        Enrich import failures by parsing ModuleNotFoundError.
        """
        changes: List[SpecChange] = []
        evidence: Dict[str, Any] = {}
        
        # Extract module name from error
        # Pattern: "ModuleNotFoundError: No module named 'X'"
        module_match = re.search(r"No module named ['\"]([^'\"]+)['\"]", error_message)
        if not module_match:
            # Try in error_details or test_results
            for tr in test_results:
                err = str(tr.get("error", ""))
                module_match = re.search(r"No module named ['\"]([^'\"]+)['\"]", err)
                if module_match:
                    break
        
        missing_module = module_match.group(1) if module_match else None
        
        if missing_module:
            # Map common module names to pip packages
            package_map = {
                "requests": "requests>=2.28.0",
                "boto3": "boto3>=1.26.0",
                "google.cloud.bigquery": "google-cloud-bigquery>=3.0.0",
                "google.cloud": "google-cloud-core>=2.0.0",
                "pymongo": "pymongo>=4.0.0",
                "psycopg2": "psycopg2-binary>=2.9.0",
                "pymysql": "PyMySQL==1.1.3",
                "redis": "redis>=5.0.0",
                "elasticsearch": "elasticsearch>=8.0.0",
                "httpx": "httpx>=0.24.0",
                "aiohttp": "aiohttp>=3.8.0",
            }
            
            # Get base module (e.g., "google.cloud.bigquery" -> "google.cloud.bigquery")
            base_module = missing_module.split(".")[0]
            pip_package = package_map.get(missing_module) or package_map.get(base_module)
            
            if not pip_package:
                # Default: assume module name is the package name
                pip_package = f"{base_module}>=0.1.0"
            
            changes.append(SpecChange(
                path="python_dependencies",
                action="append",
                value=pip_package,
                reason=f"Missing import: '{missing_module}'"
            ))
            
            evidence["missing_module"] = missing_module
            evidence["suggested_package"] = pip_package
        
        nl_summary = self._generate_import_nl_summary(missing_module, changes)
        
        return EnrichedFeedback(
            failure_type=FailureType.DEPS_MISSING_PACKAGE,
            recommended_spec_changes=changes,
            evidence=evidence,
            natural_language_summary=nl_summary,
        )
    
    def _generate_import_nl_summary(
        self,
        missing_module: Optional[str],
        changes: List[SpecChange],
    ) -> str:
        """Generate NL summary for import failures."""
        if missing_module:
            parts = [
                f"The connector failed to import the module '{missing_module}'.",
                "This indicates a missing dependency in the spec's python_dependencies list.",
            ]
            if changes:
                parts.append(f"\nRecommended: Add '{changes[0].value}' to python_dependencies.")
        else:
            parts = [
                "An import error occurred but the specific missing module could not be determined.",
                "Review the python_dependencies list and ensure all required packages are included.",
            ]
        
        return "\n".join(parts)
    
    # =========================================================================
    # SYNTAX ERROR ENRICHMENT
    # =========================================================================
    
    def _enrich_syntax_failure(
        self,
        error_message: str,
        error_details: Dict[str, Any],
    ) -> EnrichedFeedback:
        """Enrich syntax errors with line/offset info."""
        evidence: Dict[str, Any] = {}
        
        # Extract line number if available
        line_match = re.search(r"line (\d+)", error_message)
        if line_match:
            evidence["line"] = int(line_match.group(1))
        
        # Extract from error_details
        if error_details.get("line"):
            evidence["line"] = error_details["line"]
        if error_details.get("offset"):
            evidence["offset"] = error_details["offset"]
        
        nl_summary = (
            f"Python syntax error detected in generated code. "
            f"{error_message}\n\n"
            "This usually indicates a template rendering issue. "
            "Review the connector.py.j2 template for Jinja2 syntax errors or "
            "incomplete code blocks."
        )
        
        return EnrichedFeedback(
            failure_type=FailureType.SYNTAX_ERROR,
            recommended_spec_changes=[],
            evidence=evidence,
            natural_language_summary=nl_summary,
        )
    
    # =========================================================================
    # CONTEXT7 CONTRADICTION ENRICHMENT
    # =========================================================================
    
    def _enrich_context7_failure(
        self,
        error_details: Dict[str, Any],
    ) -> EnrichedFeedback:
        """
        Enrich Context7 capability validation contradictions.
        """
        changes: List[SpecChange] = []
        evidence: Dict[str, Any] = {}
        failure_type = FailureType.CONTEXT7_AUTH_CONTRADICTION
        
        # Check for auth contradiction
        auth_expected = error_details.get("auth_expected")
        auth_actual = error_details.get("auth_actual")
        
        if auth_expected and auth_actual and auth_expected != auth_actual:
            evidence["auth_expected"] = auth_expected
            evidence["auth_actual"] = auth_actual
            
            changes.append(SpecChange(
                path="auth.type",
                action="set",
                value=auth_expected,
                reason=f"Context7 docs indicate auth type '{auth_expected}', not '{auth_actual}'"
            ))
        
        # Check for endpoint contradictions
        endpoint_mismatches = error_details.get("endpoint_mismatches") or []
        if endpoint_mismatches:
            failure_type = FailureType.CONTEXT7_ENDPOINT_CONTRADICTION
            evidence["endpoint_mismatches"] = endpoint_mismatches[:5]  # Limit
            
            # Suggest removing contradicting resources
            for mismatch in endpoint_mismatches[:3]:
                resource_name = mismatch.get("resource")
                if resource_name:
                    changes.append(SpecChange(
                        path="resources",
                        action="remove",
                        value=resource_name,
                        reason=f"Endpoint '{mismatch.get('endpoint')}' not found in docs"
                    ))
        
        # Check for param contradictions
        param_mismatches = error_details.get("param_mismatches") or []
        if param_mismatches:
            failure_type = FailureType.CONTEXT7_PARAM_CONTRADICTION
            evidence["param_mismatches"] = param_mismatches[:5]
            
            for mismatch in param_mismatches[:2]:
                resource_name = mismatch.get("resource")
                param = mismatch.get("param")
                doc_params = mismatch.get("doc_params") or []
                if doc_params:
                    changes.append(SpecChange(
                        path=f"resources.{resource_name}.pagination_param",
                        action="set",
                        value=doc_params[0] if doc_params else "offset",
                        reason=f"Docs show params: {doc_params}"
                    ))
        
        nl_summary = self._generate_context7_nl_summary(failure_type, evidence, changes)
        
        return EnrichedFeedback(
            failure_type=failure_type,
            recommended_spec_changes=changes,
            evidence=evidence,
            natural_language_summary=nl_summary,
        )
    
    def _generate_context7_nl_summary(
        self,
        failure_type: FailureType,
        evidence: Dict[str, Any],
        changes: List[SpecChange],
    ) -> str:
        """Generate NL summary for Context7 contradictions."""
        parts = []
        
        if failure_type == FailureType.CONTEXT7_AUTH_CONTRADICTION:
            expected = evidence.get("auth_expected", "unknown")
            actual = evidence.get("auth_actual", "unknown")
            parts.append(
                f"The generated spec uses auth type '{actual}', but Context7 documentation "
                f"indicates this API uses '{expected}' authentication."
            )
        elif failure_type == FailureType.CONTEXT7_ENDPOINT_CONTRADICTION:
            mismatches = evidence.get("endpoint_mismatches", [])
            parts.append(
                f"The generated spec includes {len(mismatches)} resource endpoint(s) that "
                f"don't match the documented API endpoints."
            )
            for m in mismatches[:3]:
                parts.append(f"  - Resource '{m.get('resource')}' endpoint '{m.get('endpoint')}' not in docs")
        elif failure_type == FailureType.CONTEXT7_PARAM_CONTRADICTION:
            parts.append(
                "The pagination parameters in the spec don't match what's documented in the API."
            )
        
        if changes:
            parts.append("\n\nRecommended spec changes:")
            for c in changes[:3]:
                parts.append(f"  - {c.action.capitalize()} {c.path} = '{c.value}'")
        
        return "\n".join(parts)
    
    # =========================================================================
    # RESPONSE-SHAPE FAILURE ENRICHMENT (MISSING_FIELD / SCHEMA_MISMATCH)
    # =========================================================================

    # Patterns that pull a field name out of common test error strings.
    # The QA harness uses messages like:
    #   "Missing field 'pet_id' in response"
    #   "response missing required key 'data'"
    #   "AssertionError: 'status' not in response"
    #   "KeyError: 'items'"
    _MISSING_FIELD_PATTERNS = (
        re.compile(r"missing\s+(?:required\s+)?(?:field|key|attribute)\s+['\"]([\w\.\-/\[\]]+)['\"]", re.IGNORECASE),
        re.compile(r"['\"]([\w\.\-/\[\]]+)['\"]\s+not\s+in\s+response", re.IGNORECASE),
        re.compile(r"keyerror:\s*['\"]([\w\.\-/\[\]]+)['\"]", re.IGNORECASE),
        re.compile(r"response\s+missing\s+['\"]([\w\.\-/\[\]]+)['\"]", re.IGNORECASE),
        re.compile(r"expected\s+(?:field|key)\s+['\"]([\w\.\-/\[\]]+)['\"]", re.IGNORECASE),
    )

    def _enrich_response_shape_failure(
        self,
        error_code: str,
        error_message: str,
        error_details: Dict[str, Any],
        test_results: List[Dict[str, Any]],
    ) -> EnrichedFeedback:
        """Enrich MISSING_FIELD / SCHEMA_MISMATCH.

        Strategy: pull the missing field name out of the error string
        (or the failing test's error/response_sample), and emit a
        recommended spec change instructing the architect to include
        that field in the operation's response_schema. Generic across
        every connector — works equally for Petstore, Stripe, Twilio,
        any API whose generated connector under-deserializes its
        response shape.
        """
        evidence: Dict[str, Any] = {"error_code": error_code}
        if error_message:
            evidence["error_message"] = error_message[:500]

        # Try to find the failing test result to attach operation context.
        failing_op: Optional[str] = None
        failing_test: Optional[str] = None
        response_sample: Optional[Any] = None
        candidate_strings: List[str] = [error_message or ""]
        for tr in test_results or []:
            if tr.get("passed"):
                continue
            failing_op = failing_op or tr.get("operation")
            failing_test = failing_test or tr.get("name")
            if tr.get("error"):
                candidate_strings.append(str(tr["error"]))
            if tr.get("response_sample"):
                response_sample = tr["response_sample"]
            break  # only the first failure matters for the retry hint

        # Extract the missing field name from the strongest signal we have.
        missing_field: Optional[str] = None
        for s in candidate_strings:
            for rx in self._MISSING_FIELD_PATTERNS:
                m = rx.search(s)
                if m:
                    missing_field = m.group(1)
                    break
            if missing_field:
                break

        if failing_op:
            evidence["operation"] = failing_op
        if failing_test:
            evidence["test"] = failing_test
        if missing_field:
            evidence["missing_field"] = missing_field
        if response_sample is not None:
            # Kept for the log and the UI. It does not reach a model:
            # architect._build_retry_context reads only expected, sent_headers
            # and missing_module from evidence.
            evidence["response_sample"] = str(response_sample)[:500]

        changes: List[SpecChange] = []
        if missing_field and failing_op:
            changes.append(SpecChange(
                path=f"operations[{failing_op}].response_schema",
                action="ensure_field",
                value=missing_field,
                reason=(
                    f"QA test '{failing_test or 'unknown'}' asserted that the "
                    f"operation '{failing_op}' response includes the field "
                    f"'{missing_field}'. Update the operation's response_schema "
                    f"(and the connector's response parser) to include this field."
                ),
            ))
        elif missing_field:
            changes.append(SpecChange(
                path="operations[*].response_schema",
                action="ensure_field",
                value=missing_field,
                reason=(
                    f"QA detected a missing response field '{missing_field}'. "
                    f"Ensure operations that return this resource include the "
                    f"field in their response_schema."
                ),
            ))

        # NL summary the architect prompt will read.
        nl_parts: List[str] = []
        if error_code == "MISSING_FIELD":
            nl_parts.append(
                "QA failed because the generated connector returned a "
                "response that was missing a field the test expected."
            )
        else:
            nl_parts.append(
                "QA failed because the generated connector's response shape "
                "did not match the expected schema."
            )
        if missing_field and failing_op:
            nl_parts.append(
                f"Field: '{missing_field}'. Operation: '{failing_op}'."
            )
        elif missing_field:
            nl_parts.append(f"Field: '{missing_field}'.")
        if changes:
            nl_parts.append(
                "Recommended: update the operation's response_schema to "
                "include this field, and ensure the connector's response "
                "parser surfaces it from the upstream API payload."
            )
        else:
            # No field name parsed — give the architect a targeted nudge anyway.
            nl_parts.append(
                "The field name could not be extracted from the test error. "
                "Review the failing test's `error` and `response_sample` and "
                "align the operation's response_schema with the asserted shape."
            )
        nl_summary = "\n".join(nl_parts)

        failure_type = (
            FailureType.MISSING_FIELD
            if error_code == "MISSING_FIELD"
            else FailureType.SCHEMA_MISMATCH
        )
        return EnrichedFeedback(
            failure_type=failure_type,
            recommended_spec_changes=changes,
            evidence=evidence,
            natural_language_summary=nl_summary,
        )

    # =========================================================================
    # GENERIC FALLBACK ENRICHMENT
    # =========================================================================

    def _enrich_generic_failure(
        self,
        error_code: str,
        error_message: str,
        error_details: Dict[str, Any],
    ) -> EnrichedFeedback:
        """Fallback enrichment for unrecognized failure types."""
        failure_type = FailureType.UNKNOWN
        
        # Try to map error_code to a failure type
        code_map = {
            "SYNTAX_ERROR": FailureType.SYNTAX_ERROR,
            "IMPORT_ERROR": FailureType.DEPS_MISSING_PACKAGE,
            "AUTH_FAIL": FailureType.AUTH_GENERIC,
            "RUNTIME_ERROR": FailureType.RUNTIME_EXCEPTION,
        }
        failure_type = code_map.get(error_code, FailureType.UNKNOWN)
        
        nl_summary = (
            f"QA validation failed with error code '{error_code}'.\n"
            f"Error: {error_message}\n\n"
            "Review the error details and test results to identify the root cause. "
            "Consider adjusting auth configuration, dependencies, or resource definitions."
        )
        
        return EnrichedFeedback(
            failure_type=failure_type,
            recommended_spec_changes=[],
            evidence={"error_code": error_code, "error_message": error_message[:500]},
            natural_language_summary=nl_summary,
        )


# Convenience function for direct use
def enrich_qa_feedback(
    error_code: str,
    error_message: str,
    error_details: Dict[str, Any],
    test_results: List[Dict[str, Any]],
) -> Tuple[Dict[str, Any], str]:
    """
    Convenience function to enrich QA feedback.
    
    Returns:
        Tuple of (structured_feedback dict, natural_language_summary string)
    """
    enricher = QAFeedbackEnricher()
    enriched = enricher.enrich(error_code, error_message, error_details, test_results)
    return enriched.to_dict(), enriched.natural_language_summary
