"""
Agent Orchestrator

Coordinates the agent swarm pipeline for connector generation.

Pipeline Flow:
0. DocResearcher → Fetches docs from Context7 (if enabled)
1. Researcher → Analyzes API docs → MockProfile
2. Architect → Designs connector → ConnectorSpec
3. Builder → Generates code → Python code
4. QA → Validates connector → QAFeedback
5. (If failed) → Retry loop with feedback to Architect
6. Output → ConnectorArtifacts or DraftConnector

VERSION: 2.0.0 (Refactored for robustness)
"""

import json
import asyncio
import logging
from typing import Dict, Any, Optional, List
from datetime import datetime
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

# Use relative imports within the package
from .base import BaseAgent, AgentResult
from ._helpers import is_direct_spec_url
from .doc_researcher import DocResearcherAgent, DocumentationResult
from .researcher import ResearcherAgent
from .architect import ArchitectAgent
from .qa import QAAgent, QAFeedback, QAErrorCode, DraftConnector
from ..schemas.spec import ConnectorSpec, ConnectorCategory, ConfigField, AuthConfig, AuthType, ParameterType
from ..schemas.mock import MockProfile
from ..schemas.mock import create_database_mock_profile
from .pipeline_context import PipelineContext
from ..schemas.quality import ConnectorQualityTierCalculator
from ..generator.builder import ConnectorBuilder, generate_metadata
from ..deployment.service import ConnectorArtifacts as DeploymentArtifacts

logger = logging.getLogger(__name__)


# =============================================================================
# PIPELINE STATUS
# =============================================================================

class PipelineStatus(str, Enum):
    """Pipeline execution status"""
    PENDING = "pending"
    DOC_RESEARCH = "doc_research"  # Fetching docs from Context7
    RESEARCHING = "researching"
    DESIGNING = "designing"
    BUILDING = "building"
    VALIDATING = "validating"
    RETRYING = "retrying"
    SUCCESS = "success"
    FAILED = "failed"
    DRAFT = "draft"  # Failed validation but usable


@dataclass
class ConnectorArtifacts:
    """
    Complete output from a successful connector generation.
    
    Contains all files needed to deploy the connector.
    """
    spec: ConnectorSpec
    code: str
    metadata_json: str
    requirements_txt: str
    dockerfile: str
    mock_profile: MockProfile
    
    # Validation info
    validation_passed: bool = True
    validation_feedback: Optional[QAFeedback] = None


@dataclass
class PipelineResult:
    """
    Result from the orchestrator pipeline.
    """
    status: PipelineStatus
    artifacts: Optional[ConnectorArtifacts] = None
    draft: Optional[DraftConnector] = None
    
    # Deployment info
    deployment: Optional[Dict[str, Any]] = None
    
    # Execution details
    total_time_ms: float = 0
    iterations: int = 0
    stages: List[Dict[str, Any]] = field(default_factory=list)  # Track workflow stages
    
    # Agent results
    doc_researcher_result: Optional[AgentResult] = None
    researcher_result: Optional[AgentResult] = None
    architect_result: Optional[AgentResult] = None
    qa_result: Optional[AgentResult] = None
    
    # Error info
    error_message: str = ""
    error_stage: str = ""
    
    @property
    def success(self) -> bool:
        return self.status == PipelineStatus.SUCCESS
    
    @property
    def has_output(self) -> bool:
        return self.artifacts is not None or self.draft is not None
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status.value,
            "success": self.success,
            "has_output": self.has_output,
            "total_time_ms": self.total_time_ms,
            "iterations": self.iterations,
            "error_message": self.error_message,
            "error_stage": self.error_stage,
            "stages": self.stages,
        }


# =============================================================================
# ORCHESTRATOR
# =============================================================================

