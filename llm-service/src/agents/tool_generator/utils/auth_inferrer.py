"""
Auth Inferrer Module

Automatically infers authentication type from documentation using a layered approach:
1. Connector-specific overrides (highest priority)
2. OpenAPI security schemes (if discovered)
3. Documentation analysis (requires ≥2 keyword matches for strong signals)
4. Category defaults (fallback)
5. OAuth registry check (sets oauth_provider when connector is known to support OAuth)

Supports multi-auth APIs with primary auth + alternatives.

VERSION: 2.0.0
"""

import os
import re
import sys
import yaml
import logging
from typing import Dict, Any, List, Optional, Union
from dataclasses import dataclass, field
from enum import Enum

logger = logging.getLogger(__name__)


class AuthSource(Enum):
    """Source of auth inference"""
    OVERRIDE = "override"
    OPENAPI_SPEC = "openapi_spec"
    DOCUMENTATION = "documentation"
    CATEGORY_DEFAULT = "category_default"
    FALLBACK = "fallback"
    LLM_CONSENSUS = "llm_consensus"

# Path to auth rules YAML
AUTH_RULES_PATH = os.path.join(
    os.path.dirname(os.path.dirname(__file__)),
    "config",
    "auth_rules.yaml"
)

# Path to shared OAuth registry
# This is the source of truth for OAuth-capable connectors
# Try multiple fallback paths for different execution contexts
def _get_oauth_registry_path() -> str:
    """Get path to oauth_registry.py, handling different execution contexts."""
    # Path 1: Relative from this file (in Docker/dev)
    current_dir = os.path.dirname(__file__)
    candidate_paths = [
        # From llm-service/src/agents/tool_generator/utils -> repo-root/shared/mcp-connectors/oauth
        # (utils -> tool_generator -> agents -> src -> llm-service -> repo-root = 5 levels up).
        # Relative to __file__ so it resolves from ANY cwd; the image (/app, no llm-service
        # level) is handled by the absolute /app candidate below.
        os.path.join(current_dir, "..", "..", "..", "..", "..", "shared", "mcp-connectors", "oauth", "oauth_registry.py"),
        # From /app/src/agents/tool_generator/utils -> /app/shared/mcp-connectors/oauth
        "/app/shared/mcp-connectors/oauth/oauth_registry.py",
        # Absolute workspace path (user may be in workspace root)
        os.path.join(os.getcwd(), "shared", "mcp-connectors", "oauth", "oauth_registry.py"),
    ]
    
    for path in candidate_paths:
        normalized = os.path.normpath(path)
        if os.path.exists(normalized):
            return normalized
    
    logger.warning(f"Could not find oauth_registry.py in any of: {candidate_paths}")
    return candidate_paths[0]  # Return first candidate as fallback

OAUTH_REGISTRY_PATH = _get_oauth_registry_path()

def _load_oauth_registry() -> Dict[str, Dict[str, Any]]:
    """
    Load OAuth providers from oauth_registry.py.
    
    This is the source of truth for which connectors support OAuth.
    Returns the OAUTH_PROVIDERS dict.
    """
    try:
        if not os.path.exists(OAUTH_REGISTRY_PATH):
            logger.warning(f"OAuth registry not found at {OAUTH_REGISTRY_PATH}")
            return {}
        
        # Add parent to sys.path to import oauth_registry
        oauth_dir = os.path.dirname(OAUTH_REGISTRY_PATH)
        if oauth_dir not in sys.path:
            sys.path.insert(0, oauth_dir)
        
        # Import the module
        import oauth_registry
        
        # Return the OAUTH_PROVIDERS dict
        providers = getattr(oauth_registry, 'OAUTH_PROVIDERS', {})
        logger.debug(f"Loaded {len(providers)} OAuth providers from registry")
        return providers
    except Exception as e:
        logger.warning(f"Failed to load OAuth registry: {e}")
        return {}


# Protocol/format tokens that appear in generated connector names but are not
# part of a provider's identity (e.g. "github-rest" -> "github",
# "linear-graphql" -> "linear"). Stripped before matching the OAuth registry.
_PROVIDER_NAME_SUFFIXES = {"rest", "api", "graphql", "gql"}


