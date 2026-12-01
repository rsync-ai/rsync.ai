"""
Pipeline Context

Defines the shared state context that flows through the connector generation pipeline.
This replaces loose dictionary passing with a strictly typed data structure.

VERSION: 1.1.0 - Added stagnation tracking for retry loop convergence
"""

import hashlib
import json
from dataclasses import dataclass, field
from typing import Dict, Any, Optional, List
from pathlib import Path

from ..schemas.spec import ConnectorSpec, ConnectorCategory
from ..schemas.mock import MockProfile
from .qa import QAFeedback, DraftConnector
from .doc_researcher import DocumentationResult
from .base import AgentResult

@dataclass
class PipelineContext:
    """
    Shared context for the connector generation pipeline.
    Holds all state, intermediate results, and configuration.
    """
    # Input Configuration
    api_name: str
    description: str = ""
    docs_url: Optional[str] = None
    docs_text: Optional[str] = None
    use_context7: bool = True
    library_id: Optional[str] = None  # Context7 library ID
    category_override: Optional[ConnectorCategory] = None
    api_category_hint: Optional[str] = None  # Category hint (crm, ecommerce, etc.)
    developer_mode: bool = False
    enable_chaos: bool = True
    output_dir: Optional[Path] = None
    
    # Pipeline State
    iteration: int = 0
    max_iterations: int = 3
    status: str = "pending"
    
    # Intermediate Artifacts
    documentation_result: Optional[DocumentationResult] = None
    research_result: Optional[AgentResult] = None
    architect_result: Optional[AgentResult] = None
    qa_result: Optional[AgentResult] = None
    
    # Core Data
    mock_profile: Optional[MockProfile] = None
    spec: Optional[ConnectorSpec] = None
    generated_code: Optional[str] = None
    qa_feedback: Optional[QAFeedback] = None
    
    # Signals & Inference
    capability_signals: Dict[str, Any] = field(default_factory=dict)
    auth_signals: Dict[str, Any] = field(default_factory=dict)
    
    # Outputs
    artifacts: Any = None  # ConnectorArtifacts
    draft: Optional[DraftConnector] = None
    deployment_info: Optional[Dict[str, Any]] = None
    
    # Errors
    error_message: str = ""
    error_stage: str = ""
    
    # NEW: Stagnation tracking for retry loop convergence
    # Tracks previous QA feedback to help detect when Architect keeps generating same spec
    qa_feedback_history: List[Dict[str, Any]] = field(default_factory=list)
    # Tracks spec fingerprints (hashes) to detect repeated specs
    spec_fingerprints: List[str] = field(default_factory=list)
    
    def get_research_data(self) -> Dict[str, Any]:
        """
        Get data required for research/architect phase.
        Backwards compatibility for agents expecting a dict.
        """
        data = {
            "documentation": self.documentation_result.documentation if self.documentation_result else "",
            "source": self.documentation_result.source if self.documentation_result else "unknown",
            "capability_signals": self.capability_signals,
            "auth_signals": self.auth_signals,
        }

        # Optional user-provided category hint (used for fallbacks when docs are weak)
        if getattr(self, "api_category_hint", None):
            data["api_category_hint"] = self.api_category_hint

        # Context7 structured outputs (when available). These are treated as "ground truth"
        # for fail-closed capability validation; they may be empty when Context7 is unavailable
        # or when structuring fails.
        if self.documentation_result:
            data["doc_api_endpoints"] = self.documentation_result.api_endpoints or []
            data["doc_auth_info"] = self.documentation_result.auth_info or None
            data["doc_rate_limits"] = (self.documentation_result.metadata or {}).get("rate_limits") or {}
        
        # CRITICAL FIX (Jan 2026): Propagate real API base_url from ResearcherAgent metadata so Architect can use it.
        # This prevents generated connectors from defaulting to localhost:9999 (mock server) for spec.base_url.
        if self.research_result and self.research_result.metadata:
            data["metadata"] = self.research_result.metadata
        
        if self.qa_feedback:
            data["feedback"] = self.qa_feedback.to_dict()
            
        return data
    
    def update_from_doc_research(self, result: DocumentationResult):
        """Update context from documentation research result"""
        self.documentation_result = result
        if result.success:
            self.capability_signals = result.capability_signals
            self.auth_signals = result.auth_signals
            
    def update_from_research(self, result: AgentResult):
        """Update context from API research result"""
        self.research_result = result
        if result.success and result.output:
            self.mock_profile = result.output
            
    def update_from_architect(self, result: AgentResult):
        """Update context from architect result"""
        self.architect_result = result
        if result.success and result.output:
            self.spec = result.output
    
    # =========================================================================
    # STAGNATION DETECTION
    # =========================================================================
    
    def compute_spec_fingerprint(self) -> str:
        """
        Compute a stable hash of the current spec for stagnation detection.
        
        Only includes fields that matter for QA validation:
        - auth config (type, header_name, header_prefix)
        - config_fields (names and required flags)
        - resources (names and endpoints)
        - python_dependencies
        """
        if not self.spec:
            return ""
        
        try:
            # Extract key fields that affect QA outcome
            spec_dict = {
                "auth": {
                    "type": getattr(getattr(self.spec, "auth", None), "type", None),
                    "header_name": getattr(getattr(self.spec, "auth", None), "header_name", ""),
                    "header_prefix": getattr(getattr(self.spec, "auth", None), "header_prefix", ""),
                },
                "config_fields": sorted([
                    {"name": cf.name, "required": cf.required}
                    for cf in (self.spec.config_fields or [])
                ], key=lambda x: x["name"]),
                "resources": sorted([
                    {"name": r.name, "endpoint": r.endpoint}
                    for r in (self.spec.resources or [])
                ], key=lambda x: x["name"]),
                "python_dependencies": sorted(self.spec.python_dependencies or []),
            }
            
            # Create stable JSON string and hash it
            json_str = json.dumps(spec_dict, sort_keys=True, default=str)
            return hashlib.sha256(json_str.encode()).hexdigest()[:16]
        except Exception:
            return ""
    
    def record_spec_fingerprint(self) -> bool:
        """
        Record current spec fingerprint and return True if it's a repeat (stagnation).
        """
        fingerprint = self.compute_spec_fingerprint()
        if not fingerprint:
            return False
        
        is_repeat = fingerprint in self.spec_fingerprints
        self.spec_fingerprints.append(fingerprint)
        return is_repeat
    
    def get_stagnation_count(self) -> int:
        """
        Get how many times the current spec fingerprint has appeared.
        """
        fingerprint = self.compute_spec_fingerprint()
        if not fingerprint:
            return 0
        return self.spec_fingerprints.count(fingerprint)
    
    def record_qa_feedback(self):
        """
        Record current QA feedback in history for tracking.
        """
        if self.qa_feedback:
            self.qa_feedback_history.append(self.qa_feedback.to_dict())
    
    def get_qa_feedback_with_retry_meta(self) -> Dict[str, Any]:
        """
        Get QA feedback dict enriched with retry metadata for Architect.
        
        Includes stagnation detection hints if the spec hasn't changed.
        """
        if not self.qa_feedback:
            return {}
        
        feedback_dict = self.qa_feedback.to_dict()
        
        # Add retry metadata
        stagnation_count = self.get_stagnation_count()
        feedback_dict["retry_meta"] = {
            "iteration": self.iteration,
            "max_iterations": self.max_iterations,
            "stagnation_detected": stagnation_count > 1,
            "repeated_count": stagnation_count,
            "previous_error_codes": [
                fb.get("error_code") for fb in self.qa_feedback_history[-3:]
            ],
        }
        
        return feedback_dict