class AgentOrchestrator(BaseAgent):
    """
    Orchestrates the agent swarm for connector generation.
    """
    
    MAX_PIPELINE_ITERATIONS = 3
    
    def __init__(self):
        super().__init__("Orchestrator")
        
        # Initialize agents
        self.doc_researcher = DocResearcherAgent()
        self.researcher = ResearcherAgent()
        self.architect = ArchitectAgent()
        self.qa = QAAgent()
        self.builder = ConnectorBuilder()

        # Deterministic pre-classification hints for ambiguous names (pre-doc-research)
        # This prevents fetching irrelevant Context7 docs (e.g., "oracle" NPM libs) and
        # keeps the pipeline aligned with intended connector type.
        self._name_category_hints = {
            "oracle": ConnectorCategory.RELATIONAL_DB,
            "postgres": ConnectorCategory.RELATIONAL_DB,
            "postgresql": ConnectorCategory.RELATIONAL_DB,
            "mysql": ConnectorCategory.RELATIONAL_DB,
            "mariadb": ConnectorCategory.RELATIONAL_DB,
            "sqlserver": ConnectorCategory.RELATIONAL_DB,
            "mssql": ConnectorCategory.RELATIONAL_DB,
            "mongodb": ConnectorCategory.DOCUMENT_DB,
            "cassandra": ConnectorCategory.WIDE_COLUMN_DB,
            "snowflake": ConnectorCategory.DATA_WAREHOUSE,
            "bigquery": ConnectorCategory.DATA_WAREHOUSE,
            "redshift": ConnectorCategory.DATA_WAREHOUSE,
        }

        # Context7 library-name overrides for DB connectors (we want driver docs, not random packages)
        self._context7_library_overrides = {
            "oracle": "python-oracledb",   # /oracle/python-oracledb
            "postgresql": "psycopg",
            "postgres": "psycopg",
            "mysql": "PyMySQL==1.1.3",
            "mongodb": "pymongo",
            "sqlserver": "pyodbc",
            "mssql": "pyodbc",
        }

        self._db_categories = {
            ConnectorCategory.RELATIONAL_DB,
            ConnectorCategory.DOCUMENT_DB,
            ConnectorCategory.WIDE_COLUMN_DB,
            ConnectorCategory.DATA_WAREHOUSE,
        }

    def _apply_preclassification(self, ctx: PipelineContext) -> None:
        """
        Best-effort preclassification before DocResearcher runs.
        This is intentionally deterministic and name-based to avoid LLM ambiguity.
        """
        if ctx.category_override:
            return
        key = (ctx.api_name or "").strip().lower()
        hint = self._name_category_hints.get(key)
        if hint:
            ctx.category_override = hint
            self.log(f"Preclassified '{ctx.api_name}' as category_override={hint.value}")

    def _update_status(self, status: PipelineStatus, details: Dict = None):
        """Update pipeline status"""
        self.log(f"Pipeline status: {status.value}")
    
    def _map_status_to_stage_name(self, status: PipelineStatus) -> Optional[str]:
        """Map PipelineStatus to user-friendly stage name"""
        mapping = {
            PipelineStatus.DOC_RESEARCH: "Documentation",
            PipelineStatus.RESEARCHING: "Research",
            PipelineStatus.DESIGNING: "Specification",
            PipelineStatus.BUILDING: "Implementation",
            PipelineStatus.VALIDATING: "Validation",
        }
        return mapping.get(status)
    
    def _record_stage(self, result: PipelineResult, status: PipelineStatus, duration_ms: float = 0, stage_status: str = "completed"):
        """Record a workflow stage in the pipeline result"""
        stage_name = self._map_status_to_stage_name(status)
        if stage_name:
            result.stages.append({
                "name": stage_name,
                "status": stage_status,
                "duration_ms": duration_ms
            })
    
    def _log_retry_iteration(self, ctx: "PipelineContext", passed: bool):
        """
        Log structured JSON for each retry iteration for observability.
        
        Captures:
        - iteration number
        - error code/taxonomy
        - top recommended changes
        - spec fingerprint + stagnation flags
        """
        try:
            log_data = {
                "event": "toolgen.retry_iteration",
                "connector": ctx.api_name,
                "iteration": ctx.iteration,
                "max_iterations": ctx.max_iterations,
                "passed": passed,
            }
            
            if ctx.qa_feedback and not passed:
                # Error taxonomy
                log_data["error_code"] = ctx.qa_feedback.error_code.value
                
                # Structured feedback type
                structured = ctx.qa_feedback.structured_feedback or {}
                log_data["failure_type"] = structured.get("type", "unknown")
                
                # Top recommended changes (limit to 3)
                recommended = structured.get("recommended_spec_changes") or []
                log_data["recommended_changes"] = [
                    {"path": c.get("path"), "action": c.get("action"), "value": str(c.get("value", ""))[:50]}
                    for c in recommended[:3]
                ]
                
                # Stagnation info
                log_data["spec_fingerprint"] = ctx.compute_spec_fingerprint()
                log_data["stagnation_count"] = ctx.get_stagnation_count()
                log_data["stagnation_detected"] = log_data["stagnation_count"] > 1
                
                # History size
                log_data["feedback_history_size"] = len(ctx.qa_feedback_history)
            
            logger.info(json.dumps(log_data))
        except Exception as e:
            logger.warning(f"Failed to log retry iteration: {e}")

    async def execute(
        self,
        api_name: str,
        description: str = "",
        docs_url: str = None,
        docs_text: str = None,
        use_context7: bool = True,
        library_id: str = None,
        category_override: ConnectorCategory = None,
        api_category_hint: str = None,
        developer_mode: bool = False,
        enable_chaos: bool = True,
        output_dir: Path = None,
    ) -> AgentResult[PipelineResult]:
        """
        Execute the full pipeline to generate a connector.
        Refactored to use phase methods and typed context.
        """
        start_time = datetime.now()
        self.log_step(f"Connector Generation Pipeline: {api_name}", "started")
        
        # Initialize context
        context = PipelineContext(
            api_name=api_name,
            description=description,
            docs_url=docs_url,
            docs_text=docs_text,
            use_context7=use_context7,
            library_id=library_id,
            category_override=category_override,
            api_category_hint=api_category_hint,
            developer_mode=developer_mode,
            enable_chaos=enable_chaos,
            output_dir=output_dir,
            max_iterations=self.MAX_PIPELINE_ITERATIONS
        )
        
        pipeline_result = PipelineResult(status=PipelineStatus.PENDING)
        
        try:
            # Pre-classify before doc research so we fetch the right docs (or skip) deterministically.
            self._apply_preclassification(context)

            # PHASE 0: DOC RESEARCH
            await self._phase_doc_research(context, pipeline_result)
            
            # PHASE 1: RESEARCH
            if not await self._phase_api_research(context, pipeline_result):
                return self._wrap_result(pipeline_result, start_time)
            
            # PHASE 2-4: LOOP (Architecture -> Build -> Validation)
            await self._run_generation_loop(context, pipeline_result)
            
            # FINALIZE
            self._finalize_pipeline(context, pipeline_result)
            
            return self._wrap_result(pipeline_result, start_time)
            
        except Exception as e:
            self.log(f"Pipeline failed with exception: {e}", "error")
            pipeline_result.status = PipelineStatus.FAILED
            pipeline_result.error_message = str(e)
            pipeline_result.error_stage = "orchestration"
            return self._wrap_result(pipeline_result, start_time)

    # =========================================================================
    # PHASE METHODS
    # =========================================================================

    async def _augment_endpoints_from_openapi_url(self, ctx: PipelineContext) -> None:
        """If ctx.docs_url points at a direct OpenAPI spec, fetch + parse it
        and populate documentation_result.api_endpoints. The endpoints become
        ResourceSynthesizer's `doc_api_endpoints` and write_detector input
        downstream — so any API with a public spec generates a usable connector
        even when Context7 has minimal coverage.
        """
        url = (ctx.docs_url or "").strip()
        if not is_direct_spec_url(url):
            return
        try:
            from .discoverer import _fetch_spec_body
            from utils.openapi_discovery import parse_openapi_spec
        except Exception:
            try:
                from ..utils.openapi_discovery import parse_openapi_spec  # type: ignore
                from .discoverer import _fetch_spec_body  # type: ignore
            except Exception as e:
                self.log(f"OpenAPI augmentation: imports unavailable ({e})", "debug")
                return

        from src.utils.spec_limits import SpecRefusedError, parse_spec

        spec_body = await _fetch_spec_body(url)
        if not spec_body:
            self.log(f"OpenAPI augmentation: failed to fetch {url}", "warning")
            return
        try:
            parsed = await parse_spec(spec_body, parse_openapi_spec, source_url=url)
        except SpecRefusedError:
            raise
        except Exception as e:
            self.log(f"OpenAPI augmentation: parse failed for {url}: {e}", "warning")
            return
        if not parsed.success or not parsed.endpoints:
            return

        from .architect_rest import select_spec_endpoints

        all_endpoints = [
            {
                "path": ep.path,
                "method": ep.method.upper(),
                "description": ep.summary or ep.description or "",
                "parameters": ep.parameters or [],
            }
            for ep in parsed.endpoints
        ]
        # A large spec is ranked whole and only its top resources' endpoints
        # are kept — never the first 500 in spec order.
        endpoints, _resources_dropped = select_spec_endpoints(all_endpoints)
        if _resources_dropped:
            self.log(
                f"OpenAPI augmentation: kept {len(endpoints)} of "
                f"{len(all_endpoints)} endpoints (the top-ranked resources; "
                f"{len(_resources_dropped)} resources left out)",
                "info",
            )

        # Build a concise human-readable summary of the spec for the Researcher
        # LLM. Feeding the raw OpenAPI JSON makes smaller models (qwen2.5:7b,
        # mistral:7b) echo it back verbatim instead of analyzing — they treat
        # it as content rather than reference material. A bulleted endpoint
        # list with the base URL and auth scheme is much more steerable.
        def _summarize_spec() -> str:
            lines: List[str] = [f"# {ctx.api_name} API summary (from OpenAPI spec at {url})"]
            base = (parsed.base_url or "").strip()
            if base:
                lines.append(f"\nBase URL: {base}")
            schemes = getattr(parsed, "security_schemes", None) or []
            if schemes:
                names = [str((s.get("type") if isinstance(s, dict) else getattr(s, "type", "")) or "") for s in schemes]
                names = [n for n in names if n]
                if names:
                    lines.append(f"Auth schemes: {', '.join(sorted(set(names)))}")
            if len(endpoints) < len(all_endpoints):
                lines.append(
                    f"\n## Endpoints ({len(endpoints)} of {len(all_endpoints)} total, "
                    f"the top-ranked resources)"
                )
            else:
                lines.append(f"\n## Endpoints ({len(endpoints)} total)")
            for ep in endpoints[:80]:  # cap to keep prompt small even for big specs
                # An operation with no summary or description has no first line.
                desc = next(iter((ep.get("description") or "").strip().splitlines()), "")[:120]
                desc_part = f" — {desc}" if desc else ""
                lines.append(f"- {ep['method']} {ep['path']}{desc_part}")
            if len(endpoints) > 80:
                lines.append(f"... (+{len(endpoints) - 80} more endpoints)")
            return "\n".join(lines)

        spec_summary = _summarize_spec()

        if ctx.documentation_result is None:
            ctx.documentation_result = DocumentationResult(
                success=True,
                library_name=ctx.api_name,
                library_id=None,
                documentation=spec_summary,
                documentation_length=len(spec_summary),
                topics_fetched=["openapi"],
                source="openapi_spec",
                api_endpoints=endpoints,
                auth_info=None,
                metadata={"spec_url": url, "structured": True},
            )
        else:
            # Don't clobber a richer Context7 result — only fill in when
            # endpoints are missing.
            if not ctx.documentation_result.api_endpoints:
                ctx.documentation_result.api_endpoints = endpoints
                meta = dict(ctx.documentation_result.metadata or {})
                meta["spec_url"] = url
                meta["structured"] = True
                ctx.documentation_result.metadata = meta

        self.log(
            f"OpenAPI augmentation: injected {len(endpoints)} endpoints from {url}",
            "info",
        )

    async def _phase_doc_research(self, ctx: PipelineContext, result: PipelineResult):
        """Phase 0: Documentation Research via Context7"""
        if ctx.use_context7 and not ctx.docs_text:
            stage_start = datetime.now()
            self._update_status(PipelineStatus.DOC_RESEARCH)
            
            try:
                # For DB connectors, fetch driver docs instead of resolving ambiguous product names.
                lib_name = ctx.api_name
                if ctx.category_override in self._db_categories:
                    lib_name = self._context7_library_overrides.get((ctx.api_name or "").lower(), ctx.api_name)

                doc_result = await self.doc_researcher.execute(
                    library_name=lib_name,
                    # DB connectors care about connection/auth and query semantics, not HTTP endpoints.
                    topics=(
                        ["connection", "authentication", "dsn", "query", "transactions"]
                        if ctx.category_override in self._db_categories
                        else ["api", "authentication", "endpoints"]
                    ),
                )
                
                ctx.update_from_doc_research(doc_result.output if doc_result.success else None)
                result.doc_researcher_result = doc_result

                if doc_result.success and ctx.documentation_result:
                    self.log(f"Context7 docs fetched: {ctx.documentation_result.documentation_length} chars")
                    stage_duration = (datetime.now() - stage_start).total_seconds() * 1000
                    self._record_stage(result, PipelineStatus.DOC_RESEARCH, stage_duration, "completed")
                else:
                    stage_duration = (datetime.now() - stage_start).total_seconds() * 1000
                    self._record_stage(result, PipelineStatus.DOC_RESEARCH, stage_duration, "failed")
                    
            except Exception as e:
                self.log(f"Context7 doc research failed (continuing): {e}", "warning")
                stage_duration = (datetime.now() - stage_start).total_seconds() * 1000
                self._record_stage(result, PipelineStatus.DOC_RESEARCH, stage_duration, "failed")

        # Always try OpenAPI augmentation when a direct spec URL was provided,
        # independent of whether Context7 was queried. This is the fast path
        # for users who hand us a Swagger/OpenAPI URL directly.
        if ctx.docs_url:
            await self._augment_endpoints_from_openapi_url(ctx)

    async def _phase_api_research(self, ctx: PipelineContext, result: PipelineResult) -> bool:
        """Phase 1: API Research & Mock Profile"""
        stage_start = datetime.now()
        self._update_status(PipelineStatus.RESEARCHING)

        # If we already know this is a database connector, skip HTTP API research entirely.
        # The generic ResearcherAgent is optimized for REST APIs and will hallucinate endpoints/auth
        # for databases (e.g., confusing Oracle DB vs Oracle Cloud APIs).
        if ctx.category_override in self._db_categories:
            try:
                mock_profile = create_database_mock_profile(ctx.api_name)
                synthetic = AgentResult(
                    success=True,
                    agent_name=self.researcher.name,
                    output=mock_profile,
                    metadata={
                        "api_name": ctx.api_name,
                        "endpoints_count": len(mock_profile.endpoints),
                        "skipped_http_research": True,
                        "reason": "database_category_preclassified",
                    },
                    execution_time_ms=0,
                )
                ctx.update_from_research(synthetic)
                result.researcher_result = synthetic
                stage_duration = (datetime.now() - stage_start).total_seconds() * 1000
                self._record_stage(result, PipelineStatus.RESEARCHING, stage_duration, "completed")
                self.log(f"Skipped HTTP research for DB connector; using database mock profile ({ctx.api_name})")
                return True
            except Exception as e:
                # If our shortcut fails, fall back to the normal researcher path.
                self.log(f"DB preclassified research shortcut failed, falling back: {e}", "warning")
        
        # Use fetched docs if no override provided
        effective_docs = ctx.docs_text or (ctx.documentation_result.documentation if ctx.documentation_result else None)
        
        # Add timeout wrapper (90s max for entire research phase)
        try:
            researcher_result = await asyncio.wait_for(
                self.researcher.execute(
                    api_name=ctx.api_name,
                    description=ctx.description,
                    docs_url=ctx.docs_url,
                    docs_text=effective_docs,
                ),
                timeout=90.0
            )
        except asyncio.TimeoutError:
            result.status = PipelineStatus.FAILED
            result.error_message = "API research timed out after 90 seconds"
            result.error_stage = "research"
            stage_duration = (datetime.now() - stage_start).total_seconds() * 1000
            self._record_stage(result, PipelineStatus.RESEARCHING, stage_duration, "failed")
            return False
        
        ctx.update_from_research(researcher_result)
        result.researcher_result = researcher_result
        stage_duration = (datetime.now() - stage_start).total_seconds() * 1000
        
        if not researcher_result.success:
            result.status = PipelineStatus.FAILED
            result.error_message = researcher_result.error
            result.error_stage = "research"
            self._record_stage(result, PipelineStatus.RESEARCHING, stage_duration, "failed")
            return False
        
        self._record_stage(result, PipelineStatus.RESEARCHING, stage_duration, "completed")
        self.log(f"Research complete: {len(ctx.mock_profile.endpoints)} endpoints discovered")
        return True

    async def _run_generation_loop(self, ctx: PipelineContext, result: PipelineResult):
        """Phases 2-4: Architecture, Build, Validation Loop"""
        ctx.iteration = 0
        
        while ctx.iteration < ctx.max_iterations:
            ctx.iteration += 1
            self.log(f"Pipeline iteration {ctx.iteration}/{ctx.max_iterations}")
            
            # 1. Architecture
            if not await self._phase_architecture(ctx, result):
                if ctx.iteration == ctx.max_iterations:
                    break
                continue
                
            # 2. Build
            if not self._phase_build(ctx, result):
                continue
                
            # 3. Validation
            if await self._phase_validation(ctx, result):
                self.log("Validation passed!")
                # Log success for observability
                self._log_retry_iteration(ctx, passed=True)
                break
            
            # Log failed iteration with detailed retry info
            self._log_retry_iteration(ctx, passed=False)
                
            # Check for fatal errors
            if ctx.qa_feedback and ctx.qa_feedback.error_code in [QAErrorCode.SYNTAX_ERROR, QAErrorCode.IMPORT_ERROR]:
                if ctx.iteration == ctx.max_iterations:
                    break
        
        result.iterations = ctx.iteration

    async def _phase_architecture(self, ctx: PipelineContext, result: PipelineResult) -> bool:
        """Phase 2: Architecture Design"""
        design_stage_start = datetime.now()
        self._update_status(PipelineStatus.DESIGNING if ctx.iteration == 1 else PipelineStatus.RETRYING)
        
        # Get QA feedback with retry metadata (includes stagnation hints)
        qa_feedback_for_architect = None
        if ctx.qa_feedback:
            qa_feedback_for_architect = ctx.get_qa_feedback_with_retry_meta()
        
        # Add timeout wrapper (60s max for architecture phase)
        try:
            architect_result = await asyncio.wait_for(
                self.architect.execute(
                    api_name=ctx.api_name,
                    description=ctx.description,
                    mock_profile=ctx.mock_profile,
                    research_data=ctx.get_research_data(),
                    category_override=ctx.category_override,
                    # Feed the previous QA outcome with retry metadata into the Architect
                    qa_feedback=qa_feedback_for_architect,
                    developer_mode=ctx.developer_mode,
                ),
                timeout=60.0
            )
        except asyncio.TimeoutError:
            if ctx.iteration == ctx.max_iterations:
                result.status = PipelineStatus.FAILED
                result.error_message = "Architecture design timed out after 60 seconds"
                result.error_stage = "architecture"
            return False
        
        ctx.update_from_architect(architect_result)
        result.architect_result = architect_result
        
        if not architect_result.success:
            if ctx.iteration == ctx.max_iterations:
                result.status = PipelineStatus.FAILED
                result.error_message = architect_result.error
                result.error_stage = "architecture"
            return False
        
        # Apply connector-specific overrides (e.g., Metabase auth/config fixes)
        self._apply_connector_overrides(ctx)
        
        # Record spec fingerprint for stagnation detection
        is_repeat = ctx.record_spec_fingerprint()
        if is_repeat:
            stagnation_count = ctx.get_stagnation_count()
            self.log(f"Stagnation detected: spec fingerprint repeated {stagnation_count} time(s)", "warning")
            
        self.log(f"Architecture complete: {ctx.spec.class_name}")
        
        # Record stage only on first success
        if ctx.iteration == 1:
            duration = (datetime.now() - design_stage_start).total_seconds() * 1000
            self._record_stage(result, PipelineStatus.DESIGNING, duration, "completed")
            
        return True

    def _phase_build(self, ctx: PipelineContext, result: PipelineResult) -> bool:
        """Phase 3: Code Generation"""
        build_start = datetime.now()
        self._update_status(PipelineStatus.BUILDING)
        
        build_result = self.builder.build(ctx.spec, include_dockerfile=True)
        
        if not build_result.is_valid:
            self.log(f"Build failed: {build_result.validation_errors}", "warning")
            # Create synthetic feedback for retry
            ctx.qa_feedback = QAFeedback(
                success=False,
                error_code=QAErrorCode.SYNTAX_ERROR,
                error_message="; ".join(build_result.validation_errors),
                suggestions=["Fix syntax errors in generated code"],
            )
            return False
            
        # Update context
        ctx.generated_code = build_result.code
        # Store temporary build artifacts in context for later use
        ctx._build_metadata = build_result.metadata
        ctx._build_requirements = build_result.requirements
        ctx._build_dockerfile = build_result.dockerfile
        
        self.log(f"Build complete: {len(build_result.code)} bytes")
        
        if ctx.iteration == 1:
            duration = (datetime.now() - build_start).total_seconds() * 1000
            self._record_stage(result, PipelineStatus.BUILDING, duration, "completed")
            
        return True

    async def _phase_validation(self, ctx: PipelineContext, result: PipelineResult) -> bool:
        """Phase 4: QA Validation"""
        validate_start = datetime.now()
        self._update_status(PipelineStatus.VALIDATING)
        
        qa_result = await self.qa.execute(
            spec=ctx.spec,
            mock_profile=ctx.mock_profile,
            documentation_result=ctx.documentation_result,
            generated_code=ctx.generated_code,
            enable_chaos=ctx.enable_chaos,
            max_iterations=1,
        )
        
        result.qa_result = qa_result
        ctx.qa_feedback = qa_result.output
        
        # Record QA feedback in history for retry tracking
        ctx.record_qa_feedback()
        
        passed = qa_result.success and ctx.qa_feedback.success
        
        # Record stage
        duration = (datetime.now() - validate_start).total_seconds() * 1000
        status = "completed" if passed else "failed"
        self._record_stage(result, PipelineStatus.VALIDATING, duration, status)
        
        if not passed:
            self.log(f"Validation failed: {ctx.qa_feedback.error_code.value}", "warning")
            
        return passed

    def _finalize_pipeline(self, ctx: PipelineContext, result: PipelineResult):
        """Create final artifacts and result"""

        # ------------------------------------------------------------------
        # Post-QA: attach QA metadata + recompute final quality tier
        # ------------------------------------------------------------------
        try:
            if ctx.spec and ctx.qa_feedback:
                # Status
                ctx.spec.status = "active" if ctx.qa_feedback.success else "draft"

                # Extract warnings + export attempt metadata for transparency
                qa_warnings: List[str] = []
                export_attempts: List[Dict[str, Any]] = []
                export_validated_with: Optional[str] = None
                export_validation_status: str = "unknown"
                export_passed_any: bool = False

                for tr in (ctx.qa_feedback.test_results or []):
                    if not isinstance(tr, dict):
                        continue
                    status = str(tr.get("status") or "").strip().lower()
                    if status in ("warning", "skipped"):
                        msg = str(tr.get("warning") or tr.get("error") or "").strip()
                        if msg:
                            qa_warnings.append(msg)

                    # Collect export attempts (including named attempts like export_smoke__contacts)
                    op = str(tr.get("operation") or "").strip().lower()
                    test_name = str(tr.get("test") or "").strip()
                    if op == "export" or "export_smoke" in test_name:
                        export_attempts.append({
                            "test": test_name,
                            "passed": bool(tr.get("passed")),
                            "status": status,
                            "error": tr.get("error"),
                            "warning": tr.get("warning"),
                            "response_sample": tr.get("response_sample"),
                        })
                        if bool(tr.get("passed")) and status not in ("warning", "skipped"):
                            export_passed_any = True
                            # Best-effort extract object name from suffix
                            if "__" in test_name and not export_validated_with:
                                export_validated_with = test_name.split("__", 1)[1]

                if export_attempts:
                    if export_passed_any:
                        export_validation_status = "validated"
                    elif any((a.get("status") == "warning") for a in export_attempts) or any((a.get("status") == "skipped") for a in export_attempts):
                        export_validation_status = "not_validated_soft"
                    else:
                        export_validation_status = "failed_hard"

                ctx.spec.qa_warnings = qa_warnings
                ctx.spec.qa_metadata = {
                    "export_validation_status": export_validation_status,
                    "export_validated_with": export_validated_with,
                    "export_attempts": export_attempts,
                    "tests_passed": ctx.qa_feedback.tests_passed,
                    "tests_failed": ctx.qa_feedback.tests_failed,
                }

                # Recompute final tier using real QA outcome (overrides architect pre-QA guess)
                calc = ConnectorQualityTierCalculator()
                auth01 = float(ctx.spec.authoritativeness_score or 0.0) / 100.0
                resource_count = len(getattr(ctx.spec, "resources", None) or [])
                has_actions = bool(getattr(ctx.spec, "curated_actions", None))
                q = calc.calculate(
                    authoritativeness_score=auth01,
                    resource_count=resource_count,
                    has_actions=has_actions,
                    qa_passed=bool(ctx.qa_feedback.success),
                    qa_details={"warnings": qa_warnings, "export_validation_status": export_validation_status},
                )
                ctx.spec.quality_tier = q.tier.value
                ctx.spec.quality_score = q.score
                # Preserve authoritativeness_score as 0-100 in spec; calculator already uses it for reasons.

                # Re-render metadata.json after QA so persisted connector metadata includes QA/tier fields.
                try:
                    ctx._build_metadata = generate_metadata(ctx.spec)
                except Exception as e2:
                    self.log(f"Failed to regenerate metadata.json after QA: {e2}", "warning")
        except Exception as e:
            self.log(f"Failed to attach QA metadata/quality tier: {e}", "warning")
        
        if ctx.qa_feedback and ctx.qa_feedback.success:
            # SUCCESS
            self._update_status(PipelineStatus.SUCCESS)
            result.status = PipelineStatus.SUCCESS
            
            result.artifacts = ConnectorArtifacts(
                spec=ctx.spec,
                code=ctx.generated_code,
                metadata_json=ctx._build_metadata,
                requirements_txt=ctx._build_requirements,
                dockerfile=ctx._build_dockerfile,
                mock_profile=ctx.mock_profile,
                validation_passed=True,
                validation_feedback=ctx.qa_feedback,
            )
            
            # NOTE: Deployment is handled downstream by DeploymentService
            # (deployment/service.py). We just prepare the artifacts here.
            
        elif ctx.spec and ctx.generated_code:
            # DRAFT (Partial Success)
            self._update_status(PipelineStatus.DRAFT)
            result.status = PipelineStatus.DRAFT
            
            result.draft = DraftConnector(
                spec=ctx.spec,
                code=ctx.generated_code,
                feedback=ctx.qa_feedback,
            )
            
            result.error_message = f"Validation failed after {ctx.iteration} iterations"
            result.error_stage = "validation"
            
            # Also save artifacts for drafts (user might want to fix manually)
            if ctx.output_dir:
                draft_dir = ctx.output_dir / "draft"
                draft_artifacts = ConnectorArtifacts(
                    spec=ctx.spec,
                    code=ctx.generated_code,
                    metadata_json=ctx._build_metadata,
                    requirements_txt=ctx._build_requirements,
                    dockerfile=ctx._build_dockerfile,
                    mock_profile=ctx.mock_profile,
                    validation_passed=False,
                    validation_feedback=ctx.qa_feedback,
                )
                # Draft artifacts saving logic would go here if needed
                
        else:
            # FAILURE
            self._update_status(PipelineStatus.FAILED)
            result.status = PipelineStatus.FAILED
            # Preserve earlier phase failures (e.g., architecture) if already set.
            if not result.error_message:
                result.error_message = ctx.qa_feedback.error_message if ctx.qa_feedback else "Unknown error"
            if not result.error_stage:
                result.error_stage = "validation"

    def _apply_connector_overrides(self, ctx: PipelineContext) -> None:
        """
        Apply connector-specific overrides to fix known issues.
        
        This is called after the Architect outputs a spec, allowing us to
        fix auth/config issues for specific connectors that the LLM gets wrong.
        """
        if not ctx.spec:
            return
        
        connector_id = (ctx.spec.name or "").lower().strip().replace("_", "-")
        
        # =====================================================================
        # METABASE OVERRIDE
        # Metabase API uses X-API-Key header (not Basic auth or Bearer).
        # Users need to provide their self-hosted instance URL.
        # =====================================================================
        if connector_id == "metabase":
            self.log("Applying Metabase connector overrides (base_url + X-API-Key auth)")
            
            # Override config_fields to require base_url and api_key
            ctx.spec.config_fields = [
                ConfigField(
                    name="base_url",
                    type=ParameterType.STRING,
                    required=True,
                    secret=False,
                    description="Metabase instance URL (e.g., https://metabase.yourcompany.com)",
                    ui_placeholder="https://metabase.example.com",
                    ui_order=1,
                    ui_help_text="Your self-hosted Metabase server URL",
                ),
                ConfigField(
                    name="api_key",
                    type=ParameterType.STRING,
                    required=True,
                    secret=True,
                    description="Metabase API key (created in Admin > Authentication > API Keys)",
                    ui_placeholder="mb_...",
                    ui_order=2,
                    ui_help_text="Generate an API key in Metabase Admin settings",
                ),
            ]
            
            # Override auth to use X-API-Key header (no prefix)
            ctx.spec.auth = AuthConfig(
                type=AuthType.API_KEY,
                header_name="X-API-Key",
                header_prefix=None,  # No prefix - just the raw key
                env_var="METABASE_API_KEY",
            )
            
            # Ensure destination is supported (for dashboard provisioning)
            ctx.spec.supports_destination = True
            
            # Set sensible default base_url (can be overridden by user)
            ctx.spec.base_url = None  # Force user to provide their own
            
            self.log("Metabase overrides applied: base_url required, X-API-Key auth, supports_destination=true")

    def _wrap_result(self, pipeline_result: PipelineResult, start_time: datetime) -> AgentResult[PipelineResult]:
        """Wrap pipeline result in AgentResult"""
        execution_time = (datetime.now() - start_time).total_seconds() * 1000
        pipeline_result.total_time_ms = execution_time
        
        self.log_step("Connector Generation Pipeline", 
                     "completed" if pipeline_result.success else "failed")
        
        return AgentResult(
            success=pipeline_result.success,
            agent_name=self.name,
            output=pipeline_result,
            metadata={
                "status": pipeline_result.status.value,
                "iterations": pipeline_result.iterations,
                "has_artifacts": pipeline_result.artifacts is not None,
                "is_draft": pipeline_result.draft is not None,
            },
            execution_time_ms=execution_time,
            retries=pipeline_result.iterations - 1 if pipeline_result.iterations > 0 else 0,
        )
    
    # =========================================================================
    # CONVENIENCE METHODS
    # =========================================================================

    async def close(self):
        """Close all agent resources"""
        await self.doc_researcher.close()