def _normalize_provider_name(name: str) -> str:
    """Lowercase, drop separators, and strip trailing protocol/format tokens.

    Makes name->provider matching robust across the repo's naming conventions:
    "Pipedrive", "pipedrive", "github-rest", and "Zoho CRM" all normalize to a
    form comparable with the registry keys ("pipedrive", "github", "zoho-crm").
    """
    parts = [p for p in re.split(r"[^a-z0-9]+", (name or "").lower()) if p]
    while len(parts) > 1 and parts[-1] in _PROVIDER_NAME_SUFFIXES:
        parts.pop()
    return "".join(parts)


def registered_oauth_provider(api_name: str) -> Optional[str]:
    """Return the EXACT oauth_registry key matching ``api_name``, else ``None``.

    The single gate for generic OAuth provider linkage: a generated connector
    only advertises an OAuth Connect flow when its name resolves to a provider
    that ACTUALLY exists in ``OAUTH_PROVIDERS`` — so the connector never emits a
    provider id that would 400 at ``/v1/oauth/authorize`` (the "pipedrive gap"
    fix, generalized). Matching is separator/case-insensitive and ignores
    protocol suffixes, but the returned value is always the verbatim registry key
    (which equals the providers.json key the connection modal binds to).
    """
    target = _normalize_provider_name(api_name)
    if not target:
        return None
    for key in _load_oauth_registry().keys():
        if _normalize_provider_name(key) == target:
            return key
    return None


@dataclass
class AuthConfig:
    """Configuration for a single auth method"""
    auth_type: str = "bearer"  # "basic", "bearer", "api_key", "oauth2", "none"
    
    # For BASIC auth
    username_env: Optional[str] = None
    password_env: Optional[str] = None
    
    # For BEARER/API_KEY auth
    env_var: Optional[str] = None
    header_name: str = "Authorization"
    header_prefix: str = "Bearer"
    
    # For custom header formats (e.g., Zoho's "Zoho-oauthtoken {token}")
    header_template: Optional[str] = None
    
    # For OAUTH2 auth
    oauth_provider: Optional[str] = None
    oauth_scopes: Optional[List[str]] = None
    oauth_flows: Optional[Dict[str, Any]] = None
    
    # For API key in query param
    query_param: Optional[str] = None
    
    # Metadata
    api_surface: Optional[str] = None  # e.g., "tracking_api", "config_api"
    notes: Optional[str] = None
    
    def to_dict(self) -> Dict[str, Any]:
        result = {
            "auth_type": self.auth_type,
            "header_name": self.header_name,
            "header_prefix": self.header_prefix,
        }
        if self.username_env:
            result["username_env"] = self.username_env
        if self.password_env:
            result["password_env"] = self.password_env
        if self.env_var:
            result["env_var"] = self.env_var
        if self.header_template:
            result["header_template"] = self.header_template
        if self.oauth_provider:
            result["oauth_provider"] = self.oauth_provider
        if self.oauth_scopes:
            result["oauth_scopes"] = self.oauth_scopes
        if self.oauth_flows:
            result["oauth_flows"] = self.oauth_flows
        if self.query_param:
            result["query_param"] = self.query_param
        if self.api_surface:
            result["api_surface"] = self.api_surface
        if self.notes:
            result["notes"] = self.notes
        return result


@dataclass
class InferredAuth:
    """
    Result of authentication type inference.
    
    Supports multi-auth APIs with primary auth + alternatives.
    """
    auth_type: str = "bearer"  # "basic", "bearer", "api_key", "oauth2", "none"
    
    # For BASIC auth
    username_env: Optional[str] = None
    password_env: Optional[str] = None
    
    # For BEARER/API_KEY auth
    env_var: Optional[str] = None
    header_name: str = "Authorization"
    header_prefix: str = "Bearer"
    
    # For custom header formats (e.g., Zoho's "Zoho-oauthtoken {token}")
    header_template: Optional[str] = None
    
    # For OAUTH2 auth
    oauth_provider: Optional[str] = None
    oauth_scopes: Optional[List[str]] = None
    oauth_flows: Optional[Dict[str, Any]] = None
    
    # For API key in query param
    query_param: Optional[str] = None
    
    # Multi-auth support: alternative auth methods
    alternatives: List[AuthConfig] = field(default_factory=list)
    
    # Inference metadata
    confidence: float = 0.5  # 0-1
    evidence: List[str] = field(default_factory=list)  # Reasoning
    source: str = "category_default"  # "override", "openapi_spec", "documentation", "category_default", "llm_consensus"
    
    # Review flags
    needs_review: bool = False  # True if inference is uncertain
    review_reason: Optional[str] = None
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "auth_type": self.auth_type,
            "username_env": self.username_env,
            "password_env": self.password_env,
            "env_var": self.env_var,
            "header_name": self.header_name,
            "header_prefix": self.header_prefix,
            "header_template": self.header_template,
            "oauth_provider": self.oauth_provider,
            "oauth_scopes": self.oauth_scopes,
            "oauth_flows": self.oauth_flows,
            "query_param": self.query_param,
            "alternatives": [alt.to_dict() for alt in self.alternatives],
            "confidence": self.confidence,
            "evidence": self.evidence,
            "source": self.source,
            "needs_review": self.needs_review,
            "review_reason": self.review_reason,
        }


