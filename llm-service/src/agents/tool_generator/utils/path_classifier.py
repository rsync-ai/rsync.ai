"""
PathClassifier with Confidence Scoring

Classifies API endpoints as safe for resource/table discovery using confidence scores
instead of binary rejection. This reduces false positives while maintaining safety.

Hard safety rules (confidence = 0 if violated):
- Must be GET method
- Must NOT contain {path_params}

Soft penalties (reduce confidence but don't reject outright):
- Nested resources
- Action-ish keywords
- Unclear collection shape

Special cases allowed:
- /search/* and /_search when they ARE the canonical collection endpoint

VERSION: 1.0.0
"""

import re
import logging
from typing import Dict, Any, List, Optional, Tuple
from dataclasses import dataclass
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

# Try to import inflect for plural detection (soft dependency)
try:
    import inflect
    _inflect_engine = inflect.engine()
    HAS_INFLECT = True
except ImportError:
    HAS_INFLECT = False
    # Best-effort optional dependency; fall back to simple plural heuristics.


@dataclass
class PathClassification:
    """Result of path classification"""
    is_safe: bool  # True if confidence >= threshold
    confidence: float  # 0.0-1.0
    reasons: List[str]  # Human-readable reasons for the score
    penalties: Dict[str, float]  # Individual penalty values
    metadata: Dict[str, Any]  # Additional metadata for debugging


