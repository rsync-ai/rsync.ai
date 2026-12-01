"""
URL Validator with SSRF Protection

Provides secure URL validation for documentation fetching with:
- Tiered allowlist matching
- SSRF protection (blocks private IPs, localhost, metadata endpoints)
- DNS resolution validation
- Adaptive allowlist learning with guardrails

VERSION: 1.0.0
"""

import os
import re
import socket
import ipaddress
import logging
import fnmatch
from typing import Optional, List, Dict, Any, Tuple, Set
from dataclasses import dataclass, field
from urllib.parse import urlparse, urlunparse
from enum import Enum

import yaml

logger = logging.getLogger(__name__)


class AllowlistTier(Enum):
    """Tiers for URL allowlist matching"""
    TIER_1_TRUSTED = "tier_1_trusted"
    TIER_2_HEURISTIC = "tier_2_heuristic"
    TIER_3_CURATED = "tier_3_curated"
    LEARNED = "learned"
    BLOCKED = "blocked"
    UNKNOWN = "unknown"


class URLValidationError(Enum):
    """Specific error types for URL validation failures"""
    BLOCKED_HOST = "blocked_host"
    BLOCKED_SCHEME = "blocked_scheme"
    PRIVATE_IP = "private_ip"
    DNS_RESOLUTION_FAILED = "dns_resolution_failed"
    DNS_RESOLVED_TO_PRIVATE = "dns_resolved_to_private"
    NOT_IN_ALLOWLIST = "not_in_allowlist"
    INVALID_URL = "invalid_url"
    HTTPS_REQUIRED = "https_required"


@dataclass
class URLValidationResult:
    """Result of URL validation"""
    valid: bool
    url: str
    tier: AllowlistTier = AllowlistTier.UNKNOWN
    confidence_multiplier: float = 0.0
    error: Optional[URLValidationError] = None
    error_message: Optional[str] = None
    resolved_ip: Optional[str] = None
    matched_pattern: Optional[str] = None


@dataclass
class DocsFetchPolicy:
    """Loaded documentation fetch policy"""
    tier_1_patterns: List[str] = field(default_factory=list)
    tier_2_templates: List[str] = field(default_factory=list)
    tier_3_services: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    blocked_hosts: Set[str] = field(default_factory=set)
    blocked_schemes: Set[str] = field(default_factory=set)
    private_ip_ranges: List[str] = field(default_factory=list)
    require_https: bool = True
    allow_http_localhost_dev: bool = True
    tier_2_enabled: bool = True
    confidence_multipliers: Dict[str, float] = field(default_factory=dict)


# Module-level cache
_policy_cache: Optional[DocsFetchPolicy] = None
_policy_path: Optional[str] = None


def get_policy_path() -> str:
    """Get path to docs fetch rules YAML"""
    return os.path.join(
        os.path.dirname(os.path.dirname(__file__)),
        "config",
        "docs_fetch_rules.yaml"
    )