# Cache for auth rules
_auth_rules_cache: Optional[Dict[str, Any]] = None


def load_auth_rules() -> Dict[str, Any]:
    """Load auth rules from YAML file"""
    global _auth_rules_cache
    
    if _auth_rules_cache is not None:
        return _auth_rules_cache
    
    try:
        with open(AUTH_RULES_PATH, 'r') as f:
            _auth_rules_cache = yaml.safe_load(f) or {}
            logger.debug(f"Loaded auth rules from {AUTH_RULES_PATH}")
            return _auth_rules_cache
    except Exception as e:
        logger.warning(f"Failed to load auth rules: {e}")
        return {}


def infer_auth_type(
    connector_name: str,
    category: str,
    documentation: str = None,
    doc_source: str = "unknown",  # "context7", "llm_knowledge", "none"
    auth_signals: Dict[str, Any] = None,
) -> InferredAuth:
    """
    Infer authentication type using a layered approach.
    
    Args:
        connector_name: Name of the connector (e.g., "mysql", "stripe", "hubspot")
        category: Connector category (e.g., "relational_db", "api_saas")
        documentation: Raw documentation text (optional)
        doc_source: Source of documentation ("context7", "llm_knowledge", "none")
        auth_signals: Pre-extracted auth signals from documentation
        
    Returns:
        InferredAuth with auth_type and related configuration
    """
    rules = load_auth_rules()
    evidence = []
    
    # Normalize names
    connector_name_lower = connector_name.lower().replace("-", "_").replace(" ", "_")
    connector_name_normalized = connector_name_lower.replace("_", "-")  # For registry lookup
    category_lower = category.lower().replace("-", "_")

    # Thresholds (used both for choosing primary auth type and detecting optional OAuth support)
    thresholds = rules.get("inference_thresholds", {})
    min_matches = thresholds.get("minimum_matches", 2)

    # ==========================================================================
    # STEP 0: Check OAuth registry (source of truth for OAuth-capable connectors)
    # ==========================================================================
    oauth_registry = _load_oauth_registry()
    oauth_provider_from_registry = None
    
    if connector_name_normalized in oauth_registry:
        oauth_provider_from_registry = connector_name_normalized
        evidence.append(f"OAuth registry: '{connector_name_normalized}' found - OAuth is supported")
        logger.info(f"Connector '{connector_name_normalized}' found in OAuth registry - will expose oauth_provider")
    
    def _infer_optional_oauth_provider() -> Optional[str]:
        """
        Detect whether OAuth is supported (even if not the PRIMARY auth type).

        IMPORTANT:
        In this codebase, OAuth *flows* are driven by the shared oauth registry
        (`shared/mcp-connectors/oauth/oauth_registry.py`). If a connector is not
        present there, we should not surface an "OAuth (optional)" UI affordance,
        because it will inevitably show "provider not configured" and confuse users.
        """
        return oauth_provider_from_registry

    optional_oauth_provider = _infer_optional_oauth_provider()
    
    # ==========================================================================
    # 1. Check connector-specific overrides (highest priority)
    # ==========================================================================
    connector_overrides = rules.get("connector_overrides", {})
    if connector_name_lower in connector_overrides:
        override = connector_overrides[connector_name_lower]
        evidence.append(f"Using connector override for '{connector_name_lower}'")
        if override.get("reason"):
            evidence.append(f"Reason: {override['reason']}")
        
        logger.info(f"Auth inference using override for {connector_name_lower}: {override.get('type')}")
        
        result = _build_auth_from_override(connector_name_lower, override, evidence)
        # Even if override chooses bearer/api_key/basic, expose optional OAuth when docs indicate it.
        if optional_oauth_provider and not result.oauth_provider:
            result.oauth_provider = optional_oauth_provider
            result.evidence.append(
                f"OAuth appears supported in docs; exposing oauth_provider='{optional_oauth_provider}' for UI/optional OAuth"
            )
        return result
    
    # ==========================================================================
    # 2. Analyze documentation (if available with strong signals)
    # ==========================================================================
    confidence_map = thresholds.get("confidence", {})
    # Documentation confidence by source. We treat official docs and OpenAPI as higher-signal than
    # generic web/LLM knowledge, but still below explicit overrides.
    doc_confidence = {
        "context7": confidence_map.get("documentation_context7", 0.9),
        "official_docs": confidence_map.get("documentation_official_docs", 0.85),
        "web": confidence_map.get("documentation_web", 0.8),
        "openapi": confidence_map.get("documentation_openapi", 0.95),
        "openapi_spec": confidence_map.get("documentation_openapi", 0.95),
        "openapi_specification": confidence_map.get("documentation_openapi", 0.95),
        "llm_knowledge": confidence_map.get("documentation_llm", 0.7),
        "none": 0.0,
        "unknown": 0.5,
    }.get(doc_source, 0.5)
    
    doc_auth = None
    if auth_signals or documentation:
        doc_auth = _analyze_documentation_for_auth(
            connector_name=connector_name_lower,
            documentation=documentation,
            auth_signals=auth_signals,
            rules=rules,
            min_matches=min_matches,
        )
        
        if doc_auth and doc_auth.get("type"):
            evidence.append(f"Documentation analysis (source: {doc_source})")
            evidence.extend(doc_auth.get("evidence", []))
            
            # Only use doc-based inference if we have strong signals
            if doc_auth.get("match_count", 0) >= min_matches:
                logger.info(
                    f"Auth inference from documentation for {connector_name_lower}: "
                    f"{doc_auth['type']} (matches: {doc_auth['match_count']})"
                )

                result = _build_auth_from_doc_analysis(
                    connector_name_lower,
                    category_lower,
                    doc_auth,
                    doc_confidence,
                    evidence,
                    rules,
                )
                if optional_oauth_provider and not result.oauth_provider:
                    result.oauth_provider = optional_oauth_provider
                    result.evidence.append(
                        f"OAuth appears supported in docs; exposing oauth_provider='{optional_oauth_provider}' for UI/optional OAuth"
                    )
                return result
            else:
                evidence.append(
                    f"Insufficient doc signals ({doc_auth.get('match_count', 0)} < {min_matches}), using category default"
                )
    
    # ==========================================================================
    # 3. Apply category defaults (fallback)
    # ==========================================================================
    category_defaults = rules.get("category_defaults", {}).get(category_lower, {})
    
    if not category_defaults:
        # Ultimate fallback - bearer token
        evidence.append(f"No category default for '{category_lower}', using bearer token fallback")
        result = InferredAuth(
            auth_type="bearer",
            env_var=f"{connector_name_lower.upper()}_API_KEY",
            header_name="Authorization",
            header_prefix="Bearer",
            confidence=0.3,
            evidence=evidence,
            source="fallback",
        )
        if optional_oauth_provider and not result.oauth_provider:
            result.oauth_provider = optional_oauth_provider
            result.evidence.append(
                f"OAuth appears supported in docs; exposing oauth_provider='{optional_oauth_provider}' for UI/optional OAuth"
            )
        return result
    
    evidence.append(f"Using category default for '{category_lower}'")
    if category_defaults.get("description"):
        evidence.append(f"Reason: {category_defaults['description']}")
    
    logger.info(f"Auth inference using category default for {connector_name_lower}: {category_defaults.get('type')}")
    
    result = _build_auth_from_category_default(
        connector_name_lower,
        category_defaults,
        evidence,
        confidence_map.get("category_default", 0.5),
    )
    if optional_oauth_provider and not result.oauth_provider:
        result.oauth_provider = optional_oauth_provider
        result.evidence.append(
            f"OAuth appears supported in docs; exposing oauth_provider='{optional_oauth_provider}' for UI/optional OAuth"
        )
    return result


