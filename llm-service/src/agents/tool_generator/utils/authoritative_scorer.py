"""
AuthoritativeScorer

Scores Context7 documentation quality/completeness to determine validation strictness.

High score (>=0.8): Fail-closed validation (strict endpoint subset matching)
Medium score (0.5-0.8): Hybrid (warnings + conservative filtering)
Low score (<0.5): Fallback-safe (use curated defaults)

VERSION: 1.0.0
"""

import os
import logging
import yaml
from typing import Dict, Any, List, Optional
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass
class AuthoritativenessScore:
    """Result of authoritativeness scoring"""
    score: float  # 0.0-1.0
    tier: str  # "authoritative", "partial", "weak"
    signals: Dict[str, Any]  # Individual signal values for debugging
    reasons: List[str]  # Human-readable reasons for the score


class AuthoritativeScorer:
    """
    Scores Context7 documentation authoritativeness for validation strictness control.
    
    Uses configurable thresholds and weighted signals to compute a 0-1 score.
    """
    
    def __init__(self, config_path: Optional[str] = None):
        """
        Initialize scorer with config.
        
        Args:
            config_path: Path to authoritativeness_config.yaml (optional)
        """
        self.config = self._load_config(config_path)
        self.default_thresholds = self.config.get("default_thresholds", {})
        self.category_overrides = self.config.get("category_overrides", {})
        self.scoring_weights = self.config.get("scoring_weights", {})
    
    def _load_config(self, config_path: Optional[str] = None) -> Dict[str, Any]:
        """Load configuration from YAML"""
        if not config_path:
            # Default to config/authoritativeness_config.yaml relative to this file
            config_dir = Path(__file__).parent.parent / "config"
            config_path = str(config_dir / "authoritativeness_config.yaml")
        
        if not os.path.exists(config_path):
            logger.warning(f"Config file not found: {config_path}, using defaults")
            return self._default_config()
        
        try:
            with open(config_path, 'r') as f:
                return yaml.safe_load(f) or {}
        except Exception as e:
            logger.error(f"Failed to load config: {e}, using defaults")
            return self._default_config()
    
    def _default_config(self) -> Dict[str, Any]:
        """Fallback default configuration"""
        return {
            "default_thresholds": {
                "authoritative_threshold": 0.8,
                "partial_threshold": 0.5,
                "min_endpoints_for_authority": 10,
                "min_doc_length_for_authority": 1000,
            },
            "scoring_weights": {
                "has_structured_endpoints": 0.4,
                "has_auth_info": 0.15,
                "has_rate_limits": 0.05,
                "doc_length_adequate": 0.2,
                "doc_source_authoritative": 0.1,
                "endpoints_have_methods": 0.05,
                "endpoints_have_parameters": 0.05,
            }
        }
    
    def get_thresholds(self, category: Optional[str] = None) -> Dict[str, Any]:
        """Get thresholds for a category (with overrides)"""
        thresholds = self.default_thresholds.copy()
        
        if category and category in self.category_overrides:
            thresholds.update(self.category_overrides[category])
        
        return thresholds
    
    def score(
        self,
        doc_api_endpoints: List[Dict[str, Any]],
        doc_auth_info: Optional[Dict[str, Any]],
        doc_length: int,
        doc_source: str = "unknown",
        doc_metadata: Optional[Dict[str, Any]] = None,
        category: Optional[str] = None,
    ) -> AuthoritativenessScore:
        """
        Compute authoritativeness score for Context7 documentation.
        
        Args:
            doc_api_endpoints: Structured endpoints from Context7
            doc_auth_info: Auth information from Context7
            doc_length: Length of documentation text
            doc_source: Source of documentation (e.g., "context7", "web")
            doc_metadata: Additional metadata (rate_limits, etc.)
            category: Connector category for threshold selection
        
        Returns:
            AuthoritativenessScore with score, tier, signals, and reasons
        """
        thresholds = self.get_thresholds(category)
        doc_metadata = doc_metadata or {}
        
        signals = {}
        reasons = []
        
        # Signal 1: Has structured endpoints
        num_endpoints = len(doc_api_endpoints or [])
        min_endpoints = thresholds.get("min_endpoints_for_authority", 10)
        has_endpoints = num_endpoints >= min_endpoints
        signals["has_structured_endpoints"] = 1.0 if has_endpoints else min(num_endpoints / min_endpoints, 0.9)
        
        if has_endpoints:
            reasons.append(f"✓ Sufficient structured endpoints ({num_endpoints} >= {min_endpoints})")
        else:
            reasons.append(f"⚠ Insufficient endpoints ({num_endpoints} < {min_endpoints})")
        
        # Signal 2: Has auth info
        auth_type = (doc_auth_info or {}).get("type") if doc_auth_info else None
        has_auth = bool(auth_type) and auth_type not in {"unknown", "none"}
        signals["has_auth_info"] = 1.0 if has_auth else 0.0
        
        if has_auth:
            reasons.append(f"✓ Auth type documented ({auth_type})")
        else:
            reasons.append("⚠ No auth documentation")
        
        # Signal 3: Has rate limits
        has_rate_limits = bool(doc_metadata.get("rate_limits"))
        signals["has_rate_limits"] = 1.0 if has_rate_limits else 0.0
        
        if has_rate_limits:
            reasons.append("✓ Rate limits documented")
        
        # Signal 4: Documentation length adequate
        min_doc_length = thresholds.get("min_doc_length_for_authority", 1000)
        doc_length_adequate = doc_length >= min_doc_length
        signals["doc_length_adequate"] = 1.0 if doc_length_adequate else min(doc_length / min_doc_length, 0.9)
        
        if doc_length_adequate:
            reasons.append(f"✓ Adequate documentation length ({doc_length} >= {min_doc_length} chars)")
        else:
            reasons.append(f"⚠ Short documentation ({doc_length} < {min_doc_length} chars)")
        
        # Signal 5: Documentation source authoritative
        authoritative_sources = ["context7", "docs.", "developers.", "api.", "developer."]
        is_authoritative_source = any(src in doc_source.lower() for src in authoritative_sources)
        signals["doc_source_authoritative"] = 1.0 if is_authoritative_source else 0.5
        
        if is_authoritative_source:
            reasons.append(f"✓ Authoritative source ({doc_source})")
        
        # Signal 6: Endpoints have methods
        endpoints_with_methods = sum(1 for ep in (doc_api_endpoints or []) if ep.get("method"))
        if num_endpoints > 0:
            method_ratio = endpoints_with_methods / num_endpoints
            signals["endpoints_have_methods"] = method_ratio
            if method_ratio >= 0.9:
                reasons.append(f"✓ Endpoints have methods ({int(method_ratio * 100)}%)")
        else:
            signals["endpoints_have_methods"] = 0.0
        
        # Signal 7: Endpoints have parameters
        endpoints_with_params = sum(1 for ep in (doc_api_endpoints or []) if ep.get("parameters"))
        if num_endpoints > 0:
            param_ratio = endpoints_with_params / num_endpoints
            signals["endpoints_have_parameters"] = param_ratio
            if param_ratio >= 0.5:
                reasons.append(f"✓ Endpoints have parameters ({int(param_ratio * 100)}%)")
        else:
            signals["endpoints_have_parameters"] = 0.0
        
        # Compute weighted score
        score = 0.0
        for signal_name, signal_value in signals.items():
            weight = self.scoring_weights.get(signal_name, 0.0)
            score += weight * signal_value
        
        # Clamp to [0, 1]
        score = max(0.0, min(1.0, score))
        
        # Determine tier
        authoritative_threshold = thresholds.get("authoritative_threshold", 0.8)
        partial_threshold = thresholds.get("partial_threshold", 0.5)
        
        if score >= authoritative_threshold:
            tier = "authoritative"
            reasons.insert(0, f"🟢 AUTHORITATIVE (score={score:.2f} >= {authoritative_threshold})")
        elif score >= partial_threshold:
            tier = "partial"
            reasons.insert(0, f"🟡 PARTIAL (score={score:.2f} in [{partial_threshold}, {authoritative_threshold}))")
        else:
            tier = "weak"
            reasons.insert(0, f"🔴 WEAK (score={score:.2f} < {partial_threshold})")
        
        return AuthoritativenessScore(
            score=score,
            tier=tier,
            signals=signals,
            reasons=reasons,
        )

