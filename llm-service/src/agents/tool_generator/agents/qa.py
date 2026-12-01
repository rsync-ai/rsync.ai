"""
QA Agent

Validates generated connectors against the Digital Twin mock server.

Responsibilities:
1. Start Mock Server with Chaos Mode enabled
2. Instantiate generated connector
3. Run validation tests (test_connection, discover_schema)
4. Collect and return structured feedback
5. Support bounded retry loop (max 3 iterations)

The QA Agent is the final validation step before a connector
is considered ready for deployment.

VERSION: 1.0.0
"""

import os
import sys
import json
import asyncio
import subprocess
import tempfile
import shutil
import logging
import yaml
import json
from typing import Dict, Any, Optional, List
from datetime import datetime
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from .base import BaseAgent, AgentResult, AgentError

# NOTE: Avoid importing schemas/builders via multiple module paths (creates duplicate classes).
# Prefer package imports first, then fall back to legacy sys.path imports.
try:
    from src.agents.tool_generator.schemas.spec import ConnectorSpec
    from src.agents.tool_generator.schemas.mock import (
        MockProfile,
        ChaosConfig,
        AuthSimulation,
        MockEndpoint,
        MockResponse,
        RequestMatcher,
        HttpMethod,
    )
    from src.agents.tool_generator.mock_server.server import MockServer
    from src.agents.tool_generator.agents.doc_researcher import DocumentationResult
    from src.agents.tool_generator.contracts.registry import get_contract
    from src.agents.tool_generator.utils.qa_error_classifier import QAErrorClassifier, FailureCategory
    from src.agents.tool_generator.utils.qa_feedback_enricher import enrich_qa_feedback
except Exception:
    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
    from schemas.spec import ConnectorSpec
    from schemas.mock import (
        MockProfile,
        ChaosConfig,
        AuthSimulation,
        MockEndpoint,
        MockResponse,
        RequestMatcher,
        HttpMethod,
    )
    from mock_server.server import MockServer
    from agents.doc_researcher import DocumentationResult
    # Try to import registry, fallback to None if not available
    try:
        from contracts.registry import get_contract
    except ImportError:
        get_contract = None
    from utils.qa_error_classifier import QAErrorClassifier, FailureCategory
    from utils.qa_feedback_enricher import enrich_qa_feedback

logger = logging.getLogger(__name__)


# =============================================================================
# QA ERROR CODES
# =============================================================================

class QAErrorCode(str, Enum):
    """Structured error codes for QA feedback"""
    # Connection errors
    AUTH_FAIL = "AUTH_FAIL"
    CONN_TIMEOUT = "CONN_TIMEOUT"
    CONN_REFUSED = "CONN_REFUSED"
    
    # Response errors
    PARSE_ERROR = "PARSE_ERROR"
    SCHEMA_MISMATCH = "SCHEMA_MISMATCH"
    MISSING_FIELD = "MISSING_FIELD"
    
    # Execution errors
    SYNTAX_ERROR = "SYNTAX_ERROR"
    IMPORT_ERROR = "IMPORT_ERROR"
    RUNTIME_ERROR = "RUNTIME_ERROR"
    
    # Validation errors
    CONFIG_INVALID = "CONFIG_INVALID"
    OPERATION_FAILED = "OPERATION_FAILED"
    
    # Success
    SUCCESS = "SUCCESS"


@dataclass
class QAFeedback:
    """
    Structured feedback from QA validation.
    
    This is returned to the Orchestrator for retry decisions.
    
    New in v1.1:
    - structured_feedback: Machine-readable hints with failure taxonomy and recommended spec changes
    - natural_language_summary: LLM-ready summary describing what went wrong and how to fix it
    """
    success: bool
    error_code: QAErrorCode = QAErrorCode.SUCCESS
    error_message: str = ""
    error_details: Dict[str, Any] = field(default_factory=dict)
    
    # Test results
    tests_passed: int = 0
    tests_failed: int = 0
    tests_skipped: int = 0
    test_results: List[Dict[str, Any]] = field(default_factory=list)
    
    # Timing
    execution_time_ms: float = 0
    
    # Suggestions for the Architect (legacy, still populated for backward compatibility)
    suggestions: List[str] = field(default_factory=list)
    
    # NEW: Structured feedback for Architect retries (machine-readable)
    # Contains: type (failure taxonomy), recommended_spec_changes, evidence
    structured_feedback: Dict[str, Any] = field(default_factory=dict)
    
    # NEW: Natural language summary for LLM consumption
    # Provides a human-readable explanation of what went wrong and how to fix it
    natural_language_summary: str = ""
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "success": self.success,
            "error_code": self.error_code.value,
            "error_message": self.error_message,
            "error_details": self.error_details,
            "tests_passed": self.tests_passed,
            "tests_failed": self.tests_failed,
            "tests_skipped": self.tests_skipped,
            "test_results": self.test_results,
            "execution_time_ms": self.execution_time_ms,
            "suggestions": self.suggestions,
            "structured_feedback": self.structured_feedback,
            "natural_language_summary": self.natural_language_summary,
        }


@dataclass
class ValidationTest:
    """Definition of a validation test"""
    name: str
    operation: str
    params: Dict[str, Any] = field(default_factory=dict)
    expected_fields: List[str] = field(default_factory=list)
    timeout_seconds: int = 30


# =============================================================================
# QA AGENT
# =============================================================================