def _build_auth_from_override(
    connector_name: str,
    override: Dict[str, Any],
    evidence: List[str],
) -> InferredAuth:
    """Build InferredAuth from connector-specific override"""
    auth_type = override.get("type", "bearer")
    
    result = InferredAuth(
        auth_type=auth_type,
        confidence=1.0,
        evidence=evidence,
        source="override",
    )
    
    if auth_type == "basic":
        result.username_env = override.get("username_env", f"{connector_name.upper()}_USER")
        result.password_env = override.get("password_env", f"{connector_name.upper()}_PASSWORD")
    elif auth_type in ("bearer", "api_key"):
        result.env_var = override.get("env_var", f"{connector_name.upper()}_API_KEY")
        result.header_name = override.get("header_name", "Authorization")
        result.header_prefix = override.get("header_prefix", "Bearer" if auth_type == "bearer" else "")
    elif auth_type == "oauth2":
        result.oauth_provider = override.get("oauth_provider")
        result.oauth_scopes = override.get("oauth_scopes")
    
    return result


def _build_auth_from_doc_analysis(
    connector_name: str,
    category: str,
    doc_auth: Dict[str, Any],
    doc_confidence: float,
    evidence: List[str],
    rules: Dict[str, Any],
) -> InferredAuth:
    """Build InferredAuth from documentation analysis"""
    auth_type = doc_auth.get("type", "bearer")
    
    # Calculate confidence with boost for extra matches
    thresholds = rules.get("inference_thresholds", {})
    min_matches = thresholds.get("minimum_matches", 2)
    boost_per_match = thresholds.get("confidence_boost_per_match", 0.05)
    extra_matches = max(0, doc_auth.get("match_count", 0) - min_matches)
    final_confidence = min(1.0, doc_confidence + (extra_matches * boost_per_match))
    
    result = InferredAuth(
        auth_type=auth_type,
        confidence=final_confidence,
        evidence=evidence,
        source="documentation",
    )
    
    if auth_type == "basic":
        result.username_env = f"{connector_name.upper()}_USER"
        result.password_env = f"{connector_name.upper()}_PASSWORD"
    elif auth_type in ("bearer", "api_key"):
        result.env_var = f"{connector_name.upper()}_API_KEY"
        result.header_name = "Authorization"
        result.header_prefix = "Bearer" if auth_type == "bearer" else ""
    elif auth_type == "oauth2":
        result.oauth_provider = connector_name
    
    return result