def load_docs_fetch_policy(force_reload: bool = False) -> DocsFetchPolicy:
    """
    Load documentation fetch policy from YAML.
    
    Args:
        force_reload: Force reload even if cached
        
    Returns:
        DocsFetchPolicy with loaded rules
    """
    global _policy_cache, _policy_path
    
    policy_path = get_policy_path()
    
    if not force_reload and _policy_cache is not None and _policy_path == policy_path:
        return _policy_cache
    
    policy = DocsFetchPolicy()
    
    try:
        if os.path.exists(policy_path):
            with open(policy_path, 'r') as f:
                config = yaml.safe_load(f) or {}
            
            # Load Tier 1 patterns
            tier_1 = config.get("allowlist", {}).get("tier_1_trusted", {})
            policy.tier_1_patterns = tier_1.get("patterns", [])
            policy.confidence_multipliers["tier_1"] = tier_1.get("confidence_multiplier", 1.0)
            
            # Load Tier 2 templates
            tier_2 = config.get("allowlist", {}).get("tier_2_heuristic", {})
            policy.tier_2_templates = tier_2.get("templates", [])
            policy.tier_2_enabled = tier_2.get("enabled", True)
            policy.confidence_multipliers["tier_2"] = tier_2.get("confidence_multiplier", 0.9)
            
            # Load Tier 3 curated fallbacks
            tier_3 = config.get("allowlist", {}).get("tier_3_curated_fallback", {})
            policy.tier_3_services = tier_3.get("services", {})
            policy.confidence_multipliers["tier_3"] = tier_3.get("confidence_multiplier", 0.85)
            
            # Load blocked rules
            blocked = config.get("blocked", {})
            policy.blocked_hosts = set(blocked.get("hosts", []))
            policy.blocked_schemes = set(blocked.get("schemes", []))
            policy.private_ip_ranges = blocked.get("private_ip_ranges", [])
            policy.require_https = blocked.get("require_https", True)
            policy.allow_http_localhost_dev = blocked.get("allow_http_for_localhost_dev", True)
            
            logger.debug(f"Loaded docs fetch policy: {len(policy.tier_1_patterns)} tier1 patterns, "
                        f"{len(policy.tier_2_templates)} tier2 templates")
        else:
            logger.warning(f"Docs fetch policy not found at {policy_path}, using defaults")
            _set_default_policy(policy)
            
    except Exception as e:
        logger.warning(f"Failed to load docs fetch policy: {e}, using defaults")
        _set_default_policy(policy)
    
    _policy_cache = policy
    _policy_path = policy_path
    return policy


def _set_default_policy(policy: DocsFetchPolicy):
    """Set default policy values for fallback"""
    policy.blocked_hosts = {
        "localhost", "127.0.0.1", "0.0.0.0", "::1",
        "metadata.google.internal", "169.254.169.254"
    }
    policy.blocked_schemes = {"file", "ftp", "gopher", "data", "javascript"}
    policy.private_ip_ranges = [
        "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
        "127.0.0.0/8", "169.254.0.0/16"
    ]
    policy.require_https = True
    policy.confidence_multipliers = {"tier_1": 1.0, "tier_2": 0.9, "tier_3": 0.85}


def is_private_ip(ip_str: str) -> bool:
    """
    Check if an IP address is private/internal.
    
    Args:
        ip_str: IP address string
        
    Returns:
        True if IP is private/internal
    """
    try:
        ip = ipaddress.ip_address(ip_str)
        return (
            ip.is_private or
            ip.is_loopback or
            ip.is_link_local or
            ip.is_reserved or
            ip.is_multicast
        )
    except ValueError:
        return False


def resolve_hostname_safe(hostname: str) -> Tuple[Optional[str], Optional[str]]:
    """
    Safely resolve hostname to IP, checking for SSRF.
    
    Args:
        hostname: Hostname to resolve
        
    Returns:
        Tuple of (ip_address, error_message)
    """
    try:
        # Get all addresses
        results = socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
        
        for family, socktype, proto, canonname, sockaddr in results:
            ip_str = sockaddr[0]
            
            # Check if resolved IP is private
            if is_private_ip(ip_str):
                return None, f"Hostname {hostname} resolved to private IP {ip_str}"
            
            # Return first valid public IP
            return ip_str, None
            
        return None, f"No valid IP addresses found for {hostname}"
        
    except socket.gaierror as e:
        return None, f"DNS resolution failed for {hostname}: {e}"
    except Exception as e:
        return None, f"Error resolving {hostname}: {e}"


def _matches_pattern(url: str, pattern: str) -> bool:
    """
    Check if URL matches an allowlist pattern.
    
    Patterns can use:
    - * for wildcard matching
    - Exact prefix matching
    
    Args:
        url: URL to check
        pattern: Pattern to match against
        
    Returns:
        True if URL matches pattern
    """
    parsed = urlparse(url)
    url_host_path = f"{parsed.netloc}{parsed.path}"
    
    # Remove scheme from pattern if present
    if "://" in pattern:
        pattern = pattern.split("://", 1)[1]
    
    # Convert pattern to regex-compatible fnmatch pattern
    if pattern.endswith("/*"):
        # Match host + any path
        pattern_base = pattern[:-2]
        return url_host_path.startswith(pattern_base) or fnmatch.fnmatch(url_host_path, pattern)
    elif "*" in pattern:
        return fnmatch.fnmatch(url_host_path, pattern)
    else:
        return url_host_path.startswith(pattern)