class PathClassifier:
    """
    Classifies API endpoint paths as safe for discover_schema resources.
    
    Uses confidence scoring with hard safety requirements and soft penalties
    to balance safety with coverage.
    """
    
    # Confidence threshold for acceptance
    CONFIDENCE_THRESHOLD = 0.60
    
    # Hard safety requirements (confidence forced to 0 if violated)
    ALLOWED_METHODS = {"GET"}
    
    # Strict action keywords (larger penalty)
    STRICT_ACTION_KEYWORDS = {
        "validate", "check", "verify", "confirm", "approve", "reject",
        "cancel", "submit", "process", "execute", "run", "trigger"
    }
    
    # Lenient action keywords (smaller penalty; may be canonical)
    LENIENT_ACTION_KEYWORDS = {
        "search", "query", "find", "filter", "lookup"
    }
    
    # Nested resource depth threshold
    MAX_SAFE_DEPTH = 2
    
    def __init__(self, confidence_threshold: float = CONFIDENCE_THRESHOLD):
        """
        Initialize classifier.
        
        Args:
            confidence_threshold: Minimum confidence for acceptance (default 0.60)
        """
        self.confidence_threshold = confidence_threshold
    
    def classify(
        self,
        path: str,
        method: str,
        description: str = "",
        all_paths: Optional[List[str]] = None,
    ) -> PathClassification:
        """
        Classify an API endpoint path.
        
        Args:
            path: API endpoint path (e.g., "/v1/users")
            method: HTTP method (e.g., "GET")
            description: Optional description for context
            all_paths: All available paths (for checking parameterized variants)
        
        Returns:
            PathClassification with is_safe, confidence, reasons, and metadata
        """
        path = self._normalize_path(path)
        method = method.upper().strip()
        all_paths = all_paths or []
        
        reasons = []
        penalties = {}
        metadata = {}
        
        # Start with perfect confidence
        confidence = 1.0
        
        # HARD REQUIREMENT 1: Must be GET
        if method not in self.ALLOWED_METHODS:
            confidence = 0.0
            reasons.append(f"❌ HARD FAIL: Method {method} not in {self.ALLOWED_METHODS}")
            return PathClassification(
                is_safe=False,
                confidence=0.0,
                reasons=reasons,
                penalties=penalties,
                metadata={"method": method, "path": path}
            )
        
        reasons.append(f"✓ Method is GET")
        
        # HARD REQUIREMENT 2: Must NOT have {path_params}
        if self._has_path_params(path):
            confidence = 0.0
            reasons.append(f"❌ HARD FAIL: Path contains {{path_params}}")
            return PathClassification(
                is_safe=False,
                confidence=0.0,
                reasons=reasons,
                penalties=penalties,
                metadata={"method": method, "path": path}
            )
        
        reasons.append(f"✓ No path parameters")
        
        # SOFT PENALTY 1: Nested resource depth
        depth_penalty, depth_reason = self._compute_depth_penalty(path, all_paths)
        if depth_penalty > 0:
            confidence -= depth_penalty
            penalties["nested_depth"] = depth_penalty
            reasons.append(depth_reason)
        
        # SOFT PENALTY 2: Action keywords
        action_penalty, action_reason = self._compute_action_penalty(path, description)
        if action_penalty > 0:
            confidence -= action_penalty
            penalties["action_keywords"] = action_penalty
            reasons.append(action_reason)
        
        # SOFT PENALTY 3: Unclear collection shape
        collection_penalty, collection_reason = self._compute_collection_penalty(path)
        if collection_penalty > 0:
            confidence -= collection_penalty
            penalties["unclear_collection"] = collection_penalty
            reasons.append(collection_reason)
        
        # Clamp confidence to [0, 1]
        confidence = max(0.0, min(1.0, confidence))
        
        # Determine if safe
        is_safe = confidence >= self.confidence_threshold
        
        # Summary reason
        if is_safe:
            reasons.insert(0, f"✅ SAFE (confidence={confidence:.2f} >= {self.confidence_threshold})")
        else:
            reasons.insert(0, f"⚠️  UNSAFE (confidence={confidence:.2f} < {self.confidence_threshold})")
        
        metadata = {
            "method": method,
            "path": path,
            "depth": self._get_depth(path),
        }
        
        return PathClassification(
            is_safe=is_safe,
            confidence=confidence,
            reasons=reasons,
            penalties=penalties,
            metadata=metadata,
        )

    def _normalize_path(self, path: str) -> str:
        """Normalize path for consistent processing"""
        if not path:
            return ""
        
        # Strip base URL if present
        if "://" in path:
            try:
                parsed = urlparse(path)
                path = parsed.path
            except Exception:
                pass
        
        # Ensure leading slash
        if not path.startswith("/"):
            path = "/" + path
        
        # Remove trailing slash (except for root)
        if len(path) > 1 and path.endswith("/"):
            path = path[:-1]
        
        return path
    
    def _has_path_params(self, path: str) -> bool:
        """Check if path contains {param} style parameters"""
        return "{" in path and "}" in path
    
    def _get_depth(self, path: str) -> int:
        """Get nesting depth of a path"""
        segments = [s for s in path.split("/") if s and s != ""]
        return len(segments)
    
    def _compute_depth_penalty(
        self,
        path: str,
        all_paths: List[str],
    ) -> Tuple[float, str]:
        """
        Compute penalty for nested resource depth.
        
        Penalizes paths like /organizations/{id}/deals (nested plural/plural).
        Penalty is higher if a parameterized parent exists (suggests nesting).
        """
        depth = self._get_depth(path)
        
        if depth <= self.MAX_SAFE_DEPTH:
            return 0.0, ""
        
        # Check if there's a parameterized parent version
        # e.g., /organizations/{id}/deals suggests nesting
        segments = path.split("/")
        has_parent_id_variant = False
        
        for i, seg in enumerate(segments):
            if i == 0:
                continue
            # Check if previous segment could be parameterized
            parent_path = "/".join(segments[:i]) + "/{id}" + "/" + "/".join(segments[i:])
            if parent_path in all_paths or any("{" in p and parent_path.replace("{id}", "") in p for p in all_paths):
                has_parent_id_variant = True
                break
        
        if has_parent_id_variant:
            # Stronger penalty: this is likely a nested collection requiring parent ID
            penalty = 0.5
            reason = f"⚠️  Deep nesting (depth={depth} > {self.MAX_SAFE_DEPTH}) with parent-ID pattern (-{penalty:.2f})"
        else:
            # Weaker penalty: might just be a long path
            penalty = 0.2
            reason = f"⚠️  Deep nesting (depth={depth} > {self.MAX_SAFE_DEPTH}) without clear parent-ID (-{penalty:.2f})"
        
        return penalty, reason
    
    def _compute_action_penalty(
        self,
        path: str,
        description: str,
    ) -> Tuple[float, str]:
        """
        Compute penalty for action-ish keywords.
        
        Special cases: /search/*, /_search are ALLOWED (canonical collection endpoints)
        """
        path_lower = path.lower()
        desc_lower = description.lower()
        combined = f"{path_lower} {desc_lower}"
        
        # Special case: /search/* and /_search are canonical in many APIs
        if "/search" in path_lower or "/_search" in path_lower:
            # Check if it's the actual search endpoint (not nested under something else)
            segments = [s for s in path.split("/") if s]
            if segments and segments[0].lower() in ("search", "_search"):
                # Canonical search endpoint - allow it
                return 0.0, "✓ Canonical search endpoint (allowed)"
            elif segments and segments[-1].lower() in ("search", "_search"):
                # search at the end - might be canonical
                return 0.1, "⚠️  Search keyword present but likely canonical (-0.1)"
        
        # Check strict action keywords
        for keyword in self.STRICT_ACTION_KEYWORDS:
            if keyword in combined:
                penalty = 0.4
                reason = f"⚠️  Strict action keyword '{keyword}' (-{penalty:.2f})"
                return penalty, reason
        
        # Check lenient action keywords
        for keyword in self.LENIENT_ACTION_KEYWORDS:
            if keyword in combined:
                penalty = 0.15
                reason = f"⚠️  Lenient action keyword '{keyword}' (-{penalty:.2f})"
                return penalty, reason
        
        return 0.0, ""
    
    def _compute_collection_penalty(self, path: str) -> Tuple[float, str]:
        """
        Compute penalty for unclear collection shape.
        
        Penalizes paths that don't look like plural collections.
        Uses inflect library if available for accurate plural detection.
        """
        segments = [s for s in path.split("/") if s and s not in ("v1", "v2", "v3", "api")]
        
        if not segments:
            return 0.0, ""
        
        # Get the last meaningful segment
        last_segment = segments[-1].lower()
        
        # Skip version prefixes and common non-collection terms
        skip_terms = {"api", "v1", "v2", "v3", "rest"}
        if last_segment in skip_terms:
            if len(segments) > 1:
                last_segment = segments[-2].lower()
            else:
                return 0.0, ""
        
        # Check if it's plural using inflect (if available)
        if HAS_INFLECT:
            try:
                singular = _inflect_engine.singular_noun(last_segment)
                is_plural = singular is not False
            except Exception:
                # Fallback to simple heuristic
                is_plural = last_segment.endswith('s') or last_segment.endswith('es')
        else:
            # Simple heuristic
            is_plural = last_segment.endswith('s') or last_segment.endswith('es')
        
        if is_plural:
            return 0.0, ""
        # Singular collections are common in real APIs (Petstore `/pet`,
        # GitHub `/user`, Stripe `/charge`). The penalty stays but is small
        # enough not to push an otherwise-clean GET below the safety threshold
        # on its own — only combine-with-action-or-depth penalties should
        # disqualify it.
        penalty = 0.15
        reason = f"⚠️  Endpoint isn't a plural collection '{last_segment}' (-{penalty:.2f})"
        return penalty, reason