def _build_auth_from_category_default(
    connector_name: str,
    category_defaults: Dict[str, Any],
    evidence: List[str],
    confidence: float,
) -> InferredAuth:
    """Build InferredAuth from category defaults"""
    auth_type = category_defaults.get("type", "bearer")
    
    result = InferredAuth(
        auth_type=auth_type,
        confidence=confidence,
        evidence=evidence,
        source="category_default",
    )
    
    if auth_type == "basic":
        username_suffix = category_defaults.get("username_env_suffix", "USER")
        password_suffix = category_defaults.get("password_env_suffix", "PASSWORD")
        result.username_env = f"{connector_name.upper()}_{username_suffix}"
        result.password_env = f"{connector_name.upper()}_{password_suffix}"
    elif auth_type in ("bearer", "api_key"):
        env_suffix = category_defaults.get("env_var_suffix", "API_KEY")
        result.env_var = f"{connector_name.upper()}_{env_suffix}"
        result.header_name = category_defaults.get("header_name", "Authorization")
        result.header_prefix = category_defaults.get("header_prefix", "Bearer" if auth_type == "bearer" else "")
    elif auth_type == "oauth2":
        result.oauth_provider = connector_name
    
    return result


def _analyze_documentation_for_auth(
    connector_name: str,
    documentation: str = None,
    auth_signals: Dict[str, Any] = None,
    rules: Dict[str, Any] = None,
    min_matches: int = 2,
) -> Optional[Dict[str, Any]]:
    """
    Analyze documentation for authentication signals.
    
    Returns the auth type with the most keyword matches,
    only if it meets the minimum threshold.
    """
    # Use pre-extracted signals if available
    if auth_signals:
        basic_count = auth_signals.get("basic_count", 0)
        bearer_count = auth_signals.get("bearer_count", 0)
        oauth_count = auth_signals.get("oauth_count", 0)
        
        return _determine_auth_type_from_counts(
            basic_count=basic_count,
            bearer_count=bearer_count,
            oauth_count=oauth_count,
            basic_matches=auth_signals.get("basic_matches", []),
            bearer_matches=auth_signals.get("bearer_matches", []),
            oauth_matches=auth_signals.get("oauth_matches", []),
            min_matches=min_matches,
        )
    
    # Extract from raw documentation
    if not documentation:
        return None
    
    doc_lower = documentation.lower()
    auth_inference = rules.get("auth_inference", {})
    
    basic_indicators = auth_inference.get("basic_indicators", [])
    bearer_indicators = auth_inference.get("bearer_indicators", [])
    oauth_indicators = auth_inference.get("oauth_indicators", [])
    
    basic_matches = [ind for ind in basic_indicators if ind in doc_lower]
    bearer_matches = [ind for ind in bearer_indicators if ind in doc_lower]
    oauth_matches = [ind for ind in oauth_indicators if ind in doc_lower]
    
    return _determine_auth_type_from_counts(
        basic_count=len(basic_matches),
        bearer_count=len(bearer_matches),
        oauth_count=len(oauth_matches),
        basic_matches=basic_matches,
        bearer_matches=bearer_matches,
        oauth_matches=oauth_matches,
        min_matches=min_matches,
    )