def _matches_tier2_template(url: str, template: str, service_name: str) -> bool:
    """
    Check if URL matches a Tier 2 heuristic template.
    
    Args:
        url: URL to check
        template: Template with {service} placeholder
        service_name: Service name to substitute
        
    Returns:
        True if URL matches expanded template
    """
    # Expand template with service name
    expanded = template.replace("{service}", service_name.lower())
    return _matches_pattern(url, expanded)


def _is_blocked_host(hostname: str, policy: DocsFetchPolicy) -> bool:
    """Check if hostname is in blocked list"""
    hostname_lower = hostname.lower()
    
    for blocked in policy.blocked_hosts:
        if blocked.startswith("*."):
            # Wildcard matching
            suffix = blocked[1:]  # Remove *
            if hostname_lower.endswith(suffix) or hostname_lower == suffix[1:]:
                return True
        elif hostname_lower == blocked.lower():
            return True
    
    return False


def validate_url(
    url: str,
    service_name: Optional[str] = None,
    skip_dns_check: bool = False,
    policy: Optional[DocsFetchPolicy] = None
) -> URLValidationResult:
    """
    Validate a URL for safe documentation fetching.
    
    Performs:
    1. URL parsing and scheme validation
    2. Blocked host checking
    3. Allowlist tier matching
    4. DNS resolution with SSRF protection
    
    Args:
        url: URL to validate
        service_name: Service name for Tier 2/3 matching
        skip_dns_check: Skip DNS resolution (for testing)
        policy: Policy to use (loads default if None)
        
    Returns:
        URLValidationResult with validation outcome
    """
    if policy is None:
        policy = load_docs_fetch_policy()
    
    # Parse URL
    try:
        parsed = urlparse(url)
    except Exception as e:
        return URLValidationResult(
            valid=False,
            url=url,
            error=URLValidationError.INVALID_URL,
            error_message=f"Failed to parse URL: {e}"
        )
    
    # Check scheme
    scheme = parsed.scheme.lower()
    if scheme in policy.blocked_schemes:
        return URLValidationResult(
            valid=False,
            url=url,
            error=URLValidationError.BLOCKED_SCHEME,
            error_message=f"Blocked scheme: {scheme}"
        )
    
    # Check HTTPS requirement
    if policy.require_https and scheme != "https":
        # Allow HTTP for localhost in dev mode
        is_dev = os.getenv("ENV", "development").lower() in ("dev", "development", "local")
        is_localhost = parsed.hostname in ("localhost", "127.0.0.1")
        
        if not (policy.allow_http_localhost_dev and is_dev and is_localhost):
            return URLValidationResult(
                valid=False,
                url=url,
                error=URLValidationError.HTTPS_REQUIRED,
                error_message="HTTPS is required for documentation fetching"
            )
    
    hostname = parsed.hostname or ""
    
    # Check blocked hosts
    if _is_blocked_host(hostname, policy):
        return URLValidationResult(
            valid=False,
            url=url,
            error=URLValidationError.BLOCKED_HOST,
            error_message=f"Blocked host: {hostname}"
        )
    
    # Check if hostname is an IP literal
    try:
        ip = ipaddress.ip_address(hostname)
        if is_private_ip(hostname):
            return URLValidationResult(
                valid=False,
                url=url,
                error=URLValidationError.PRIVATE_IP,
                error_message=f"Private IP address not allowed: {hostname}"
            )
    except ValueError:
        pass  # Not an IP literal, continue with hostname checks
    
    # Try matching against allowlist tiers
    tier = AllowlistTier.UNKNOWN
    confidence = 0.0
    matched_pattern = None
    
    # Tier 1: Trusted patterns
    for pattern in policy.tier_1_patterns:
        if _matches_pattern(url, pattern):
            tier = AllowlistTier.TIER_1_TRUSTED
            confidence = policy.confidence_multipliers.get("tier_1", 1.0)
            matched_pattern = pattern
            break
    
    # Tier 3: Curated fallbacks (check before Tier 2 for service-specific URLs)
    if tier == AllowlistTier.UNKNOWN and service_name:
        service_lower = service_name.lower().replace("-", "_").replace(" ", "_")
        # Also try common variations
        service_variants = [
            service_lower,
            service_lower.replace("_", "-"),
            service_lower.replace("_", ""),
        ]
        
        for variant in service_variants:
            if variant in policy.tier_3_services:
                service_config = policy.tier_3_services[variant]
                for tier3_url in service_config.get("urls", []):
                    if url.startswith(tier3_url) or _matches_pattern(url, tier3_url):
                        tier = AllowlistTier.TIER_3_CURATED
                        confidence = policy.confidence_multipliers.get("tier_3", 0.85)
                        matched_pattern = tier3_url
                        break
                if tier != AllowlistTier.UNKNOWN:
                    break
    
    # Tier 2: Heuristic templates
    if tier == AllowlistTier.UNKNOWN and service_name and policy.tier_2_enabled:
        for template in policy.tier_2_templates:
            if _matches_tier2_template(url, template, service_name):
                tier = AllowlistTier.TIER_2_HEURISTIC
                confidence = policy.confidence_multipliers.get("tier_2", 0.9)
                matched_pattern = template.replace("{service}", service_name.lower())
                break
    
    # If not in any allowlist, reject
    if tier == AllowlistTier.UNKNOWN:
        return URLValidationResult(
            valid=False,
            url=url,
            tier=AllowlistTier.UNKNOWN,
            error=URLValidationError.NOT_IN_ALLOWLIST,
            error_message=f"URL not in allowlist for service: {service_name or 'unknown'}"
        )
    
    # DNS resolution check (for production safety)
    resolved_ip = None
    if not skip_dns_check:
        ip, error = resolve_hostname_safe(hostname)
        if error:
            return URLValidationResult(
                valid=False,
                url=url,
                tier=tier,
                error=URLValidationError.DNS_RESOLVED_TO_PRIVATE if "private" in error.lower() 
                      else URLValidationError.DNS_RESOLUTION_FAILED,
                error_message=error
            )
        resolved_ip = ip
    
    return URLValidationResult(
        valid=True,
        url=url,
        tier=tier,
        confidence_multiplier=confidence,
        resolved_ip=resolved_ip,
        matched_pattern=matched_pattern
    )