class QAAgent(BaseAgent):
    """
    QA Agent - Validates generated connectors.
    
    Uses:
    - ConnectorSpec from ArchitectAgent
    - MockProfile from ResearcherAgent
    - Generated connector code from Builder
    
    Validates:
    - Syntax correctness (via ast.parse)
    - Import resolution
    - Runtime behavior against mock server
    - Response schema compliance
    - MCP protocol compliance (stdio + Docker/HTTP)
    """
    
    # Validation configuration
    MAX_ITERATIONS = 3
    DEFAULT_MOCK_PORT = 9999
    CHAOS_CONFIG_DEFAULT = ChaosConfig(
        enabled=True,
        latency_range_ms=(50, 200),
        error_rate=0.05,  # 5% error rate for robustness testing
    )
    
    # MCP Protocol validation timeouts
    # Stdio MCP can take a bit longer in Dockerized environments (imports, IO scheduling).
    STDIO_RESPONSE_TIMEOUT = 15.0
    STDIO_STARTUP_TIMEOUT = 10.0
    DOCKER_BUILD_TIMEOUT = 180.0
    CONTAINER_START_TIMEOUT = 60.0
    HTTP_HEALTH_TIMEOUT = 10.0
    HTTP_MCP_TIMEOUT = 30.0
    DOCKER_CLEANUP_TIMEOUT = 10.0
    
    # Docker network configuration
    MCP_NETWORK = os.getenv("DOCKER_NETWORK", "rsync-ai-mcp")
    MCP_INTERNAL_PORT = 8000
    
    def __init__(self):
        super().__init__("QA")
        self._mock_server: Optional[MockServer] = None
        self._roundtrip_fixture: Optional[Dict[str, str]] = None
        self._mock_process: Optional[subprocess.Popen] = None
        self._temp_dir: Optional[Path] = None
    
    async def execute(
        self,
        spec: ConnectorSpec,
        mock_profile: MockProfile,
        documentation_result: Optional["DocumentationResult"] = None,
        generated_code: str = None,
        enable_chaos: bool = True,
        max_iterations: int = None,
    ) -> AgentResult[QAFeedback]:
        """
        Validate a generated connector.
        
        Args:
            spec: The ConnectorSpec used for generation
            mock_profile: MockProfile to test against
            generated_code: Pre-generated code (or will generate)
            enable_chaos: Enable chaos mode for robustness testing
            max_iterations: Maximum validation iterations
        
        Returns:
            AgentResult containing QAFeedback
        """
        start_time = datetime.now()
        self.log_step("Connector Validation", "started")
        
        max_iters = max_iterations or self.MAX_ITERATIONS
        iteration = 0
        last_feedback: Optional[QAFeedback] = None
        
        try:
            # Generate code if not provided
            if not generated_code:
                # Lazy import so QA can be imported in minimal environments without jinja2 installed.
                try:
                    from src.agents.tool_generator.generator.builder import ConnectorBuilder
                except Exception:
                    from generator.builder import ConnectorBuilder

                builder = ConnectorBuilder()
                build_result = builder.build(spec)
                
                if not build_result.is_valid:
                    return AgentResult(
                        success=False,
                        agent_name=self.name,
                        output=QAFeedback(
                            success=False,
                            error_code=QAErrorCode.SYNTAX_ERROR,
                            error_message="Code generation failed",
                            error_details={"errors": build_result.validation_errors},
                        ),
                    )
                
                generated_code = build_result.code
            
            # Apply chaos config if enabled
            if enable_chaos:
                mock_profile.chaos_config = self.CHAOS_CONFIG_DEFAULT
            
            # Validation loop
            while iteration < max_iters:
                iteration += 1
                self.log(f"Validation iteration {iteration}/{max_iters}")
                
                feedback = await self._run_validation(
                    spec, mock_profile, generated_code, documentation_result
                )
                last_feedback = feedback
                
                if feedback.success:
                    self.log(f"Validation passed on iteration {iteration}")
                    break
                
                # If we have retries left and error is recoverable, continue
                if iteration < max_iters and self._is_recoverable(feedback):
                    self.log(f"Recoverable error, retrying: {feedback.error_code.value}")
                    await asyncio.sleep(1)  # Brief pause before retry
                else:
                    break
            
            self.log_step("Connector Validation", "completed")
            
            execution_time = (datetime.now() - start_time).total_seconds() * 1000
            last_feedback.execution_time_ms = execution_time
            
            return AgentResult(
                success=last_feedback.success,
                agent_name=self.name,
                output=last_feedback,
                metadata={
                    "iterations": iteration,
                    "chaos_enabled": enable_chaos,
                    "tests_passed": last_feedback.tests_passed,
                    "tests_failed": last_feedback.tests_failed,
                },
                execution_time_ms=execution_time,
                retries=iteration - 1,
            )
            
        except Exception as e:
            self.log_step("Connector Validation", "failed")
            self.log(f"Validation failed: {e}", "error")
            
            execution_time = (datetime.now() - start_time).total_seconds() * 1000
            
            return AgentResult(
                success=False,
                agent_name=self.name,
                output=QAFeedback(
                    success=False,
                    error_code=QAErrorCode.RUNTIME_ERROR,
                    error_message=str(e),
                ),
                execution_time_ms=execution_time,
            )
        
        finally:
            await self._cleanup()
    
    # =========================================================================
    # VALIDATION EXECUTION
    # =========================================================================
    
    async def _run_validation(
        self,
        spec: ConnectorSpec,
        mock_profile: MockProfile,
        code: str,
        documentation_result: Optional["DocumentationResult"] = None,
    ) -> QAFeedback:
        """Run a single validation iteration"""
        
        feedback = QAFeedback(success=True)
        test_results = []
        
        try:
            # Step 1: Syntax validation
            syntax_result = self._validate_syntax(code)
            test_results.append(syntax_result)
            
            if not syntax_result['passed']:
                feedback.success = False
                feedback.error_code = QAErrorCode.SYNTAX_ERROR
                feedback.error_message = syntax_result['error']
                feedback.test_results = test_results
                return feedback
            
            # Step 2: Setup temp directory and connector
            await self._setup_test_environment(spec, code)

            # Step 2.5: Smoke import + instantiate the generated connector.
            # This catches the most common "demo-breakers":
            # - bad imports
            # - BaseMCPConnector not found
            # - __init__ crashes (missing attrs, bad template vars)
            smoke = await self._smoke_import_and_instantiate(spec)
            test_results.append(smoke)
            if not smoke["passed"]:
                feedback.success = False
                feedback.error_code = QAErrorCode.IMPORT_ERROR if smoke.get("error_type") == "import" else QAErrorCode.RUNTIME_ERROR
                feedback.error_message = smoke.get("error", "Smoke test failed")
                feedback.test_results = test_results
                return feedback
            
            # Step 2.6: MCP protocol validation (stdio mode) - fail-closed
            stdio_test = await self._test_stdio_mcp_protocol(spec)
            test_results.append(stdio_test)
            if not stdio_test["passed"]:
                feedback.success = False
                feedback.error_code = QAErrorCode.RUNTIME_ERROR
                feedback.error_message = f"Stdio MCP test failed: {stdio_test.get('error', 'Unknown error')}"
                feedback.error_details = stdio_test
                feedback.test_results = test_results
                return feedback
            
            # Step 2.7: Docker/HTTP MCP test (optional, requires Docker + Dockerfile)
            if (self._connector_dir / "Dockerfile").exists():
                docker_test = await self._test_docker_mcp_protocol(spec)
                test_results.append(docker_test)
                if not docker_test["passed"]:
                    self.log(f"Docker MCP test failed: {docker_test.get('error')}", "warning")
                    # Non-blocking: Docker test failure doesn't fail validation
                    # (some environments may not have Docker available)
            else:
                self.log("Skipping Docker MCP test (no Dockerfile)", "info")

            # Step 2.8: Context7 capability validation (fail-closed when structured ground truth exists)
            cap_test = await self._validate_context7_capabilities(spec, documentation_result)
            test_results.append(cap_test)
            if not cap_test.get("passed", True):
                feedback.success = False
                feedback.error_code = QAErrorCode.OPERATION_FAILED
                feedback.error_message = cap_test.get("error", "Context7 capability validation failed")
                feedback.error_details = cap_test.get("error_details") or {}
                feedback.test_results = test_results
                # Fail-closed gate: stop validation early so orchestrator retries with targeted hints.
                return feedback
            
            # Step 3: Start mock server
            # Option A: No real creds. Make the mock server a deterministic auth gate for api_saas.
            try:
                self._prepare_mock_profile_for_offline_auth(spec, mock_profile)
            except Exception as e:
                self.log(f"Failed to prepare mock profile for offline auth: {e}", "warning")

            mock_port = await self._start_mock_server(mock_profile)
            self.log(f"Mock server started on port {mock_port}")

            # Step 3.1: Offline auth smoke test (fail-closed for api_saas)
            auth_smoke = await self._test_api_auth_against_mock_stdio(spec, mock_port)
            test_results.append(auth_smoke)
            if getattr(spec, "category", None) and getattr(spec.category, "value", "") == "api_saas":
                if not auth_smoke.get("passed", False):
                    feedback.success = False
                    feedback.error_code = QAErrorCode.AUTH_FAIL
                    feedback.error_message = auth_smoke.get("error", "API auth smoke test failed")
                    feedback.error_details = auth_smoke
                    feedback.test_results = test_results
                    return feedback
            
            # Step 4: Run standard tests
            tests = self._get_validation_tests(spec, mock_port)
            # Keep small runtime context across tests (needed for dependent smoke tests)
            discovered_first_object: Optional[str] = None
            err_classifier = QAErrorClassifier()

            for test in tests:
                # If export smoke test has no object/table, try to derive from discover_schema result.
                if test.operation == "export":
                    # Implement A-then-C-soft for API/SaaS export smoke:
                    # - Prefer discover_schema-derived object (A)
                    # - Else try category defaults (C) as non-blocking warnings
                    try:
                        test.params = dict(test.params or {})
                        has_obj = any(k in test.params for k in ("object", "endpoint", "resource", "table"))

                        # If discover_schema yielded something, use it first.
                        if discovered_first_object and not has_obj:
                            test.params["object"] = discovered_first_object
                            has_obj = True

                        # If still no object, try spec.resources first, then category defaults.
                        if not has_obj:
                            candidates: List[str] = []
                            try:
                                if getattr(spec, "resources", None):
                                    candidates.append(str(spec.resources[0].name))
                            except Exception:
                                pass
                            # If resources are empty, try category defaults (names) to avoid "Missing object" hard-fails.
                            if not candidates:
                                hint = getattr(spec, "api_category_hint", None)
                                candidates = self._get_category_default_objects(hint)[:5]

                            # If we still have no candidates, skip export smoke (non-blocking).
                            if not candidates:
                                test_results.append({
                                    "test": test.name,
                                    "passed": False,
                                    "status": "skipped",
                                    "operation": test.operation,
                                    "warning": "Skipped export smoke: no object discovered and no category defaults available",
                                    "duration_ms": 0,
                                })
                                continue

                            # Run multiple attempts; soft-fail on naming mismatches.
                            attempt_results: List[Dict[str, Any]] = []
                            passed_any = False
                            last_fail: Optional[Dict[str, Any]] = None
                            for obj in candidates:
                                attempt_test = ValidationTest(
                                    name=f"{test.name}__{obj}",
                                    operation=test.operation,
                                    params={**test.params, "object": obj},
                                    expected_fields=test.expected_fields,
                                    timeout_seconds=test.timeout_seconds,
                                )
                                r = await self._run_test(attempt_test, spec, mock_port)
                                attempt_results.append(r)
                                test_results.append(r)
                                if r.get("passed"):
                                    passed_any = True
                                    break
                                last_fail = r

                            logger.info(json.dumps({
                                "event": "toolgen.qa.export_smoke_attempts",
                                "connector": getattr(spec, "connector_type", getattr(spec, "name", "")),
                                "api_category_hint": getattr(spec, "api_category_hint", None),
                                "attempts": [str(obj) for obj in candidates],
                                "passed_any": passed_any,
                            }))

                            if passed_any:
                                feedback.tests_passed += 1
                                continue

                            # All attempts failed: classify hard vs soft.
                            err_msg = str((last_fail or {}).get("error") or "")
                            cls = err_classifier.classify(
                                test_name=test.name,
                                operation=test.operation,
                                status_code=None,
                                error_message=err_msg,
                                response_body=json.dumps((last_fail or {}).get("response_sample") or {}, default=str) if (last_fail or {}).get("response_sample") else None,
                                test_result=last_fail,
                            )
                            if cls.category == FailureCategory.SOFT_FAIL:
                                # Non-blocking: record warning but do NOT fail connector
                                test_results.append({
                                    "test": test.name,
                                    "passed": True,
                                    "status": "warning",
                                    "operation": test.operation,
                                    "warning": cls.reason,
                                    "attempts": [ar.get("test") for ar in attempt_results],
                                    "duration_ms": 0,
                                })
                                feedback.tests_passed += 1
                                continue

                            # Hard-fail: surface failure
                            result = last_fail or {
                                "test": test.name,
                                "passed": False,
                                "error": "Export smoke failed (hard)",
                                "duration_ms": 0,
                            }
                            test_results.append(result)
                            feedback.tests_failed += 1
                            if feedback.success:
                                feedback.success = False
                                feedback.error_code = self._classify_error(result)
                                feedback.error_message = result.get('error', 'Test failed')
                                feedback.error_details = result
                            continue

                    except Exception as e:
                        test_results.append({
                            "test": test.name,
                            "passed": False,
                            "error": f"Export smoke handler failed: {e}",
                            "duration_ms": 0,
                        })
                        feedback.tests_failed += 1
                        if feedback.success:
                            feedback.success = False
                            feedback.error_code = QAErrorCode.RUNTIME_ERROR
                            feedback.error_message = str(e)
                        continue

                result = await self._run_test(test, spec, mock_port)
                test_results.append(result)

                # Capture discover_schema output for later export smoke.
                if test.operation == "discover_schema" and result.get("passed") and not discovered_first_object:
                    try:
                        sample = (result.get("response_sample") or {})
                        tables = sample.get("tables") or sample.get("objects") or []
                        if isinstance(tables, list) and len(tables) > 0:
                            first = tables[0]
                            if isinstance(first, dict):
                                discovered_first_object = str(first.get("name") or first.get("table") or "").strip() or None
                            elif isinstance(first, str):
                                discovered_first_object = first.strip() or None
                    except Exception:
                        pass
                
                if result.get("status") == "skipped":
                    feedback.tests_skipped += 1
                    continue
                if result.get('passed'):
                    feedback.tests_passed += 1
                else:
                    # Soft-fail export errors should not mark the connector as failed.
                    if test.operation == "export":
                        cls = err_classifier.classify(
                            test_name=test.name,
                            operation=test.operation,
                            status_code=None,
                            error_message=str(result.get("error") or ""),
                            response_body=json.dumps(result.get("response_sample") or {}, default=str) if result.get("response_sample") else None,
                            test_result=result,
                        )
                        if cls.category == FailureCategory.SOFT_FAIL:
                            # Convert to warning, not failure
                            result["passed"] = True
                            result["status"] = "warning"
                            result["warning"] = cls.reason
                            feedback.tests_passed += 1
                            continue

                    feedback.tests_failed += 1
                    
                    # Capture first failure
                    if feedback.success:
                        feedback.success = False
                        feedback.error_code = self._classify_error(result)
                        feedback.error_message = result.get('error', 'Test failed')
                        feedback.error_details = result

            # Step 4b: pagination + incremental round-trip checks (soft-fail only).
            # These never flip feedback.success; they surface warnings so broken
            # connectors are flagged without blocking the first rollout.
            try:
                roundtrip_results = await self._run_roundtrip_checks(spec, mock_port)
                for rr in roundtrip_results:
                    test_results.append(rr)
                    if rr.get("status") == "skipped":
                        feedback.tests_skipped += 1
                    else:
                        feedback.tests_passed += 1
            except Exception as e:
                logger.warning(f"Round-trip checks failed (non-blocking): {e}")

            feedback.test_results = test_results
            
            # Generate suggestions and enriched feedback if failed
            if not feedback.success:
                feedback.suggestions = self._generate_suggestions(feedback, spec)
                # NEW: Enrich feedback with structured hints + NL summary for Architect retries
                try:
                    structured, nl_summary = enrich_qa_feedback(
                        error_code=feedback.error_code.value,
                        error_message=feedback.error_message,
                        error_details=feedback.error_details,
                        test_results=test_results,
                    )
                    feedback.structured_feedback = structured
                    feedback.natural_language_summary = nl_summary
                    
                    # Structured logging for observability
                    logger.info(json.dumps({
                        "event": "toolgen.qa.enriched_feedback",
                        "connector": getattr(spec, "name", "unknown"),
                        "error_code": feedback.error_code.value,
                        "failure_type": structured.get("type", "unknown"),
                        "recommended_changes_count": len(structured.get("recommended_spec_changes") or []),
                        "top_changes": [
                            c.get("path") for c in (structured.get("recommended_spec_changes") or [])[:3]
                        ],
                        "tests_passed": feedback.tests_passed,
                        "tests_failed": feedback.tests_failed,
                    }))
                except Exception as enrich_err:
                    logger.warning(f"Failed to enrich QA feedback: {enrich_err}")
                    # Fallback: provide minimal structured feedback
                    feedback.structured_feedback = {
                        "type": "unknown",
                        "recommended_spec_changes": [],
                        "evidence": {"error_code": feedback.error_code.value},
                    }
                    feedback.natural_language_summary = (
                        f"QA validation failed: {feedback.error_message}\n"
                        f"Suggestions: {'; '.join(feedback.suggestions[:3])}"
                    )
            
        except Exception as e:
            feedback.success = False
            feedback.error_code = QAErrorCode.RUNTIME_ERROR
            feedback.error_message = str(e)
            feedback.test_results = test_results
            # Also enrich exception failures
            feedback.structured_feedback = {
                "type": "runtime.exception",
                "recommended_spec_changes": [],
                "evidence": {"exception": str(e)[:500]},
            }
            feedback.natural_language_summary = f"QA validation crashed with exception: {e}"
        
        return feedback

    async def _validate_context7_capabilities(
        self,
        spec: ConnectorSpec,
        documentation_result: Optional["DocumentationResult"],
    ) -> Dict[str, Any]:
        """
        Fail-closed capability validation using Context7 structured outputs when available.
        - Errors: contradictions (auth/endpoint/method/required params when present)
        - Warnings: skipped or incomplete docs (non-fatal)
        """
        try:
            if not documentation_result or not documentation_result.success:
                return {"test": "context7_capabilities", "passed": True, "message": "Skipped (no documentation_result)"}

            doc_api_endpoints = documentation_result.api_endpoints or []
            doc_auth_info = documentation_result.auth_info or None
            doc_rate_limits = (documentation_result.metadata or {}).get("rate_limits") or {}

            from ..validation.context7_capabilities import validate_connector_spec_against_context7

            res = validate_connector_spec_against_context7(
                connector_spec=spec,
                doc_api_endpoints=doc_api_endpoints,
                doc_auth_info=doc_auth_info,
                doc_rate_limits=doc_rate_limits,
                doc_length=int(getattr(documentation_result, "documentation_length", 0) or 0),
                category=str(getattr(getattr(spec, "category", None), "value", getattr(spec, "category", "")) or ""),
            )

            if not res.passed:
                return {
                    "test": "context7_capabilities",
                    "passed": False,
                    "error": "; ".join(res.errors)[:2000],
                    "warnings": res.warnings,
                    "error_details": res.error_details,
                }

            return {
                "test": "context7_capabilities",
                "passed": True,
                "message": "Capability validation passed",
                "warnings": res.warnings,
            }
        except Exception as e:
            # Fail-closed only when we have structured ground truth; otherwise treat as warning.
            return {
                "test": "context7_capabilities",
                "passed": False,
                "error": f"Capability validator crashed: {e}",
            }

    async def _smoke_import_and_instantiate(self, spec: ConnectorSpec) -> Dict[str, Any]:
        """Import the generated connector module and instantiate its server class."""
        start = datetime.now()
        connector_dir = getattr(self, "_connector_dir", None)
        if not connector_dir:
            return {
                "test": "smoke_import",
                "passed": False,
                "error_type": "runtime",
                "error": "QA environment missing connector_dir",
                "duration_ms": 0,
            }

        # Run in a subprocess for isolation.
        py = sys.executable or "python3"
        class_name = getattr(spec, "class_name", None) or ""
        script = (
            "import json\n"
            "import connector\n"
            f"from connector import {class_name}\n"
            f"s = {class_name}()\n"
            "out = s.get_capabilities({})\n"
            "print(json.dumps(out))\n"
        )

        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                [py, "-c", script],
                cwd=str(connector_dir),
                capture_output=True,
                text=True,
                timeout=10,
            )
            duration = (datetime.now() - start).total_seconds() * 1000

            if proc.returncode != 0:
                stderr = (proc.stderr or "").strip()
                stdout = (proc.stdout or "").strip()
                err_text = stderr or stdout or f"exit={proc.returncode}"
                err_type = "import" if "ModuleNotFoundError" in err_text or "ImportError" in err_text else "runtime"
                return {
                    "test": "smoke_import",
                    "passed": False,
                    "error_type": err_type,
                    "error": err_text[:1000],
                    "duration_ms": duration,
                }

            # Parse output (best-effort)
            sample = None
            try:
                sample = json.loads((proc.stdout or "").strip() or "{}")
            except Exception:
                sample = {"raw": (proc.stdout or "").strip()[:300]}

            return {
                "test": "smoke_import",
                "passed": True,
                "duration_ms": duration,
                "response_sample": sample,
            }
        except subprocess.TimeoutExpired:
            duration = (datetime.now() - start).total_seconds() * 1000
            return {
                "test": "smoke_import",
                "passed": False,
                "error_type": "timeout",
                "error": "Smoke test timed out",
                "duration_ms": duration,
            }
        except Exception as e:
            duration = (datetime.now() - start).total_seconds() * 1000
            return {
                "test": "smoke_import",
                "passed": False,
                "error_type": "runtime",
                "error": str(e),
                "duration_ms": duration,
            }
    
    async def _test_stdio_mcp_protocol(self, spec: ConnectorSpec) -> Dict[str, Any]:
        """Test stdio MCP JSON-RPC protocol compliance."""
        start = datetime.now()
        connector_dir = getattr(self, "_connector_dir", None)
        if not connector_dir:
            return {
                "test": "stdio_mcp_protocol",
                "passed": False,
                "error": "QA environment missing connector_dir",
                "duration_ms": 0,
            }
        
        proc = None
        try:
            # Spawn connector in stdio mode
            py = sys.executable or "python3"
            env = os.environ.copy()
            # Force stdio mode even if the parent process is running in Docker.
            # Some environments set DOCKER_CONTAINER globally, which would make connector.py
            # start HTTP mode and ignore stdin, causing false timeouts.
            env.pop("DOCKER_CONTAINER", None)
            env["MCP_HTTP_MODE"] = "false"
            env["PYTHONUNBUFFERED"] = "1"
            # QA mock servers bind to localhost; the connector's SSRF guard
            # (_ssrf_check_url in base_connector.py) blocks loopback/private IPs
            # and would return (False, 0, ...) -> opaque "HTTP 0" validation
            # failures. This opt-out is the one documented in base_connector.py
            # ("use ONLY when testing against a localhost mock server"). It is
            # scoped to this ephemeral validation subprocess only — production
            # connectors are spawned by the orchestrator/MCP runtime, which
            # never sets it, so the SSRF guard stays fully active in prod.
            env["MCP_ALLOW_PRIVATE_NETWORKS"] = "true"
            proc = await asyncio.create_subprocess_exec(
                py, "connector.py",
                cwd=str(connector_dir),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            
            # Wait for startup
            await asyncio.sleep(0.5)
            
            # Test 1: tools/list
            list_request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            list_response = await asyncio.wait_for(
                self._send_jsonrpc_line(proc, list_request),
                timeout=self.STDIO_RESPONSE_TIMEOUT
            )
            
            if not list_response or "result" not in list_response:
                return {
                    "test": "stdio_mcp_protocol",
                    "passed": False,
                    "error": f"Invalid tools/list response: {list_response}",
                    "duration_ms": (datetime.now() - start).total_seconds() * 1000,
                }
            
            tools = list_response.get("result", {}).get("tools", [])
            if not tools:
                return {
                    "test": "stdio_mcp_protocol",
                    "passed": False,
                    "error": "No tools returned from tools/list",
                    "duration_ms": (datetime.now() - start).total_seconds() * 1000,
                }
            
            # Test 2: tools/call (pick a safe tool)
            tool_name = None
            for tool in tools:
                name = tool.get("name", "")
                if "capabilities" in name or "test_connection" in name:
                    tool_name = name
                    break
            
            if not tool_name and tools:
                tool_name = tools[0].get("name")
            
            if tool_name:
                call_request = {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": tool_name,
                        "arguments": {"config": {}}
                    }
                }
                call_response = await asyncio.wait_for(
                    self._send_jsonrpc_line(proc, call_request),
                    timeout=self.STDIO_RESPONSE_TIMEOUT
                )
                
                # Accept either result or error (both are valid MCP responses)
                if not call_response or ("result" not in call_response and "error" not in call_response):
                    return {
                        "test": "stdio_mcp_protocol",
                        "passed": False,
                        "error": f"Invalid tools/call response: {call_response}",
                        "duration_ms": (datetime.now() - start).total_seconds() * 1000,
                    }
            
            duration = (datetime.now() - start).total_seconds() * 1000
            return {
                "test": "stdio_mcp_protocol",
                "passed": True,
                "duration_ms": duration,
                "tools_found": len(tools),
            }
            
        except asyncio.TimeoutError:
            # Best-effort capture stderr to make the failure actionable
            stderr_preview = ""
            try:
                if proc and proc.stderr:
                    b = await asyncio.wait_for(proc.stderr.read(2000), timeout=0.2)
                    if b:
                        stderr_preview = b.decode(errors="ignore")
            except Exception:
                pass
            return {
                "test": "stdio_mcp_protocol",
                "passed": False,
                "error": "Stdio MCP test timed out",
                "stderr_preview": stderr_preview,
                "duration_ms": (datetime.now() - start).total_seconds() * 1000,
            }
        except Exception as e:
            return {
                "test": "stdio_mcp_protocol",
                "passed": False,
                "error": str(e),
                "duration_ms": (datetime.now() - start).total_seconds() * 1000,
            }
        finally:
            # Always terminate subprocess
            if proc:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except:
                    proc.kill()
                    await proc.wait()
    
    async def _send_jsonrpc_line(self, proc: asyncio.subprocess.Process, request: Dict) -> Optional[Dict]:
        """
        Send JSON-RPC request line and read a JSON-RPC response.

        Robustness:
        - Some connectors may print non-JSON lines to stdout (rare but possible).
          We ignore non-JSON lines and keep reading until we find a JSON object.
        - We also prefer matching the same 'id' when present.
        """
        try:
            request_line = json.dumps(request) + "\n"
            proc.stdin.write(request_line.encode())
            await proc.stdin.drain()

            expected_id = request.get("id")
            # Read a bounded number of lines to avoid infinite loops
            for _ in range(50):
                response_line = await proc.stdout.readline()
                if not response_line:
                    return None
                s = response_line.decode(errors="ignore").strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except Exception:
                    # Ignore non-JSON noise
                    continue
                if expected_id is None:
                    return obj
                if isinstance(obj, dict) and obj.get("id") == expected_id:
                    return obj
                # If it's JSON but not the response to our request, keep reading
            return None
        except Exception:
            return None
    
    async def _test_docker_mcp_protocol(self, spec: ConnectorSpec) -> Dict[str, Any]:
        """Test Docker/HTTP MCP protocol compliance (network-only, no host ports)."""
        start = datetime.now()
        connector_dir = getattr(self, "_connector_dir", None)
        if not connector_dir:
            return {
                "test": "docker_mcp_protocol",
                "passed": False,
                "error": "QA environment missing connector_dir",
                "duration_ms": 0,
            }
        
        # Generate unique IDs
        import uuid
        container_id = f"qa-test-{uuid.uuid4().hex[:8]}"
        image_tag = f"rsync/mcp-qa-{container_id}"
        
        try:
            # Ensure network exists
            await self._ensure_network_exists()
            
            # Step 1: Build Docker image
            logger.info(f"Building Docker image: {image_tag}")
            build_proc = await asyncio.create_subprocess_exec(
                "docker", "build",
                "-t", image_tag,
                "-f", "Dockerfile",
                ".",
                cwd=str(connector_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            
            try:
                stdout, stderr = await asyncio.wait_for(
                    build_proc.communicate(),
                    timeout=self.DOCKER_BUILD_TIMEOUT
                )
                
                if build_proc.returncode != 0:
                    return {
                        "test": "docker_mcp_protocol",
                        "passed": False,
                        "error": f"Docker build failed: {stderr.decode()[:500]}",
                        "duration_ms": (datetime.now() - start).total_seconds() * 1000,
                    }
            except asyncio.TimeoutError:
                build_proc.kill()
                return {
                    "test": "docker_mcp_protocol",
                    "passed": False,
                    "error": f"Docker build timeout (>{self.DOCKER_BUILD_TIMEOUT}s)",
                    "duration_ms": (datetime.now() - start).total_seconds() * 1000,
                }
            
            # Step 2: Run container on internal network (NO -p flag!)
            logger.info(f"Starting container: {container_id}")
            run_result = await asyncio.to_thread(
                subprocess.run,
                [
                    "docker", "run",
                    "-d",
                    "--name", container_id,
                    "--network", self.MCP_NETWORK,
                    "-e", "MCP_HTTP_MODE=true",
                    "-e", f"MCP_PORT={self.MCP_INTERNAL_PORT}",
                    image_tag
                ],
                capture_output=True,
                timeout=self.CONTAINER_START_TIMEOUT
            )
            
            if run_result.returncode != 0:
                return {
                    "test": "docker_mcp_protocol",
                    "passed": False,
                    "error": f"Container start failed: {run_result.stderr.decode()[:500]}",
                    "duration_ms": (datetime.now() - start).total_seconds() * 1000,
                }
            
            # Step 3: Wait for health (via docker exec)
            health_ok = await self._wait_for_container_health_internal(container_id)
            if not health_ok:
                # Get logs
                logs = await asyncio.to_thread(
                    subprocess.run,
                    ["docker", "logs", container_id],
                    capture_output=True
                )
                return {
                    "test": "docker_mcp_protocol",
                    "passed": False,
                    # docker logs can emit to stderr; include both so failures are debuggable
                    "error": (
                        "Health check failed. Logs:\n"
                        + (logs.stdout.decode(errors="ignore")[:800] if logs.stdout else "")
                        + ("\n--- STDERR ---\n" + logs.stderr.decode(errors="ignore")[:800] if logs.stderr else "")
                    ),
                    "duration_ms": (datetime.now() - start).total_seconds() * 1000,
                }
            
            # Step 4: Test /health endpoint
            health_test = await self._test_endpoint_internal(container_id, "GET", "/health")
            if not health_test["success"]:
                return {
                    "test": "docker_mcp_protocol",
                    "passed": False,
                    "error": f"Health endpoint failed: {health_test.get('error')}",
                    "duration_ms": (datetime.now() - start).total_seconds() * 1000,
                }
            
            # Step 5: Test /mcp endpoint (tools/list)
            mcp_request = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list"
            }
            mcp_test = await self._test_endpoint_internal(
                container_id,
                "POST",
                "/mcp",
                json_data=mcp_request
            )
            
            if not mcp_test["success"]:
                return {
                    "test": "docker_mcp_protocol",
                    "passed": False,
                    "error": f"MCP endpoint failed: {mcp_test.get('error')}",
                    "duration_ms": (datetime.now() - start).total_seconds() * 1000,
                }
            
            # Validate MCP response
            data = mcp_test.get("data", {})
            if "result" not in data or "tools" not in data.get("result", {}):
                return {
                    "test": "docker_mcp_protocol",
                    "passed": False,
                    "error": f"Invalid MCP response: {data}",
                    "duration_ms": (datetime.now() - start).total_seconds() * 1000,
                }
            
            tools = data.get("result", {}).get("tools", [])
            if not tools:
                return {
                    "test": "docker_mcp_protocol",
                    "passed": False,
                    "error": "No tools returned from connector",
                    "duration_ms": (datetime.now() - start).total_seconds() * 1000,
                }
            
            duration = (datetime.now() - start).total_seconds() * 1000
            return {
                "test": "docker_mcp_protocol",
                "passed": True,
                "duration_ms": duration,
                "tools_found": len(tools),
            }
            
        except Exception as e:
            logger.error(f"Docker MCP test error: {e}", exc_info=True)
            return {
                "test": "docker_mcp_protocol",
                "passed": False,
                "error": str(e),
                "duration_ms": (datetime.now() - start).total_seconds() * 1000,
            }
        finally:
            # ALWAYS cleanup
            await self._cleanup_docker_resources(container_id, image_tag)
    
    async def _ensure_network_exists(self):
        """Create MCP network if it doesn't exist."""
        result = await asyncio.to_thread(
            subprocess.run,
            ["docker", "network", "inspect", self.MCP_NETWORK],
            capture_output=True
        )
        
        if result.returncode != 0:
            # Network doesn't exist, create it
            await asyncio.to_thread(
                subprocess.run,
                ["docker", "network", "create", "--driver", "bridge", self.MCP_NETWORK],
                check=True
            )
            logger.info(f"Created Docker network: {self.MCP_NETWORK}")
    
    async def _wait_for_container_health_internal(self, container_id: str) -> bool:
        """Wait for container health using docker exec (no host ports)."""
        import time
        start_time = time.time()
        
        while time.time() - start_time < self.HTTP_HEALTH_TIMEOUT:
            result = await asyncio.to_thread(
                subprocess.run,
                [
                    "docker", "exec", container_id,
                    "curl", "-f", "-s",
                    f"http://localhost:{self.MCP_INTERNAL_PORT}/health"
                ],
                capture_output=True
            )
            
            if result.returncode == 0:
                return True
            
            await asyncio.sleep(1)
        
        return False
    
    async def _test_endpoint_internal(
        self,
        container_id: str,
        method: str,
        path: str,
        json_data: Dict = None
    ) -> Dict:
        """Test HTTP endpoint using docker exec (no host ports)."""
        url = f"http://localhost:{self.MCP_INTERNAL_PORT}{path}"
        
        cmd = ["docker", "exec", container_id, "curl", "-s"]
        
        if method == "POST":
            cmd.extend(["-X", "POST"])
            cmd.extend(["-H", "Content-Type: application/json"])
            if json_data:
                cmd.extend(["-d", json.dumps(json_data)])
        
        cmd.append(url)
        
        try:
            result = await asyncio.to_thread(
                subprocess.run,
                cmd,
                capture_output=True,
                timeout=10
            )
            
            if result.returncode != 0:
                return {
                    "success": False,
                    "error": f"curl failed: {result.stderr.decode()[:300]}"
                }
            
            # Parse response
            try:
                data = json.loads(result.stdout.decode())
                return {"success": True, "data": data}
            except json.JSONDecodeError as e:
                return {
                    "success": False,
                    "error": f"Invalid JSON response: {e}",
                    "raw": result.stdout.decode()[:300]
                }
        except Exception as e:
            return {"success": False, "error": str(e)}
    
    async def _cleanup_docker_resources(self, container_id: str, image_tag: str):
        """Cleanup container and image."""
        try:
            # Stop and remove container
            await asyncio.to_thread(
                subprocess.run,
                ["docker", "rm", "-fv", container_id],
                timeout=self.DOCKER_CLEANUP_TIMEOUT,
                capture_output=True
            )
            
            # Remove image
            await asyncio.to_thread(
                subprocess.run,
                ["docker", "rmi", "-f", image_tag],
                timeout=self.DOCKER_CLEANUP_TIMEOUT,
                capture_output=True
            )
            
            logger.info(f"Cleaned up: {container_id}, {image_tag}")
        except Exception as e:
            logger.error(f"Cleanup error: {e}")
    
    # =========================================================================
    # SYNTAX VALIDATION
    # =========================================================================
    
    def _validate_syntax(self, code: str) -> Dict[str, Any]:
        """Validate Python syntax"""
        import ast
        
        try:
            ast.parse(code)
            return {
                "test": "syntax_check",
                "passed": True,
                "message": "Syntax is valid",
            }
        except SyntaxError as e:
            return {
                "test": "syntax_check",
                "passed": False,
                "error": f"Syntax error at line {e.lineno}: {e.msg}",
                "line": e.lineno,
                "offset": e.offset,
            }
    
    # =========================================================================
    # TEST ENVIRONMENT SETUP
    # =========================================================================
    
    async def _setup_test_environment(self, spec: ConnectorSpec, code: str):
        """Setup temporary directory with connector code"""
        
        # Create temp directory
        self._temp_dir = Path(tempfile.mkdtemp(prefix="mcp_qa_"))

        # Mirror the real on-disk layout:
        #   <root>/base_connector.py
        #   <root>/<connector>/connector.py
        connector_dir_name = getattr(spec, "connector_type", None) or getattr(spec, "name", "connector")
        self._connector_dir = self._temp_dir / str(connector_dir_name)
        self._connector_dir.mkdir(parents=True, exist_ok=True)

        # Write connector code
        (self._connector_dir / "connector.py").write_text(code)

        # Write metadata.json
        metadata = spec.to_metadata_dict()
        (self._connector_dir / "metadata.json").write_text(json.dumps(metadata, indent=2))

        # Generate and write Dockerfile for Docker MCP tests
        try:
            from ..generator import generate_dockerfile
            from ..generator import generate_requirements
            dockerfile_content = generate_dockerfile(spec)
            (self._connector_dir / "Dockerfile").write_text(dockerfile_content)
            self.log("Generated Dockerfile for Docker MCP test")
        except Exception as e:
            self.log(f"Failed to generate Dockerfile: {e}", "warning")

        # Create requirements.txt using the same template as real generation.
        # This prevents QA-only Docker failures (e.g., missing `requests` for api_saas).
        try:
            from ..generator import generate_requirements
            (self._connector_dir / "requirements.txt").write_text(generate_requirements(spec))
        except Exception:
            # Fallback minimal set (should be rare)
            requirements = ["fastapi>=0.100.0", "uvicorn>=0.22.0", "pydantic>=2.0.0"]
            if getattr(spec, "category", None) and getattr(spec.category, "value", "") == "api_saas":
                requirements.append("requests>=2.28.0")
            requirements.extend(spec.python_dependencies or [])
            (self._connector_dir / "requirements.txt").write_text("\n".join(requirements))

        # Copy base_connector.py into the parent directory so imports work
        base_src_candidates: List[Path] = []
        tools_dir = os.getenv("TOOLS_DIR") or os.getenv("MCP_CONNECTORS_PATH") or ""
        if tools_dir:
            base_src_candidates.append(Path(tools_dir) / "base_connector.py")
        base_src_candidates.append(Path("/app/shared/mcp-connectors/base_connector.py"))
        try:
            repo_root = Path(__file__).resolve().parents[5]
            base_src_candidates.append(repo_root / "shared" / "mcp-connectors" / "base_connector.py")
        except Exception:
            pass

        base_src = next((p for p in base_src_candidates if p.exists()), None)
        if base_src is None:
            raise RuntimeError("base_connector.py not found for QA smoke import")

        (self._temp_dir / "base_connector.py").write_text(base_src.read_text())
        # Also place base_connector.py inside the Docker build context so `docker build .` works.
        # (Docker build context is `self._connector_dir`, not `self._temp_dir`.)
        (self._connector_dir / "base_connector.py").write_text(base_src.read_text())

        # No oauth/ package: a connector holds the OAuth token its connection
        # config hands it and never stores or refreshes one, so it imports
        # nothing from the token store (test_dead_connector_layers_stay_deleted).

        self.log(f"Test environment created at: {self._connector_dir}")
    
    # =========================================================================
    # MOCK SERVER MANAGEMENT
    # =========================================================================
    
    async def _start_mock_server(self, mock_profile: MockProfile) -> int:
        """Start the mock server and return the port"""
        from urllib.parse import urlparse, urlunparse
        
        # Find available port
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(('', 0))
            port = s.getsockname()[1]
        
        # Update mock_profile's base_url with the assigned port
        if mock_profile.base_url:
            parsed = urlparse(mock_profile.base_url)
            mock_profile.base_url = urlunparse((
                parsed.scheme or 'http',
                f"{parsed.hostname or 'localhost'}:{port}",
                parsed.path,
                parsed.params,
                parsed.query,
                parsed.fragment,
            ))
        else:
            mock_profile.base_url = f"http://localhost:{port}"
        
        # Create and start mock server (port is extracted from base_url)
        self._mock_server = MockServer(mock_profile)
        
        # Start in background thread (start() is synchronous, runs in thread)
        self._mock_server.start()
        
        # Wait for server to be ready
        await asyncio.sleep(0.5)
        
        return port
    
    async def _stop_mock_server(self):
        """Stop the mock server"""
        if self._mock_server:
            self._mock_server.stop()  # stop() is synchronous
            self._mock_server = None
    
    # =========================================================================
    # TEST EXECUTION
    # =========================================================================
    
    def _get_validation_tests(
        self,
        spec: ConnectorSpec,
        mock_port: int
    ) -> List[ValidationTest]:
        """Get list of validation tests to run (includes registry-driven smoke tests)"""
        
        tests = [
            # Core operations
            ValidationTest(
                name="test_connection",
                operation="test_connection",
                params={"config": self._get_test_config(spec, mock_port)},
                expected_fields=["success"],
                timeout_seconds=10,
            ),
            ValidationTest(
                name="validate_config",
                operation="validate_config",
                params={"config": self._get_test_config(spec, mock_port)},
                expected_fields=["valid"],
                timeout_seconds=10,
            ),
            ValidationTest(
                name="discover_schema",
                operation="discover_schema",
                params={"config": self._get_test_config(spec, mock_port)},
                expected_fields=["tables", "objects"],  # One of these
                timeout_seconds=30,
            ),
        ]
        
        # Add get_capabilities test
        tests.append(ValidationTest(
            name="get_capabilities",
            operation="get_capabilities",
            params={},
            expected_fields=["connector_type", "operations"],
            timeout_seconds=10,
        ))
        
        # Add registry-driven category smoke tests
        if get_contract:
            try:
                category_str = spec.category.value if hasattr(spec.category, 'value') else str(spec.category)
                contract = get_contract(category_str)
                if contract and contract.qa_smoke_operations:
                    for op in contract.qa_smoke_operations:
                        if op == "export" and spec.supports_source:
                            # Add export smoke test
                            test_params = {"config": self._get_test_config(spec, mock_port)}
                            # Cloud storage export requires a real S3-compatible fixture (MinIO).
                            # We intentionally skip it here to avoid false negatives in QA.
                            if category_str == "cloud_storage":
                                continue
                            # Add object/table parameter for API/storage connectors
                            if spec.resources and len(spec.resources) > 0:
                                test_params["object"] = spec.resources[0].name
                            elif category_str in ["relational_db", "document_db"]:
                                test_params["table"] = "test_table"
                            
                            tests.append(ValidationTest(
                                name=f"{category_str}_export_smoke",
                                operation="export",
                                params=test_params,
                                expected_fields=["success", "data", "records"],  # One of these
                                timeout_seconds=30,
                            ))
                        elif op == "import_data" and spec.supports_destination:
                            # Add import smoke test
                            tests.append(ValidationTest(
                                name=f"{category_str}_import_smoke",
                                operation="import_data",
                                params={
                                    "config": self._get_test_config(spec, mock_port),
                                    "table": "test_table",
                                    "data": [{"id": 1, "name": "test"}],
                                },
                                expected_fields=["success"],
                                timeout_seconds=30,
                            ))
            except Exception as e:
                logger.warning(f"Failed to add registry-driven smoke tests: {e}")
        
        return tests

    def _get_category_default_objects(self, api_category_hint: Optional[str]) -> List[str]:
        """
        Return a list of default object names for a given api_category_hint.

        This is used by QA A-then-C-soft export smoke when discover_schema returns 0 resources.
        """
        hint = (api_category_hint or "").strip().lower()
        if not hint:
            return []

        try:
            # Load the same fallbacks used by ResourceSynthesizer
            config_path = Path(__file__).parent.parent / "config" / "resource_fallbacks.yaml"
            if not config_path.exists():
                return []
            data = yaml.safe_load(config_path.read_text()) or {}
            defaults = (data.get("category_defaults") or {}).get(hint) or []
            out: List[str] = []
            for item in defaults:
                if not isinstance(item, dict):
                    continue
                n = str(item.get("name") or "").strip()
                if n:
                    out.append(n)
            return out
        except Exception as e:
            logger.debug(f"Failed to load category defaults for hint={hint}: {e}")
            return []
    
    def _get_test_config(self, spec: ConnectorSpec, mock_port: int) -> Dict[str, Any]:
        """Generate test configuration for the connector"""
        config: Dict[str, Any] = {}

        # Always point API connectors at the mock server (offline testing),
        # but preserve any base-url path component (e.g. /crm/v2) so endpoints match.
        if getattr(spec, "category", None) and getattr(spec.category, "value", "") == "api_saas":
            path_suffix = ""
            try:
                from urllib.parse import urlparse
                parsed = urlparse(str(getattr(spec, "base_url", "") or ""))
                path_suffix = (parsed.path or "").rstrip("/")
            except Exception:
                path_suffix = ""

            if path_suffix and not path_suffix.startswith("/"):
                path_suffix = "/" + path_suffix
            config["base_url"] = f"http://localhost:{mock_port}{path_suffix}"
        elif getattr(spec, "base_url", None):
            config["base_url"] = f"http://localhost:{mock_port}"
        
        # Set host/port for database connectors
        if spec.category.value in ['relational_db', 'document_db']:
            config['host'] = 'localhost'
            config['port'] = mock_port
            config['database'] = 'test_db'
            config['user'] = 'test_user'
            config['password'] = 'test_pass'
        
        # Populate required config_fields with safe dummy values so validate_config passes.
        # This prevents connectors from being stuck in DRAFT due to missing required fields
        # in the offline QA environment.
        try:
            fields = getattr(spec, "config_fields", None) or []
            for f in fields:
                name = getattr(f, "name", None)
                required = bool(getattr(f, "required", False))
                if not name or not required:
                    continue
                if name in config and config.get(name) not in (None, "", []):
                    continue

                lname = str(name).lower()
                if any(k in lname for k in ("api_key", "apikey", "token", "access_token", "auth_token", "key")):
                    config[name] = "test-token-123"
                elif any(k in lname for k in ("secret", "password", "pass", "client_secret")):
                    config[name] = "test_pass"
                elif any(k in lname for k in ("user", "username", "client_id")):
                    config[name] = "test_user"
                elif "host" in lname:
                    config[name] = "localhost"
                elif "port" in lname:
                    config[name] = mock_port
                elif "database" in lname or lname == "db":
                    config[name] = "test_db"
                elif "base_url" in lname or lname == "url":
                    config[name] = f"http://localhost:{mock_port}"
                else:
                    config[name] = "test"
        except Exception:
            pass

        # Offline auth inputs (aligned with templates)
        auth_type = getattr(getattr(spec, "auth", None), "type", None)
        auth_type_val = (getattr(auth_type, "value", str(auth_type or "")) or "").lower()

        if auth_type_val in ("oauth2", "oauth"):
            # Keep access_token consistent with mock's expected token to avoid false-negative 401s.
            access = "test-token-123"
            refresh = "test-refresh-token-456"
            config["oauth_token"] = {
                "access_token": access,
                "refresh_token": refresh,
                "token_type": "Bearer",
                "expires_in": 3600,
            }
            # Some connectors read top-level access_token for convenience/testing.
            config.setdefault("access_token", access)
        elif auth_type_val == "bearer":
            # Populate common token field variants to avoid false negatives due to naming differences.
            for k in ("access_token", "token", "api_key", "api_token", "auth_token"):
                config.setdefault(k, "test-token-123")
        elif auth_type_val == "basic":
            config["username"] = "test_user"
            config["password"] = "test_pass"
        else:
            # api_key connectors should not receive access_token by default.
            # Some api_key connectors also support OAuth (oauth_provider present) and the template
            # intentionally switches to Authorization: Bearer when access_token is provided.
            # In offline QA we want to validate the primary api_key path, not accidentally trigger
            # the OAuth override and create a false-negative 400/401 against the mock.
            for k in ("api_key", "token", "api_token", "auth_token"):
                config.setdefault(k, "test-token-123")
        
        return config

    def _prepare_mock_profile_for_offline_auth(self, spec: ConnectorSpec, mock_profile: MockProfile) -> None:
        """
        Configure MockProfile auth rules so QA can catch auth bugs without real credentials.
        - Enforces required auth header/value
        - Optionally forbids Authorization header when API uses custom API-key headers
        - Disables chaos for determinism
        """
        if not (getattr(spec, "category", None) and getattr(spec.category, "value", "") == "api_saas"):
            return

        # Make auth checks deterministic (no chaos during correctness gate)
        try:
            mock_profile.chaos_config.enabled = False
            mock_profile.chaos_config.error_rate = 0.0
            mock_profile.chaos_config.rate_limit_enabled = False
            mock_profile.chaos_config.malformed_response_rate = 0.0
        except Exception:
            mock_profile.chaos_config = ChaosConfig(enabled=False)

        # Many real APIs have a base_url with a path prefix (e.g. https://api.vendor.com/v2).
        # In offline QA, we set config.base_url to http://localhost:<port><prefix>.
        # Therefore, the mock server must expose endpoints under that same prefix,
        # otherwise the connector will hit "/v2/..." and get false-negative 404s.
        path_prefix = ""
        try:
            from urllib.parse import urlparse
            parsed = urlparse(str(getattr(spec, "base_url", "") or ""))
            path_prefix = (parsed.path or "").rstrip("/")
        except Exception:
            path_prefix = ""

        def _apply_prefix(p: str) -> str:
            p = (p or "").strip() or "/"
            if not p.startswith("/"):
                p = "/" + p
            if not path_prefix or path_prefix == "/":
                return p
            # Root "/" under a prefixed base_url becomes "<prefix>/"
            if p == "/":
                return f"{path_prefix}/"
            # Avoid double-prefixing
            if p == path_prefix or p.startswith(path_prefix + "/"):
                return p
            return f"{path_prefix}{p}"

        # Ensure there's always a root endpoint for safe connection checks
        endpoints = list(mock_profile.endpoints or [])
        # Rewrite existing endpoints to include base_url path prefix (if any)
        if path_prefix and path_prefix != "/":
            rewritten: List[MockEndpoint] = []
            for e in endpoints:
                try:
                    # Prefer a safe Pydantic copy when available (avoids subtle constructor mismatches).
                    if hasattr(e, "model_copy"):
                        rewritten.append(e.model_copy(update={"path": _apply_prefix(getattr(e, "path", "/"))}))
                    else:
                        # Best-effort in-place update for non-Pydantic objects.
                        setattr(e, "path", _apply_prefix(getattr(e, "path", "/")))
                        rewritten.append(e)
                except Exception:
                    # If something is malformed, keep original (fail-open).
                    rewritten.append(e)
            endpoints = rewritten

        existing = {getattr(e, "path", "") for e in endpoints}
        root_path = _apply_prefix("/")
        if root_path not in existing:
            endpoints.append(
                MockEndpoint(
                    path=root_path,
                    methods=[HttpMethod.GET],
                    response=MockResponse(status_code=200, body={"ok": True}),
                )
            )
            existing.add(root_path)

        # Ensure common "whoami" style endpoints exist so connector.test_connection
        # can validate auth against the mock server without false-negative 404s.
        # These endpoints are intentionally generic and return 200 when auth passes.
        whoami_candidates = [
            "/users/me",
            "/user/me",
            "/me",
            "/whoami",
            "/account",
            "/accounts/me",
            "/profile",
        ]
        for p in whoami_candidates:
            pp = _apply_prefix(p)
            if pp in existing:
                continue
            endpoints.append(
                MockEndpoint(
                    path=pp,
                    methods=[HttpMethod.GET],
                    response=MockResponse(status_code=200, body={"id": "me", "ok": True}),
                )
            )
            existing.add(pp)

        # Ensure the first resource endpoint exists if it's a safe static path.
        # When the resource declares pagination/incremental support we inject a
        # 2-page fixture so the QA round-trip checks can verify the connector
        # actually follows pagination and forwards the incremental param.
        try:
            resources = getattr(spec, "resources", None) or []
            if resources:
                p = (getattr(resources[0], "endpoint", None) or "/").strip() or "/"
                if "{" not in p and "}" not in p and p not in existing:
                    p = _apply_prefix(p)
                    pag_endpoints = self._build_pagination_fixture_endpoints(resources[0], p)
                    if pag_endpoints:
                        # Record where the round-trip checks should look for requests.
                        self._roundtrip_fixture = {
                            "resource_name": str(getattr(resources[0], "name", "")),
                            "path": p,
                        }
                        endpoints.extend(pag_endpoints)
                    else:
                        endpoints.append(
                            MockEndpoint(
                                path=p,
                                methods=[HttpMethod.GET],
                                response=MockResponse(status_code=200, body={"data": [], "has_more": False}),
                            )
                        )
        except Exception:
            logger.debug("pagination fixture injection skipped", exc_info=True)

        mock_profile.endpoints = endpoints

        # Auth enforcement configuration
        auth = getattr(spec, "auth", None)
        auth_type = getattr(auth, "type", None)
        auth_type_val = (getattr(auth_type, "value", str(auth_type or "")) or "").lower()
        header_name = str(getattr(auth, "header_name", "") or "").strip()
        header_prefix = str(getattr(auth, "header_prefix", "") or "").strip()

        expected_token = "test-token-123"

        # Spec-driven auth enforcement (fail-closed):
        # - If spec explicitly defines a header_name, enforce it exactly (do NOT accept Authorization fallback).
        # - Only fall back to common defaults when spec is incomplete/missing header_name.
        if not header_name:
            if auth_type_val in ("bearer", "oauth2", "oauth"):
                header_name = "Authorization"
                header_prefix = "Bearer"
            elif auth_type_val in ("api_key", "apikey"):
                header_name = "X-API-Key"
                header_prefix = ""
            else:
                header_name = "Authorization"
                header_prefix = ""

        # Basic auth isn't token-based in our mock schema; skip strict auth for now
        if auth_type_val == "basic":
            mock_profile.auth = None
            return

        token_prefix = (header_prefix + " ") if header_prefix else ""

        # Detect duplicates: if API uses custom header (not Authorization), forbid Authorization.
        forbidden_headers: List[str] = []
        if header_name.lower() != "authorization":
            forbidden_headers.append("Authorization")

        mock_profile.auth = AuthSimulation(
            type=auth_type_val or "api_key",
            valid_tokens=[expected_token],
            auth_header=header_name,
            token_prefix=token_prefix,
            forbidden_headers=forbidden_headers,
            forbidden_response=MockResponse(
                status_code=400,
                body={"error": "Bad Request", "message": "Duplicate auth headers detected"},
            ),
            unauthorized_response=MockResponse(
                status_code=401,
                body={"error": "Unauthorized", "message": "Missing/invalid authentication"},
            ),
        )

    # =========================================================================
    # PAGINATION / INCREMENTAL ROUND-TRIP FIXTURES (soft-fail QA)
    # =========================================================================

    # Watermark/timestamp the round-trip checks pass to export() as `since`.
    ROUNDTRIP_SINCE = "2024-01-01T00:00:00Z"

    def _build_pagination_fixture_endpoints(self, resource, path: str) -> List[MockEndpoint]:
        """Build a 2-page mock fixture for a list resource so QA can verify the
        connector actually follows pagination (page 2) and forwards the
        incremental filter param.

        Returns [] when the resource cannot be reliably fixtured offline
        (e.g. link/header pagination, no list support, absurd page size) — the
        caller then falls back to a simple empty endpoint and the round-trip
        checks soft-skip.

        Page 1 is the default (matcher-less) endpoint; page 2 is a matcher
        endpoint keyed on the page-2 pagination signal. The matcher-aware mock
        dispatcher serves page 2 only when that signal is present.
        """
        if not getattr(resource, "supports_list", True):
            return []

        ptype = str(getattr(resource, "pagination_type", "offset") or "offset").lower()
        pp = str(getattr(resource, "pagination_param", "offset") or "offset")
        limit = int(getattr(resource, "max_page_size", 100) or 100)
        id_field = str(getattr(resource, "id_field", "id") or "id")
        inc_field = str(getattr(resource, "incremental_field", "updated_at") or "updated_at")
        data_key = str(getattr(resource, "response_data_key", "") or "").strip() or "data"
        cursor_path = str(getattr(resource, "cursor_path", "") or "").strip()
        cursor_mode = str(getattr(resource, "cursor_mode", "response") or "response").lower()

        def _records(count: int, start_id: int) -> List[Dict[str, Any]]:
            return [
                {id_field: start_id + i, inc_field: self.ROUNDTRIP_SINCE, "name": f"item-{start_id + i}"}
                for i in range(count)
            ]

        def _wrap(records: List[Dict[str, Any]], extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            body: Dict[str, Any] = {data_key: records}
            if extra:
                body.update(extra)
            return body

        def _set_dot(body: Dict[str, Any], dotted: str, value: Any) -> None:
            parts = dotted.split(".")
            cur = body
            for key in parts[:-1]:
                cur = cur.setdefault(key, {})
            cur[parts[-1]] = value

        def _ep(matcher: Optional[RequestMatcher], body: Dict[str, Any]) -> MockEndpoint:
            return MockEndpoint(
                path=path,
                methods=[HttpMethod.GET],
                matcher=matcher,
                response=MockResponse(status_code=200, body=body),
            )

        if ptype in ("offset", "page"):
            # Offset/page stop when page returns fewer than max_page_size records.
            # Page 1 must therefore return exactly `limit` records to trigger page 2.
            if limit < 2 or limit > 500:
                return []  # too small to span pages, or too heavy to fixture
            page2_value = str(limit) if ptype == "offset" else "2"
            page1 = _ep(None, _wrap(_records(limit, 1)))
            page2 = _ep(
                RequestMatcher(query_params={pp: page2_value}),
                _wrap(_records(1, limit + 1)),
            )
            return [page2, page1]

        if ptype == "cursor":
            if cursor_mode == "last_item_id":
                # Stripe-style: has_more flag + starting_after = last record id.
                last_id = 2
                page1 = _ep(None, _wrap(_records(2, 1), {"has_more": True}))
                page2 = _ep(
                    RequestMatcher(query_params={pp: str(last_id)}),
                    _wrap(_records(1, 3), {"has_more": False}),
                )
                return [page2, page1]

            # Response-cursor mode: emit a next cursor on page 1, none on page 2.
            cursor_token = "QA_CURSOR_PAGE2"
            page1_body = _wrap(_records(2, 1))
            if cursor_path:
                _set_dot(page1_body, cursor_path, cursor_token)
            else:
                page1_body["next_cursor"] = cursor_token
            page1 = _ep(None, page1_body)
            page2 = _ep(
                RequestMatcher(query_params={pp: cursor_token}),
                _wrap(_records(1, 3)),
            )
            return [page2, page1]

        # link / unknown pagination → not reliably fixturable offline.
        return []

    async def _run_roundtrip_checks(self, spec: ConnectorSpec, mock_port: int) -> List[Dict[str, Any]]:
        """Soft-fail QA: verify pagination round-trip and incremental param
        forwarding against the 2-page mock fixture.

        Always non-blocking — every result has passed=True; failures surface as
        status="warning" so a broken connector is flagged without failing the
        whole QA gate (first-rollout policy).
        """
        results: List[Dict[str, Any]] = []
        category_val = getattr(getattr(spec, "category", None), "value", "") if getattr(spec, "category", None) else ""
        if category_val != "api_saas":
            return results

        fixture = getattr(self, "_roundtrip_fixture", None)
        if not fixture or not self._mock_server:
            return results

        resource = None
        for r in (getattr(spec, "resources", None) or []):
            if str(getattr(r, "name", "")) == fixture.get("resource_name"):
                resource = r
                break
        if resource is None:
            return results

        resource_path = fixture.get("path", "")
        obj = str(getattr(resource, "name", "")) or fixture.get("resource_name")
        inc_param = str(getattr(resource, "incremental_param", "updated_since") or "updated_since")
        supports_inc = bool(getattr(resource, "supports_incremental", False))

        def _resource_requests() -> List[Any]:
            try:
                logs = self._mock_server.get_logs()
            except Exception:
                return []
            return [lg for lg in logs if getattr(lg, "path", "") == resource_path and getattr(lg, "method", "") == "GET"]

        # ----- Check 1: pagination round-trip -----
        try:
            self._mock_server.clear_logs()
        except Exception:
            pass

        pag_test = ValidationTest(
            name="pagination_roundtrip",
            operation="export",
            params={"object": obj},
            expected_fields=["success"],
            timeout_seconds=45,
        )
        pag_run = await self._run_stdio_operation_against_mock(spec, mock_port, pag_test)
        page_requests = _resource_requests()
        distinct_pages = {
            tuple(sorted((getattr(lg, "query_params", {}) or {}).items())) for lg in page_requests
        }
        if pag_run.get("passed") and len(distinct_pages) >= 2:
            results.append({
                "test": "pagination_roundtrip",
                "passed": True,
                "status": "passed",
                "operation": "export",
                "detail": f"connector issued {len(distinct_pages)} distinct page requests",
                "duration_ms": pag_run.get("duration_ms", 0),
            })
        else:
            results.append({
                "test": "pagination_roundtrip",
                "passed": True,  # soft-fail: non-blocking warning
                "status": "warning",
                "operation": "export",
                "warning": (
                    "Connector did not follow pagination to page 2 against the mock "
                    f"fixture (distinct page requests={len(distinct_pages)}, "
                    f"export_ok={bool(pag_run.get('passed'))}). "
                    "Check pagination_param / cursor_path / response_data_key wiring."
                ),
                "duration_ms": pag_run.get("duration_ms", 0),
            })

        # ----- Check 2: incremental param forwarded -----
        if not supports_inc:
            results.append({
                "test": "incremental_param_forwarded",
                "passed": True,
                "status": "skipped",
                "operation": "export",
                "warning": "Resource does not declare supports_incremental; skipped.",
                "duration_ms": 0,
            })
            return results

        try:
            self._mock_server.clear_logs()
        except Exception:
            pass

        inc_test = ValidationTest(
            name="incremental_param_forwarded",
            operation="export",
            params={"object": obj, "since": self.ROUNDTRIP_SINCE},
            expected_fields=["success"],
            timeout_seconds=45,
        )
        inc_run = await self._run_stdio_operation_against_mock(spec, mock_port, inc_test)
        forwarded = any(
            inc_param in (getattr(lg, "query_params", {}) or {}) for lg in _resource_requests()
        )
        if inc_run.get("passed") and forwarded:
            results.append({
                "test": "incremental_param_forwarded",
                "passed": True,
                "status": "passed",
                "operation": "export",
                "detail": f"incremental param '{inc_param}' forwarded to API",
                "duration_ms": inc_run.get("duration_ms", 0),
            })
        else:
            results.append({
                "test": "incremental_param_forwarded",
                "passed": True,  # soft-fail: non-blocking warning
                "status": "warning",
                "operation": "export",
                "warning": (
                    f"Incremental param '{inc_param}' was not forwarded to the API when "
                    f"`since` was supplied (export_ok={bool(inc_run.get('passed'))}). "
                    "Check incremental_param wiring in the connector template."
                ),
                "duration_ms": inc_run.get("duration_ms", 0),
            })

        return results

    async def _test_api_auth_against_mock_stdio(self, spec: ConnectorSpec, mock_port: int) -> Dict[str, Any]:
        """Fail-closed offline auth smoke test for api_saas connectors using stdio MCP."""
        start = datetime.now()

        if not (getattr(spec, "category", None) and getattr(spec.category, "value", "") == "api_saas"):
            return {"test": "api_auth_offline", "passed": True, "message": "Skipped (non api_saas)"}

        connector_dir = getattr(self, "_connector_dir", None)
        if not connector_dir:
            return {"test": "api_auth_offline", "passed": False, "error": "QA missing connector_dir", "duration_ms": 0}

        proc = None
        try:
            py = sys.executable or "python3"
            env = os.environ.copy()
            env.pop("DOCKER_CONTAINER", None)
            env["MCP_HTTP_MODE"] = "false"
            env["PYTHONUNBUFFERED"] = "1"
            # QA mock servers bind to localhost; the connector's SSRF guard
            # (_ssrf_check_url in base_connector.py) blocks loopback/private IPs
            # and would return (False, 0, ...) -> opaque "HTTP 0" validation
            # failures. This opt-out is the one documented in base_connector.py
            # ("use ONLY when testing against a localhost mock server"). It is
            # scoped to this ephemeral validation subprocess only — production
            # connectors are spawned by the orchestrator/MCP runtime, which
            # never sets it, so the SSRF guard stays fully active in prod.
            env["MCP_ALLOW_PRIVATE_NETWORKS"] = "true"

            proc = await asyncio.create_subprocess_exec(
                py, "connector.py",
                cwd=str(connector_dir),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            await asyncio.sleep(0.5)

            # Find test_connection tool via tools/list
            list_request = {"jsonrpc": "2.0", "id": 210, "method": "tools/list"}
            list_response = await asyncio.wait_for(
                self._send_jsonrpc_line(proc, list_request),
                timeout=self.STDIO_RESPONSE_TIMEOUT,
            )
            tools = (list_response or {}).get("result", {}).get("tools", []) or []
            tool_name = None
            for t in tools:
                n = (t or {}).get("name", "")
                if n.endswith("_test_connection") or n == "test_connection":
                    tool_name = n
                    break
            if not tool_name:
                return {
                    "test": "api_auth_offline",
                    "passed": False,
                    "error": "No test_connection tool found",
                    "duration_ms": (datetime.now() - start).total_seconds() * 1000,
                }

            cfg = self._get_test_config(spec, mock_port)
            call_request = {
                "jsonrpc": "2.0",
                "id": 211,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": {"config": cfg}},
            }
            call_response = await asyncio.wait_for(
                self._send_jsonrpc_line(proc, call_request),
                timeout=self.STDIO_RESPONSE_TIMEOUT,
            )

            if not call_response:
                return {
                    "test": "api_auth_offline",
                    "passed": False,
                    "error": "Empty response from tools/call",
                    "duration_ms": (datetime.now() - start).total_seconds() * 1000,
                }
            if "error" in call_response:
                return {
                    "test": "api_auth_offline",
                    "passed": False,
                    "error": f"JSON-RPC error: {call_response.get('error')}",
                    "duration_ms": (datetime.now() - start).total_seconds() * 1000,
                }

            result = call_response.get("result") or {}
            if not bool(result.get("success") is True):
                # Best-effort diagnostics: pull mock server request logs to reveal which headers were sent.
                expected_auth: Dict[str, Any] = {}
                try:
                    auth = getattr(spec, "auth", None)
                    auth_type = getattr(auth, "type", None)
                    auth_type_val = (getattr(auth_type, "value", str(auth_type or "")) or "").lower()
                    header_name = str(getattr(auth, "header_name", "") or "").strip()
                    header_prefix = str(getattr(auth, "header_prefix", "") or "").strip()
                    if not header_name:
                        if auth_type_val in ("bearer", "oauth2", "oauth"):
                            header_name, header_prefix = "Authorization", "Bearer"
                        elif auth_type_val in ("api_key", "apikey"):
                            header_name, header_prefix = "X-API-Key", ""
                        else:
                            header_name, header_prefix = "Authorization", ""
                    expected_auth = {
                        "auth_header": header_name,
                        "token_prefix": (header_prefix + " ") if header_prefix else "",
                        "auth_type": auth_type_val or None,
                    }
                except Exception:
                    expected_auth = {}

                mock_logs: Any = None
                last_request: Dict[str, Any] = {}
                try:
                    import httpx

                    resp = httpx.get(f"http://localhost:{mock_port}/_logs", timeout=2.0)
                    if resp.status_code == 200:
                        data = resp.json() or {}
                        logs = data.get("logs") or []
                        if isinstance(logs, list) and logs:
                            last = logs[-1] if isinstance(logs[-1], dict) else None
                            if last:
                                # Redact auth header values (keep scheme/prefix)
                                headers = dict(last.get("headers") or {})
                                redacted_headers: Dict[str, str] = {}
                                for k, v in headers.items():
                                    ks = str(k)
                                    vs = str(v)
                                    ksl = ks.lower()
                                    if ksl in ("authorization", "x-api-key", "x-shopify-access-token", "private-token") or (
                                        expected_auth.get("auth_header", "").lower() == ksl
                                    ):
                                        if vs.lower().startswith("bearer "):
                                            redacted_headers[ks] = "Bearer <redacted>"
                                        elif vs.lower().startswith("basic "):
                                            redacted_headers[ks] = "Basic <redacted>"
                                        elif len(vs) > 0:
                                            redacted_headers[ks] = "<redacted>"
                                        else:
                                            redacted_headers[ks] = vs
                                    else:
                                        # Keep non-sensitive headers, but avoid dumping huge values.
                                        redacted_headers[ks] = vs if len(vs) <= 200 else (vs[:200] + "…")

                                last_request = {
                                    "method": last.get("method"),
                                    "path": last.get("path"),
                                    "response_status": last.get("response_status"),
                                    "headers": redacted_headers,
                                }
                            mock_logs = logs[-10:]  # keep small tail
                except Exception:
                    mock_logs = None

                return {
                    "test": "api_auth_offline",
                    "passed": False,
                    "error": f"test_connection failed against mock: {result}",
                    "response_sample": result,
                    "expected_auth": expected_auth,
                    "mock_last_request": last_request or None,
                    "mock_logs_tail": mock_logs,
                    "duration_ms": (datetime.now() - start).total_seconds() * 1000,
                }

            return {"test": "api_auth_offline", "passed": True, "duration_ms": (datetime.now() - start).total_seconds() * 1000}
        except Exception as e:
            return {"test": "api_auth_offline", "passed": False, "error": str(e), "duration_ms": (datetime.now() - start).total_seconds() * 1000}
        finally:
            if proc:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:
                        pass
    
    async def _run_test(
        self,
        test: ValidationTest,
        spec: ConnectorSpec,
        mock_port: int,
    ) -> Dict[str, Any]:
        """Run a single validation test"""
        
        start = datetime.now()
        
        try:
            category_val = getattr(getattr(spec, "category", None), "value", "") if getattr(spec, "category", None) else ""

            # For api_saas, run real stdio MCP call against mock server (offline gate).
            if category_val == "api_saas" and test.operation in ("test_connection", "discover_schema", "export", "validate_config", "get_capabilities"):
                return await self._run_stdio_operation_against_mock(spec, mock_port, test)

            # Otherwise, keep legacy behavior (non api_saas may require real infra fixtures).
            op_names = [op.name for op in spec.operations]
            if test.operation not in op_names and test.operation != 'get_capabilities':
                return {
                    "test": test.name,
                    "passed": False,
                    "error": f"Operation '{test.operation}' not found in spec",
                    "duration_ms": 0,
                }

            duration = (datetime.now() - start).total_seconds() * 1000
            return {
                "test": test.name,
                "passed": False,
                "operation": test.operation,
                "status": "skipped",
                "duration_ms": duration,
                "warning": "Skipped (no runtime fixture)",
                "response_sample": {"success": False, "message": "Skipped (no runtime fixture)"},
            }
            
        except asyncio.TimeoutError:
            return {
                "test": test.name,
                "passed": False,
                "error": f"Test timed out after {test.timeout_seconds}s",
                "duration_ms": test.timeout_seconds * 1000,
            }
        
        except Exception as e:
            duration = (datetime.now() - start).total_seconds() * 1000
            return {
                "test": test.name,
                "passed": False,
                "error": str(e),
                "duration_ms": duration,
            }

    async def _run_stdio_operation_against_mock(self, spec: ConnectorSpec, mock_port: int, test: "ValidationTest") -> Dict[str, Any]:
        """
        Execute a ValidationTest by spawning the connector in stdio mode and calling tools/call.
        This is the offline acceptance path for api_saas: validates auth + wiring against mock server.
        """
        start = datetime.now()
        connector_dir = getattr(self, "_connector_dir", None)
        if not connector_dir:
            return {"test": test.name, "passed": False, "error": "QA environment missing connector_dir", "duration_ms": 0}

        proc = None
        try:
            py = sys.executable or "python3"
            env = os.environ.copy()
            env.pop("DOCKER_CONTAINER", None)
            env["MCP_HTTP_MODE"] = "false"
            env["PYTHONUNBUFFERED"] = "1"
            # QA mock servers bind to localhost; the connector's SSRF guard
            # (_ssrf_check_url in base_connector.py) blocks loopback/private IPs
            # and would return (False, 0, ...) -> opaque "HTTP 0" validation
            # failures. This opt-out is the one documented in base_connector.py
            # ("use ONLY when testing against a localhost mock server"). It is
            # scoped to this ephemeral validation subprocess only — production
            # connectors are spawned by the orchestrator/MCP runtime, which
            # never sets it, so the SSRF guard stays fully active in prod.
            env["MCP_ALLOW_PRIVATE_NETWORKS"] = "true"

            proc = await asyncio.create_subprocess_exec(
                py, "connector.py",
                cwd=str(connector_dir),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            await asyncio.sleep(0.5)

            # tools/list
            list_request = {"jsonrpc": "2.0", "id": 310, "method": "tools/list"}
            list_response = await asyncio.wait_for(
                self._send_jsonrpc_line(proc, list_request),
                timeout=self.STDIO_RESPONSE_TIMEOUT,
            )
            tools = (list_response or {}).get("result", {}).get("tools", []) or []

            # Find tool by suffix _<operation>
            op = test.operation
            tool_name = None
            for t in tools:
                n = (t or {}).get("name", "")
                if n == op or n.endswith(f"_{op}"):
                    tool_name = n
                    break
            if op == "get_capabilities" and not tool_name:
                for t in tools:
                    n = (t or {}).get("name", "")
                    if n.endswith("_get_capabilities"):
                        tool_name = n
                        break

            if not tool_name:
                return {
                    "test": test.name,
                    "passed": False,
                    "error": f"Tool not found for operation '{op}'",
                    "duration_ms": (datetime.now() - start).total_seconds() * 1000,
                }

            # Build args: always include config pointing to mock server
            cfg = self._get_test_config(spec, mock_port)
            arguments = dict(test.params or {})
            # Normalize: test.params may already contain config, but enforce ours for api_saas
            arguments["config"] = cfg

            call_request = {
                "jsonrpc": "2.0",
                "id": 311,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            }
            call_response = await asyncio.wait_for(
                self._send_jsonrpc_line(proc, call_request),
                timeout=self.STDIO_RESPONSE_TIMEOUT,
            )

            if not call_response:
                return {
                    "test": test.name,
                    "passed": False,
                    "error": "Empty response from tools/call",
                    "duration_ms": (datetime.now() - start).total_seconds() * 1000,
                }
            if "error" in call_response:
                return {
                    "test": test.name,
                    "passed": False,
                    "error": f"JSON-RPC error: {call_response.get('error')}",
                    "duration_ms": (datetime.now() - start).total_seconds() * 1000,
                }

            result = call_response.get("result") or {}
            # Many connector methods return dicts; accept success=true or valid=true depending on op
            passed = True
            if op == "validate_config":
                passed = bool(result.get("valid") is True)
            else:
                passed = bool(result.get("success") is True)

            if not passed:
                return {
                    "test": test.name,
                    "passed": False,
                    "error": f"Operation '{op}' failed: {result}",
                    "response_sample": result,
                    "duration_ms": (datetime.now() - start).total_seconds() * 1000,
                }

            return {
                "test": test.name,
                "passed": True,
                "operation": op,
                "duration_ms": (datetime.now() - start).total_seconds() * 1000,
                "response_sample": result,
            }
        except Exception as e:
            return {
                "test": test.name,
                "passed": False,
                "error": str(e),
                "duration_ms": (datetime.now() - start).total_seconds() * 1000,
            }
        finally:
            if proc:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:
                        pass
    
    # =========================================================================
    # ERROR CLASSIFICATION
    # =========================================================================
    
    def _classify_error(self, test_result: Dict[str, Any]) -> QAErrorCode:
        """Classify an error based on test result"""
        error = test_result.get('error', '').lower()
        
        if 'syntax' in error:
            return QAErrorCode.SYNTAX_ERROR
        if 'import' in error:
            return QAErrorCode.IMPORT_ERROR
        if 'auth' in error or 'unauthorized' in error or '401' in error:
            return QAErrorCode.AUTH_FAIL
        if 'timeout' in error:
            return QAErrorCode.CONN_TIMEOUT
        if 'refused' in error:
            return QAErrorCode.CONN_REFUSED
        if 'parse' in error or 'json' in error:
            return QAErrorCode.PARSE_ERROR
        if 'missing' in error:
            return QAErrorCode.MISSING_FIELD
        if 'schema' in error:
            return QAErrorCode.SCHEMA_MISMATCH
        
        return QAErrorCode.OPERATION_FAILED
    
    def _is_recoverable(self, feedback: QAFeedback) -> bool:
        """Check if the error is potentially recoverable with retry"""
        recoverable_codes = {
            QAErrorCode.CONN_TIMEOUT,
            QAErrorCode.CONN_REFUSED,
            QAErrorCode.AUTH_FAIL,  # Could be transient
        }
        return feedback.error_code in recoverable_codes
    
    # =========================================================================
    # SUGGESTIONS
    # =========================================================================
    
    def _generate_suggestions(
        self,
        feedback: QAFeedback,
        spec: ConnectorSpec
    ) -> List[str]:
        """Generate improvement suggestions based on failures"""
        
        suggestions = []
        
        if feedback.error_code == QAErrorCode.SYNTAX_ERROR:
            suggestions.append("Check generated code for syntax errors")
            suggestions.append("Verify Jinja2 template syntax")
        
        elif feedback.error_code == QAErrorCode.IMPORT_ERROR:
            suggestions.append("Check python_dependencies in spec")
            suggestions.append("Verify all required packages are listed")
        
        elif feedback.error_code == QAErrorCode.AUTH_FAIL:
            suggestions.append("Verify auth configuration in spec")
            suggestions.append("Check that mock server is simulating auth correctly")
        
        elif feedback.error_code == QAErrorCode.PARSE_ERROR:
            suggestions.append("Check response parsing in generated code")
            suggestions.append("Verify mock server returns valid JSON")
        
        elif feedback.error_code == QAErrorCode.MISSING_FIELD:
            suggestions.append("Check required fields in operation responses")
            suggestions.append("Verify mock profile includes expected response structure")
        
        elif feedback.error_code == QAErrorCode.OPERATION_FAILED:
            suggestions.append("Review operation implementation in template")
            suggestions.append("Check parameter handling")
        
        return suggestions
    
    # =========================================================================
    # CLEANUP
    # =========================================================================
    
    async def _cleanup(self):
        """Clean up test resources"""
        
        # Stop mock server
        await self._stop_mock_server()
        
        # Remove temp directory
        if self._temp_dir and self._temp_dir.exists():
            try:
                shutil.rmtree(self._temp_dir)
                self.log(f"Cleaned up temp directory: {self._temp_dir}")
            except Exception as e:
                self.log(f"Failed to cleanup temp dir: {e}", "warning")
        
        self._temp_dir = None
    
    # =========================================================================
    # CONVENIENCE METHODS
    # =========================================================================


# =============================================================================
# DRAFT MODE SUPPORT
# =============================================================================

@dataclass
class DraftConnector:
    """
    A connector that failed validation but may still be useful.
    
    Returned when max_iterations is exceeded but the connector
    has partial functionality.
    """
    spec: ConnectorSpec
    code: str
    feedback: QAFeedback
    is_draft: bool = True
    warnings: List[str] = field(default_factory=list)
    
    def __post_init__(self):
        self.warnings.append("This connector failed full validation and is in DRAFT mode")
        self.warnings.append(f"Validation error: {self.feedback.error_message}")
        if self.feedback.suggestions:
            self.warnings.extend([f"Suggestion: {s}" for s in self.feedback.suggestions])