def _determine_auth_type_from_counts(
    basic_count: int,
    bearer_count: int,
    oauth_count: int,
    basic_matches: List[str],
    bearer_matches: List[str],
    oauth_matches: List[str],
    min_matches: int,
) -> Dict[str, Any]:
    """Determine auth type from keyword counts"""
    
    # Find the type with most matches
    counts = {
        "basic": basic_count,
        "bearer": bearer_count,
        "oauth2": oauth_count,
    }
    
    matches_dict = {
        "basic": basic_matches,
        "bearer": bearer_matches,
        "oauth2": oauth_matches,
    }
    
    # Get max count and corresponding type
    max_count = max(counts.values())
    
    if max_count < min_matches:
        # No strong signal - return None to trigger category default
        return {
            "type": None,
            "match_count": max_count,
            "evidence": [
                f"Basic matches ({basic_count}): {basic_matches[:3]}",
                f"Bearer matches ({bearer_count}): {bearer_matches[:3]}",
                f"OAuth matches ({oauth_count}): {oauth_matches[:3]}",
            ]
        }
    
    # Find winner (in case of tie, prefer: oauth2 > bearer > basic for APIs)
    winner = None
    for auth_type in ["oauth2", "bearer", "basic"]:
        if counts[auth_type] == max_count:
            winner = auth_type
            break
    
    return {
        "type": winner,
        "match_count": max_count,
        "matches": matches_dict.get(winner, []),
        "evidence": [
            f"Detected auth type: {winner} ({max_count} keyword matches)",
            f"Keywords found: {matches_dict.get(winner, [])[:5]}",
        ]
    }


def extract_auth_signals(documentation: str, rules: Dict[str, Any] = None) -> Dict[str, Any]:
    """
    Extract auth signals from documentation.
    
    This function is designed to be called by DocResearcherAgent
    to pre-extract auth signals before passing to the Architect.
    
    Args:
        documentation: Raw documentation text
        rules: Optional pre-loaded auth rules
        
    Returns:
        Dictionary with auth signal counts and matches
    """
    if not documentation:
        return {
            "basic_count": 0,
            "bearer_count": 0,
            "oauth_count": 0,
            "basic_matches": [],
            "bearer_matches": [],
            "oauth_matches": [],
        }
    
    if rules is None:
        rules = load_auth_rules()
    
    doc_lower = documentation.lower()
    auth_inference = rules.get("auth_inference", {})
    
    basic_indicators = auth_inference.get("basic_indicators", [])
    bearer_indicators = auth_inference.get("bearer_indicators", [])
    oauth_indicators = auth_inference.get("oauth_indicators", [])
    
    basic_matches = [ind for ind in basic_indicators if ind in doc_lower]
    bearer_matches = [ind for ind in bearer_indicators if ind in doc_lower]
    oauth_matches = [ind for ind in oauth_indicators if ind in doc_lower]
    
    # Best-effort regex extraction of OAuth2 endpoint URLs straight from the docs.
    # These paths are distinctive enough to match reliably and give the architect a
    # deterministic fallback when the LLM doesn't surface them. Scopes are left to the
    # LLM (too varied to regex). See ArchitectAgent._build_auth_config for the overlay.
    import re as _re
    _URL_RE = r"https?://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%{}-]+"

    def _find_oauth_url(needles):
        for _m in _re.finditer(_URL_RE, documentation):
            # Strip any example query/fragment so we store the bare endpoint
            # (the platform appends client_id/redirect_uri/scope at request time).
            _u = _m.group(0).split("?", 1)[0].split("#", 1)[0].rstrip(".,);\"'")
            _ul = _u.lower()
            if any(_n in _ul for _n in needles):
                return _u
        return None

    authorize_url = _find_oauth_url(
        ("/oauth/authorize", "/oauth2/authorize", "/authorize", "/authorization")
    )
    token_url = _find_oauth_url(
        ("/oauth/token", "/oauth2/token", "/oauth/access_token", "/login/oauth/access_token")
    )

    return {
        "basic_count": len(basic_matches),
        "bearer_count": len(bearer_matches),
        "oauth_count": len(oauth_matches),
        "basic_matches": basic_matches,
        "bearer_matches": bearer_matches,
        "oauth_matches": oauth_matches,
        "authorize_url": authorize_url,
        "token_url": token_url,
    }


