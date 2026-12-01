"""
VersionSelector

Groups API endpoints by version and selects the best version set for connector generation.

Prioritizes:
1. Latest version with most safe endpoints
2. Non-beta/non-alpha versions
3. Best documentation coverage

VERSION: 1.0.0
"""

import re
import logging
from typing import Dict, Any, List, Optional, Tuple
from dataclasses import dataclass
from collections import defaultdict

logger = logging.getLogger(__name__)


@dataclass
class VersionGroup:
    """A group of endpoints for a specific API version"""
    version: str  # e.g., "v1", "v2", "2023-10"
    endpoints: List[Dict[str, Any]]
    is_beta: bool
    is_alpha: bool
    safe_endpoint_count: int
    total_endpoint_count: int
    
    @property
    def score(self) -> float:
        """Compute a score for ranking (higher is better)"""
        score = self.safe_endpoint_count
        
        # Penalty for beta/alpha
        if self.is_beta:
            score *= 0.7
        if self.is_alpha:
            score *= 0.5
        
        return score


@dataclass
class VersionSelection:
    """Result of version selection"""
    selected_version: str
    selected_endpoints: List[Dict[str, Any]]
    all_groups: List[VersionGroup]
    reasons: List[str]


class VersionSelector:
    """
    Selects the best API version to use for connector generation.
    
    Groups endpoints by detected version, then picks the version with
    best coverage and stability.
    """
    
    # Version patterns to detect
    VERSION_PATTERNS = [
        r"/v(\d+)",  # /v1, /v2
        r"/v(\d+\.\d+)",  # /v1.0, /v2.1
        r"/(\d{4}-\d{2})",  # /2023-10 (date-based versioning)
        r"/api/v(\d+)",  # /api/v1
        r"/api/(\d+)",  # /api/1
    ]
    
    def __init__(self):
        """Initialize version selector"""
        self.version_regex = [re.compile(pattern, re.IGNORECASE) for pattern in self.VERSION_PATTERNS]
    
    def select_version(
        self,
        endpoints: List[Dict[str, Any]],
        safe_paths: Optional[List[str]] = None,
    ) -> VersionSelection:
        """
        Select the best API version from a list of endpoints.
        
        Args:
            endpoints: List of endpoint dicts with 'path' key
            safe_paths: Optional list of paths that passed safety classification
        
        Returns:
            VersionSelection with chosen version and endpoints
        """
        safe_paths_set = set(safe_paths or [])
        
        # Group endpoints by version
        version_groups = self._group_by_version(endpoints, safe_paths_set)
        
        if not version_groups:
            # No versioning detected - return all endpoints as a single group
            return VersionSelection(
                selected_version="unversioned",
                selected_endpoints=endpoints,
                all_groups=[],
                reasons=["No API versioning detected; using all endpoints"],
            )
        
        # Rank groups
        ranked_groups = sorted(version_groups, key=lambda g: g.score, reverse=True)
        
        # Select best group
        best_group = ranked_groups[0]
        
        reasons = []
        reasons.append(f"Selected version: {best_group.version}")
        reasons.append(f"  Safe endpoints: {best_group.safe_endpoint_count}/{best_group.total_endpoint_count}")
        reasons.append(f"  Score: {best_group.score:.1f}")
        
        if best_group.is_beta:
            reasons.append(f"  ⚠️  Beta version (score penalized)")
        if best_group.is_alpha:
            reasons.append(f"  ⚠️  Alpha version (score penalized)")
        
        # Show runner-ups
        if len(ranked_groups) > 1:
            reasons.append(f"Runner-ups:")
            for group in ranked_groups[1:3]:  # Show top 2 alternatives
                reasons.append(
                    f"  - {group.version}: {group.safe_endpoint_count} safe endpoints (score={group.score:.1f})"
                )
        
        return VersionSelection(
            selected_version=best_group.version,
            selected_endpoints=best_group.endpoints,
            all_groups=ranked_groups,
            reasons=reasons,
        )
    
    def _group_by_version(
        self,
        endpoints: List[Dict[str, Any]],
        safe_paths: set,
    ) -> List[VersionGroup]:
        """Group endpoints by detected version"""
        version_map: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        
        for ep in endpoints:
            path = ep.get("path", "")
            version = self._extract_version(path)
            
            if version:
                version_map[version].append(ep)
        
        # Build VersionGroup objects
        groups = []
        for version, version_endpoints in version_map.items():
            safe_count = sum(1 for ep in version_endpoints if ep.get("path") in safe_paths)
            
            is_beta = "beta" in version.lower()
            is_alpha = "alpha" in version.lower()
            
            groups.append(VersionGroup(
                version=version,
                endpoints=version_endpoints,
                is_beta=is_beta,
                is_alpha=is_alpha,
                safe_endpoint_count=safe_count,
                total_endpoint_count=len(version_endpoints),
            ))
        
        return groups
    
    def _extract_version(self, path: str) -> Optional[str]:
        """Extract version from path"""
        path_lower = path.lower()
        
        for pattern in self.version_regex:
            match = pattern.search(path_lower)
            if match:
                version_num = match.group(1)
                # Normalize to vX format
                if "/" + version_num in path_lower:
                    return version_num
                return f"v{version_num}"
        
        return None