def generate_candidate_urls(
    service_name: str,
    policy: Optional[DocsFetchPolicy] = None
) -> List[Tuple[str, AllowlistTier]]:
    """
    Generate candidate documentation URLs for a service.
    
    Uses Tier 2 templates and Tier 3 curated URLs.
    
    Args:
        service_name: Name of the service
        policy: Policy to use (loads default if None)
        
    Returns:
        List of (url, tier) tuples ordered by confidence
    """
    if policy is None:
        policy = load_docs_fetch_policy()
    
    candidates = []
    service_lower = service_name.lower().replace("_", "-")
    
    # Tier 3 curated URLs first (most specific)
    service_variants = [
        service_lower,
        service_lower.replace("-", "_"),
        service_name.lower(),
    ]
    
    for variant in service_variants:
        if variant in policy.tier_3_services:
            for url in policy.tier_3_services[variant].get("urls", []):
                candidates.append((url, AllowlistTier.TIER_3_CURATED))
    
    # Tier 2 heuristic templates
    if policy.tier_2_enabled:
        for template in policy.tier_2_templates:
            url = template.replace("{service}", service_lower)
            candidates.append((url, AllowlistTier.TIER_2_HEURISTIC))
    
    return candidates


def get_tier_confidence(tier: AllowlistTier) -> float:
    """Get confidence multiplier for a tier"""
    policy = load_docs_fetch_policy()
    
    if tier == AllowlistTier.TIER_1_TRUSTED:
        return policy.confidence_multipliers.get("tier_1", 1.0)
    elif tier == AllowlistTier.TIER_2_HEURISTIC:
        return policy.confidence_multipliers.get("tier_2", 0.9)
    elif tier == AllowlistTier.TIER_3_CURATED:
        return policy.confidence_multipliers.get("tier_3", 0.85)
    elif tier == AllowlistTier.LEARNED:
        return 0.8
    else:
        return 0.0