def get_auth_override(connector_name: str) -> Optional[Dict[str, Any]]:
    """Get explicit auth override for a specific connector"""
    rules = load_auth_rules()
    connector_lower = connector_name.lower().replace("-", "_").replace(" ", "_")
    return rules.get("connector_overrides", {}).get(connector_lower)


def get_category_auth_default(category: str) -> Optional[Dict[str, Any]]:
    """Get default auth configuration for a category"""
    rules = load_auth_rules()
    category_lower = category.lower().replace("-", "_")
    return rules.get("category_defaults", {}).get(category_lower)


def build_auth_from_openapi_schemes(
    connector_name: str,
    security_schemes: List[Dict[str, Any]],
) -> Optional[InferredAuth]:
    """
    Build InferredAuth from OpenAPI security schemes.
    
    Supports multi-auth by setting primary + alternatives.
    
    Args:
        connector_name: Connector name for env var generation
        security_schemes: List of parsed security schemes from OpenAPI
        
    Returns:
        InferredAuth or None if no schemes
    """
    if not security_schemes:
        return None
    
    connector_upper = connector_name.upper().replace("-", "_")
    primary = None
    alternatives = []
    evidence = ["Auth inferred from OpenAPI security schemes"]
    
    for scheme in security_schemes:
        scheme_type = scheme.get("type", "unknown")
        
        auth_config = None
        
        if scheme_type == "apiKey":
            api_key_in = scheme.get("api_key_in", "header")
            api_key_name = scheme.get("api_key_name", "X-API-Key")
            
            if api_key_in == "header":
                auth_config = AuthConfig(
                    auth_type="api_key",
                    env_var=f"{connector_upper}_API_KEY",
                    header_name=api_key_name,
                    header_prefix="",
                    notes=f"API key in header: {api_key_name}",
                )
            elif api_key_in == "query":
                auth_config = AuthConfig(
                    auth_type="api_key_query",
                    env_var=f"{connector_upper}_API_KEY",
                    query_param=api_key_name,
                    notes=f"API key in query: {api_key_name}",
                )
            evidence.append(f"OpenAPI: apiKey in {api_key_in} ({api_key_name})")
        
        elif scheme_type == "http_basic":
            auth_config = AuthConfig(
                auth_type="basic",
                username_env=f"{connector_upper}_USER",
                password_env=f"{connector_upper}_PASSWORD",
                notes="HTTP Basic authentication",
            )
            evidence.append("OpenAPI: HTTP Basic auth")
        
        elif scheme_type == "http_bearer":
            bearer_format = scheme.get("bearer_format", "")
            auth_config = AuthConfig(
                auth_type="bearer",
                env_var=f"{connector_upper}_TOKEN",
                header_name="Authorization",
                header_prefix="Bearer",
                notes=f"Bearer token{' (' + bearer_format + ')' if bearer_format else ''}",
            )
            evidence.append(f"OpenAPI: HTTP Bearer{' (' + bearer_format + ')' if bearer_format else ''}")
        
        elif scheme_type == "oauth2":
            oauth_flows = scheme.get("oauth2_flows", {})
            auth_config = AuthConfig(
                auth_type="oauth2",
                oauth_provider=connector_name.lower().replace("_", "-"),
                oauth_flows=oauth_flows,
                notes="OAuth 2.0 authentication",
            )
            flow_types = list(oauth_flows.keys())
            evidence.append(f"OpenAPI: OAuth2 ({', '.join(flow_types)})")
        
        elif scheme_type == "openIdConnect":
            discovery_url = scheme.get("openid_connect_url")
            auth_config = AuthConfig(
                auth_type="oauth2",
                oauth_provider=connector_name.lower().replace("_", "-"),
                notes=f"OpenID Connect (discovery: {discovery_url})",
            )
            evidence.append(f"OpenAPI: OpenID Connect")
        
        if auth_config:
            if primary is None:
                primary = auth_config
            else:
                alternatives.append(auth_config)
    
    if not primary:
        return None
    
    # Build InferredAuth with primary + alternatives
    result = InferredAuth(
        auth_type=primary.auth_type,
        username_env=primary.username_env,
        password_env=primary.password_env,
        env_var=primary.env_var,
        header_name=primary.header_name,
        header_prefix=primary.header_prefix,
        header_template=primary.header_template,
        oauth_provider=primary.oauth_provider,
        oauth_scopes=primary.oauth_scopes,
        oauth_flows=primary.oauth_flows,
        query_param=primary.query_param,
        alternatives=alternatives,
        confidence=0.95,  # High confidence from OpenAPI
        evidence=evidence,
        source="openapi_spec",
    )
    
    if alternatives:
        result.evidence.append(f"Multiple auth methods available: {len(alternatives) + 1} options")
    
    return result


