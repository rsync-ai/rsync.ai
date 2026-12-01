"""
ActionsToolSynthesizer

Generates curated high-value action operations for API/SaaS connectors.

Actions are explicit typed operations beyond simple list/get (which are covered by resources).
Examples: create_user, update_deal, search_contacts, send_email.

Actions provide more value than free-form endpoint calling while maintaining type safety.

VERSION: 1.0.0
"""

import re
import logging
from typing import Dict, Any, List, Optional
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class ActionCandidate:
    """A candidate action for synthesis"""
    name: str
    method: str  # POST, PUT, DELETE, etc.
    endpoint: str
    description: str
    params: List[Dict[str, Any]]  # Typed parameters
    source: str  # "context7_structured", "doc_text", "curated"
    confidence: float


@dataclass
class ActionsSynthesisResult:
    """Result of actions synthesis"""
    actions: List[Dict[str, Any]]  # Final curated action list
    candidates_total: int
    candidates_accepted: int
    reasons: List[str]


class ActionsToolSynthesizer:
    """
    Synthesizes curated actions from documentation and known patterns.
    
    Focuses on high-value operations that are commonly needed:
    - CRUD operations (create, update, delete)
    - Search/query operations
    - Bulk operations
    - Domain-specific actions (e.g., send_email for email APIs)
    """
    
    MAX_ACTIONS = 10
    
    # High-value action patterns (curated)
    CURATED_ACTIONS = {
        "create": {
            "methods": ["POST"],
            "path_patterns": [r"/create$", r"^/[a-z_]+$"],
            "params": [{"name": "data", "type": "object", "required": True}],
        },
        "update": {
            "methods": ["PUT", "PATCH"],
            "path_patterns": [r"/{id}$", r"/update"],
            "params": [
                {"name": "id", "type": "string", "required": True},
                {"name": "data", "type": "object", "required": True},
            ],
        },
        "delete": {
            "methods": ["DELETE"],
            "path_patterns": [r"/{id}$", r"/delete"],
            "params": [{"name": "id", "type": "string", "required": True}],
        },
        "search": {
            "methods": ["GET", "POST"],
            "path_patterns": [r"/search", r"/query", r"/find"],
            "params": [
                {"name": "query", "type": "string", "required": True},
                {"name": "limit", "type": "integer", "required": False},
            ],
        },
    }
    
    def __init__(self):
        """Initialize synthesizer"""
        pass
    
    def synthesize(
        self,
        doc_api_endpoints: List[Dict[str, Any]],
        doc_text: str,
        api_category_hint: Optional[str] = None,
    ) -> ActionsSynthesisResult:
        """
        Synthesize curated actions.
        
        Args:
            doc_api_endpoints: Structured endpoints from Context7
            doc_text: Full documentation text
            api_category_hint: API category hint (e.g., "crm", "email")
        
        Returns:
            ActionsSynthesisResult with curated actions
        """
        reasons = []
        candidates = []
        
        # Source 1: Context7 structured endpoints (non-GET methods)
        if doc_api_endpoints:
            c7_candidates = self._extract_from_context7(doc_api_endpoints)
            candidates.extend(c7_candidates)
            reasons.append(f"Collected {len(c7_candidates)} action candidates from Context7")
        
        # Source 2: Curated patterns (based on API category)
        curated_candidates = self._get_curated_actions(api_category_hint)
        candidates.extend(curated_candidates)
        if curated_candidates:
            reasons.append(f"Added {len(curated_candidates)} curated action patterns")
        
        reasons.append(f"Total action candidates: {len(candidates)}")
        
        # Rank and select top N
        ranked = self._rank_candidates(candidates)
        selected = ranked[:self.MAX_ACTIONS]
        
        # Convert to action dicts
        final_actions = []
        for candidate in selected:
            final_actions.append({
                "name": candidate.name,
                "method": candidate.method,
                "endpoint": candidate.endpoint,
                "description": candidate.description,
                "params": candidate.params,
                "confidence": candidate.confidence,
                "source": candidate.source,
            })
        
        reasons.append(f"Final action count: {len(final_actions)}")
        
        return ActionsSynthesisResult(
            actions=final_actions,
            candidates_total=len(candidates),
            candidates_accepted=len(selected),
            reasons=reasons,
        )
    
    def _extract_from_context7(self, endpoints: List[Dict[str, Any]]) -> List[ActionCandidate]:
        """Extract action candidates from Context7 structured endpoints"""
        candidates = []
        
        for ep in endpoints:
            if not isinstance(ep, dict):
                continue
            path = ep.get("path", "")
            method = ep.get("method", "GET").upper()
            description = ep.get("description", "")
            
            if not path or method == "GET":
                continue  # GET is handled by resources
            
            # Derive action name
            name = self._derive_action_name(path, method)
            
            # Infer params (basic heuristic)
            params = self._infer_params(path, method, ep.get("parameters", []))
            
            candidates.append(ActionCandidate(
                name=name,
                method=method,
                endpoint=path,
                description=description or f"{method} {path}",
                params=params,
                source="context7_structured",
                confidence=0.9,
            ))
        
        return candidates
    
    def _get_curated_actions(self, api_category_hint: Optional[str]) -> List[ActionCandidate]:
        """Get curated actions based on category"""
        candidates = []
        
        # Generic CRUD actions (always useful)
        for action_type, config in self.CURATED_ACTIONS.items():
            name = f"{action_type}_resource"
            endpoint = f"/{action_type}"  # Placeholder; will be refined
            
            candidates.append(ActionCandidate(
                name=name,
                method=config["methods"][0],
                endpoint=endpoint,
                description=f"{action_type.capitalize()} a resource",
                params=config["params"],
                source="curated_generic",
                confidence=0.7,
            ))
        
        # Category-specific actions (future enhancement)
        # e.g., for "email" category: send_email, schedule_email
        
        return candidates
    
    def _derive_action_name(self, path: str, method: str) -> str:
        """Derive action name from path and method"""
        # Normalize
        path_lower = path.lower().strip("/")
        segments = [s for s in path_lower.split("/") if s and s not in ("api", "v1", "v2", "v3")]
        
        # Method verb
        verb_map = {
            "POST": "create",
            "PUT": "update",
            "PATCH": "update",
            "DELETE": "delete",
        }
        verb = verb_map.get(method, "action")
        
        # Resource
        if segments:
            resource = segments[-1]
            # Remove {id} if present
            resource = re.sub(r'\{[^}]+\}', '', resource).strip('_')
            if resource:
                return f"{verb}_{resource}"
        
        return f"{verb}_resource"
    
    def _infer_params(
        self,
        path: str,
        method: str,
        context7_params: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Infer parameters for an action"""
        params = []
        
        # Path parameters
        path_param_matches = re.findall(r'\{([^}]+)\}', path)
        for param_name in path_param_matches:
            params.append({
                "name": param_name,
                "type": "string",
                "required": True,
                "description": f"Path parameter: {param_name}",
            })
        
        # Body for POST/PUT/PATCH
        if method in ("POST", "PUT", "PATCH"):
            params.append({
                "name": "data",
                "type": "object",
                "required": True,
                "description": "Request body data",
            })
        
        # Query params from Context7 (if available)
        for c7_param in context7_params:
            if c7_param.get("in") == "query":
                params.append({
                    "name": c7_param.get("name", "param"),
                    "type": c7_param.get("type", "string"),
                    "required": c7_param.get("required", False),
                    "description": c7_param.get("description", ""),
                })
        
        return params
    
    def _rank_candidates(self, candidates: List[ActionCandidate]) -> List[ActionCandidate]:
        """Rank candidates by confidence and usefulness"""
        return sorted(candidates, key=lambda c: c.confidence, reverse=True)

