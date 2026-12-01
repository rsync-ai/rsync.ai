"""
Utility modules for connector generation

Includes:
- Auth inference with multi-auth support
- URL validation with SSRF protection
- HTML extraction and quality scoring
- OpenAPI discovery
- Fetch management with rate limiting and caching
- Documentation fetching with parallel source racing
- Telemetry and feedback loops
"""

from .capability_inferrer import (
    InferredCapabilities,
    infer_capabilities,
    load_capability_rules,
)

from .auth_inferrer import (
    InferredAuth,
    AuthConfig,
    AuthSource,
    infer_auth_type,
    infer_auth_with_multi_source,
    build_auth_from_openapi_schemes,
    extract_auth_signals,
    load_auth_rules,
    get_auth_override,
    get_category_auth_default,
    mark_needs_review,
)

from .url_validator import (
    URLValidationResult,
    AllowlistTier,
    URLValidationError,
    validate_url,
    generate_candidate_urls,
    load_docs_fetch_policy,
    get_tier_confidence,
)

from .html_extractor import (
    ExtractionResult,
    extract_content,
    extract_and_score,
    score_documentation_quality,
    meets_quality_threshold,
)

from .openapi_discovery import (
    OpenAPIDiscoveryResult,
    OpenAPIEndpoint,
    SecurityScheme,
    AuthSchemeType,
    DiscoveryStage,
    discover_openapi_spec,
    parse_openapi_spec,
    parse_security_schemes,
    security_scheme_to_auth_type,
)

from .fetch_manager import (
    FetchResult,
    FetchStatus,
    CacheTier,
    FetchManager,
    get_fetch_manager,
    fetch_url,
)

from .docs_fetcher import (
    DocsResearchResult,
    SourceResult,
    DocSource,
    DocsResearcher,
    research_documentation,
)

from .docs_telemetry import (
    DocsRunMetrics,
    ServiceStats,
    DocsTelemetry,
    get_telemetry,
    log_docs_run,
)

__all__ = [
    # Capability inference
    'InferredCapabilities',
    'infer_capabilities',
    'load_capability_rules',
    
    # Auth inference
    'InferredAuth',
    'AuthConfig',
    'AuthSource',
    'infer_auth_type',
    'infer_auth_with_multi_source',
    'build_auth_from_openapi_schemes',
    'extract_auth_signals',
    'load_auth_rules',
    'get_auth_override',
    'get_category_auth_default',
    'mark_needs_review',
    
    # URL validation
    'URLValidationResult',
    'AllowlistTier',
    'URLValidationError',
    'validate_url',
    'generate_candidate_urls',
    'load_docs_fetch_policy',
    'get_tier_confidence',
    
    # HTML extraction
    'ExtractionResult',
    'extract_content',
    'extract_and_score',
    'score_documentation_quality',
    'meets_quality_threshold',
    
    # OpenAPI discovery
    'OpenAPIDiscoveryResult',
    'OpenAPIEndpoint',
    'SecurityScheme',
    'AuthSchemeType',
    'DiscoveryStage',
    'discover_openapi_spec',
    'parse_openapi_spec',
    'parse_security_schemes',
    'security_scheme_to_auth_type',
    
    # Fetch management
    'FetchResult',
    'FetchStatus',
    'CacheTier',
    'FetchManager',
    'get_fetch_manager',
    'fetch_url',
    
    # Docs fetching
    'DocsResearchResult',
    'SourceResult',
    'DocSource',
    'DocsResearcher',
    'research_documentation',
    
    # Telemetry
    'DocsRunMetrics',
    'ServiceStats',
    'DocsTelemetry',
    'get_telemetry',
    'log_docs_run',
]