def infer_auth_with_multi_source(
    connector_name: str,
    category: str,
    documentation: Optional[str] = None,
    doc_source: str = "unknown",
    auth_signals: Optional[Dict[str, Any]] = None,
    openapi_security_schemes: Optional[List[Dict[str, Any]]] = None,
) -> InferredAuth:
    """
    Enhanced auth inference with OpenAPI support and multi-auth detection.
    
    Priority:
    1. Connector-specific overrides (highest)
    2. OpenAPI security schemes (if available)
    3. Documentation analysis
    4. Category defaults (fallback)
    
    Args:
        connector_name: Connector name
        category: Connector category
        documentation: Raw documentation text
        doc_source: Source of documentation
        auth_signals: Pre-extracted auth signals
        openapi_security_schemes: Security schemes from OpenAPI spec
        
    Returns:
        InferredAuth with potential alternatives
    """
    rules = load_auth_rules()
    connector_name_lower = connector_name.lower().replace("-", "_").replace(" ", "_")
    connector_name_normalized = connector_name_lower.replace("_", "-")
    
    # Check for override first
    connector_overrides = rules.get("connector_overrides", {})
    if connector_name_lower in connector_overrides:
        override = connector_overrides[connector_name_lower]
        result = _build_auth_from_override(connector_name_lower, override, [])
        
        # Check for alternatives in override
        if "alternatives" in override:
            for alt in override["alternatives"]:
                alt_config = AuthConfig(
                    auth_type=alt.get("type", "bearer"),
                    env_var=alt.get("env_var"),
                    header_name=alt.get("header_name", "Authorization"),
                    header_prefix=alt.get("header_prefix", ""),
                    oauth_provider=alt.get("oauth_provider"),
                    api_surface=alt.get("api_surface"),
                    notes=alt.get("notes"),
                )
                result.alternatives.append(alt_config)
        
        return result
    
    # Try OpenAPI security schemes
    if openapi_security_schemes:
        openapi_auth = build_auth_from_openapi_schemes(
            connector_name_lower,
            openapi_security_schemes,
        )
        if openapi_auth:
            # Check OAuth registry
            oauth_registry = _load_oauth_registry()
            if connector_name_normalized in oauth_registry and not openapi_auth.oauth_provider:
                openapi_auth.oauth_provider = connector_name_normalized
                openapi_auth.evidence.append(f"OAuth registry: '{connector_name_normalized}' found")
            return openapi_auth
    
    # Fall back to standard inference
    return infer_auth_type(
        connector_name=connector_name,
        category=category,
        documentation=documentation,
        doc_source=doc_source,
        auth_signals=auth_signals,
    )


def mark_needs_review(
    auth: InferredAuth,
    reason: str,
) -> InferredAuth:
    """
    Mark auth inference as needing manual review.
    
    Args:
        auth: InferredAuth to mark
        reason: Reason for review
        
    Returns:
        Updated InferredAuth
    """
    auth.needs_review = True
    auth.review_reason = reason
    auth.evidence.append(f"NEEDS_REVIEW: {reason}")
    return auth

