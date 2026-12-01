"""
Documentation Fetcher with Parallel Source Racing

Orchestrates documentation fetching from multiple sources:
- OpenAPI discovery
- Official docs (allowlisted)
- Context7

Features:
- Parallel "race" between sources
- Quality + confidence gates
- Best result selection
- Fallback to LLM knowledge

VERSION: 1.0.0
"""

import os
import asyncio
import logging
from typing import Dict, Any, Optional, List, Tuple
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

from .url_validator import validate_url, generate_candidate_urls, AllowlistTier, get_tier_confidence
from .html_extractor import extract_and_score, meets_quality_threshold, ExtractionResult
from .openapi_discovery import (
    discover_openapi_spec,
    OpenAPIDiscoveryResult,
    security_scheme_to_auth_type,
)
from .fetch_manager import fetch_url, FetchResult, CacheTier, FetchStatus

logger = logging.getLogger(__name__)


class DocSource(Enum):
    """Documentation source types"""
    USER_PROVIDED = "user_provided"
    OVERRIDE = "override"
    OPENAPI = "openapi"
    OFFICIAL_DOCS = "official_docs"
    CONTEXT7 = "context7"
    LLM_KNOWLEDGE = "llm_knowledge"
    NONE = "none"


@dataclass
class SourceResult:
    """Result from a single documentation source"""
    success: bool
    source: DocSource
    documentation: str = ""
    quality_score: float = 0.0
    confidence: float = 0.0
    url: Optional[str] = None
    openapi_result: Optional[OpenAPIDiscoveryResult] = None
    extraction_result: Optional[ExtractionResult] = None
    auth_info: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    fetch_time_ms: float = 0.0
    # The page's full length when the fetch kept only its first part
    # (FetchResult.truncated_from); None for a whole page.
    truncated_from: Optional[int] = None
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "success": self.success,
            "source": self.source.value,
            "documentation_length": len(self.documentation),
            "quality_score": self.quality_score,
            "confidence": self.confidence,
            "url": self.url,
            "has_openapi": self.openapi_result is not None,
            "auth_info": self.auth_info,
            "error": self.error,
            "fetch_time_ms": self.fetch_time_ms,
            "truncated_from": self.truncated_from,
        }
    
    @property
    def combined_score(self) -> float:
        """Combined score for ranking results"""
        return self.quality_score * self.confidence


@dataclass
class DocsResearchResult:
    """Result from docs research pipeline"""
    success: bool
    source: DocSource
    documentation: str = ""
    quality_score: float = 0.0
    confidence: float = 0.0
    sources_tried: List[DocSource] = field(default_factory=list)
    source_results: Dict[str, SourceResult] = field(default_factory=dict)
    openapi_result: Optional[OpenAPIDiscoveryResult] = None
    auth_info: Optional[Dict[str, Any]] = None
    needs_llm_extraction: bool = False
    error: Optional[str] = None
    total_time_ms: float = 0.0
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "success": self.success,
            "source": self.source.value,
            "documentation_length": len(self.documentation),
            "quality_score": self.quality_score,
            "confidence": self.confidence,
            "sources_tried": [s.value for s in self.sources_tried],
            "has_openapi": self.openapi_result is not None,
            "auth_info": self.auth_info,
            "needs_llm_extraction": self.needs_llm_extraction,
            "error": self.error,
            "total_time_ms": self.total_time_ms,
        }


class DocsResearcher:
    """
    Documentation researcher with parallel source racing.
    
    Pipeline:
    1. Check for curated override
    2. Race: OpenAPI discovery, official docs, Context7
    3. Select best result meeting quality + confidence gates
    4. Fall back to LLM knowledge if needed
    """
    
    def __init__(
        self,
        quality_threshold: float = 0.5,
        confidence_threshold: float = 0.7,
        context7_url: Optional[str] = None,
    ):
        self.quality_threshold = quality_threshold
        self.confidence_threshold = confidence_threshold
        self.context7_url = context7_url or os.getenv(
            "CONTEXT7_MCP_URL",
            "http://context7-mcp:8080"
        )
    
    async def research(
        self,
        service_name: str,
        category: str = "api_saas",
        base_url: Optional[str] = None,
        metadata_spec_url: Optional[str] = None,
        user_docs: Optional[str] = None,
    ) -> DocsResearchResult:
        """
        Research documentation for a service.
        
        Args:
            service_name: Service name
            category: Connector category
            base_url: Base API URL if known
            metadata_spec_url: Explicit OpenAPI spec URL
            user_docs: User-provided documentation
            
        Returns:
            DocsResearchResult with best documentation
        """
        start_time = datetime.now()
        sources_tried = []
        source_results = {}
        
        # Priority 1: User-provided docs
        if user_docs and len(user_docs.strip()) > 100:
            extraction = extract_and_score(user_docs, max_length=500000)
            if extraction.success and meets_quality_threshold(extraction):
                result = SourceResult(
                    success=True,
                    source=DocSource.USER_PROVIDED,
                    documentation=user_docs,
                    quality_score=extraction.quality_score,
                    confidence=1.0,
                    extraction_result=extraction,
                )
                sources_tried.append(DocSource.USER_PROVIDED)
                source_results["user_provided"] = result
                
                return DocsResearchResult(
                    success=True,
                    source=DocSource.USER_PROVIDED,
                    documentation=user_docs,
                    quality_score=extraction.quality_score,
                    confidence=1.0,
                    sources_tried=sources_tried,
                    source_results=source_results,
                    needs_llm_extraction=True,  # Still need to extract auth
                    total_time_ms=self._elapsed_ms(start_time),
                )
        
        # Priority 2-4: Race between OpenAPI, official docs, Context7
        race_tasks = [
            self._fetch_openapi(service_name, base_url, metadata_spec_url),
            self._fetch_official_docs(service_name, base_url),
            self._fetch_context7(service_name),
        ]
        
        # Run all in parallel
        race_results = await asyncio.gather(*race_tasks, return_exceptions=True)
        
        # Collect results
        for result in race_results:
            if isinstance(result, SourceResult):
                sources_tried.append(result.source)
                source_results[result.source.value] = result
        
        # Select best result meeting thresholds
        valid_results = [
            r for r in source_results.values()
            if r.success and r.quality_score >= self.quality_threshold
        ]
        
        if valid_results:
            # Sort by combined score
            valid_results.sort(key=lambda r: r.combined_score, reverse=True)
            best = valid_results[0]
            
            return DocsResearchResult(
                success=True,
                source=best.source,
                documentation=best.documentation,
                quality_score=best.quality_score,
                confidence=best.confidence,
                sources_tried=sources_tried,
                source_results=source_results,
                openapi_result=best.openapi_result,
                auth_info=best.auth_info,
                needs_llm_extraction=best.openapi_result is None,
                total_time_ms=self._elapsed_ms(start_time),
            )
        
        # Fallback: LLM knowledge
        sources_tried.append(DocSource.LLM_KNOWLEDGE)
        
        return DocsResearchResult(
            success=False,
            source=DocSource.LLM_KNOWLEDGE,
            documentation="",
            quality_score=0.0,
            confidence=0.5,  # LLM knowledge confidence
            sources_tried=sources_tried,
            source_results=source_results,
            needs_llm_extraction=True,
            error="No usable documentation found from any source",
            total_time_ms=self._elapsed_ms(start_time),
        )
    
    async def _fetch_openapi(
        self,
        service_name: str,
        base_url: Optional[str],
        metadata_spec_url: Optional[str],
    ) -> SourceResult:
        """Fetch OpenAPI spec"""
        start_time = datetime.now()
        
        try:
            result = await discover_openapi_spec(
                service_name=service_name,
                base_url=base_url,
                metadata_spec_url=metadata_spec_url,
            )
            
            if result.success and result.security_schemes:
                # Extract auth info from security schemes
                auth_info = None
                if result.security_schemes:
                    scheme = result.security_schemes[0]
                    auth_info = security_scheme_to_auth_type(scheme)
                
                # Generate documentation from endpoints
                doc_parts = []
                if result.info:
                    doc_parts.append(f"# {result.info.get('title', service_name)}")
                    if result.info.get('description'):
                        doc_parts.append(result.info['description'])
                
                doc_parts.append(f"\n## Endpoints ({len(result.endpoints)} total)")
                for ep in result.endpoints[:20]:  # Limit to 20
                    doc_parts.append(f"- {ep.method} {ep.path}: {ep.summary or ''}")
                
                documentation = "\n".join(doc_parts)
                
                return SourceResult(
                    success=True,
                    source=DocSource.OPENAPI,
                    documentation=documentation,
                    quality_score=0.9,  # OpenAPI is high quality
                    confidence=0.95,
                    url=result.spec_url,
                    openapi_result=result,
                    auth_info=auth_info,
                    fetch_time_ms=self._elapsed_ms(start_time),
                )
            
            return SourceResult(
                success=False,
                source=DocSource.OPENAPI,
                error="No OpenAPI spec found or no security schemes",
                fetch_time_ms=self._elapsed_ms(start_time),
            )
            
        except Exception as e:
            logger.warning(f"OpenAPI discovery failed: {e}")
            return SourceResult(
                success=False,
                source=DocSource.OPENAPI,
                error=str(e),
                fetch_time_ms=self._elapsed_ms(start_time),
            )
    
    async def _fetch_official_docs(
        self,
        service_name: str,
        base_url: Optional[str],
    ) -> SourceResult:
        """Fetch official documentation from allowlisted URLs"""
        start_time = datetime.now()
        
        try:
            # Generate candidate URLs
            candidates = generate_candidate_urls(service_name)
            
            # Also try base_url variations if provided
            if base_url:
                for suffix in ["/docs", "/api-docs", "/documentation"]:
                    candidates.insert(0, (base_url.rstrip("/") + suffix, AllowlistTier.TIER_2_HEURISTIC))
            
            # Try each candidate
            for url, tier in candidates[:10]:  # Limit to 10 candidates
                validation = validate_url(url, service_name, skip_dns_check=False)
                if not validation.valid:
                    continue
                
                # Determine cache tier
                cache_tier = CacheTier.TIER_1 if tier == AllowlistTier.TIER_1_TRUSTED else CacheTier.TIER_2
                
                # Fetch URL
                fetch_result = await fetch_url(url, cache_tier=cache_tier)
                
                if not fetch_result.success:
                    continue
                
                # Extract and score content
                extraction = extract_and_score(fetch_result.content or "", max_length=500000)
                
                if not extraction.success or not meets_quality_threshold(extraction):
                    continue
                
                # Get confidence from tier
                confidence = get_tier_confidence(tier)
                
                return SourceResult(
                    success=True,
                    source=DocSource.OFFICIAL_DOCS,
                    documentation=extraction.text,
                    quality_score=extraction.quality_score,
                    confidence=confidence,
                    url=url,
                    extraction_result=extraction,
                    fetch_time_ms=self._elapsed_ms(start_time),
                    truncated_from=fetch_result.truncated_from,
                )
            
            return SourceResult(
                success=False,
                source=DocSource.OFFICIAL_DOCS,
                error="No usable official docs found",
                fetch_time_ms=self._elapsed_ms(start_time),
            )
            
        except Exception as e:
            logger.warning(f"Official docs fetch failed: {e}")
            return SourceResult(
                success=False,
                source=DocSource.OFFICIAL_DOCS,
                error=str(e),
                fetch_time_ms=self._elapsed_ms(start_time),
            )
    
    async def _fetch_context7(
        self,
        service_name: str,
    ) -> SourceResult:
        """Fetch from Context7 (best for code libraries/SDKs)"""
        start_time = datetime.now()
        
        try:
            import httpx
            
            async with httpx.AsyncClient(timeout=10.0) as client:
                # Resolve library
                resolve_response = await client.post(
                    f"{self.context7_url}/resolve",
                    json={"library_name": service_name, "min_score": 0.85},
                )
                
                if resolve_response.status_code != 200:
                    return SourceResult(
                        success=False,
                        source=DocSource.CONTEXT7,
                        error=f"Context7 resolve failed: {resolve_response.status_code}",
                        fetch_time_ms=self._elapsed_ms(start_time),
                    )
                
                resolve_data = resolve_response.json()
                if not resolve_data.get("success") or not resolve_data.get("library_id"):
                    return SourceResult(
                        success=False,
                        source=DocSource.CONTEXT7,
                        error="Library not found in Context7",
                        fetch_time_ms=self._elapsed_ms(start_time),
                    )
                
                library_id = resolve_data["library_id"]
                match_score = resolve_data.get("match_score", 0.8)
                
                # Fetch docs
                docs_response = await client.post(
                    f"{self.context7_url}/docs",
                    json={"library_id": library_id, "tokens": 10000},
                )
                
                if docs_response.status_code != 200:
                    return SourceResult(
                        success=False,
                        source=DocSource.CONTEXT7,
                        error=f"Context7 docs failed: {docs_response.status_code}",
                        fetch_time_ms=self._elapsed_ms(start_time),
                    )
                
                docs_data = docs_response.json()
                if not docs_data.get("success") or not docs_data.get("documentation"):
                    return SourceResult(
                        success=False,
                        source=DocSource.CONTEXT7,
                        error="No documentation from Context7",
                        fetch_time_ms=self._elapsed_ms(start_time),
                    )
                
                documentation = docs_data["documentation"]
                
                # Score the content
                extraction = extract_and_score(documentation, max_length=500000)
                quality_score = extraction.quality_score if extraction.success else 0.5
                
                return SourceResult(
                    success=True,
                    source=DocSource.CONTEXT7,
                    documentation=documentation,
                    quality_score=quality_score,
                    confidence=min(0.85, match_score),  # Context7 caps at 0.85 for SaaS
                    extraction_result=extraction,
                    fetch_time_ms=self._elapsed_ms(start_time),
                )
                
        except Exception as e:
            logger.warning(f"Context7 fetch failed: {e}")
            return SourceResult(
                success=False,
                source=DocSource.CONTEXT7,
                error=str(e),
                fetch_time_ms=self._elapsed_ms(start_time),
            )
    
    def _elapsed_ms(self, start: datetime) -> float:
        """Calculate elapsed milliseconds"""
        return (datetime.now() - start).total_seconds() * 1000


async def research_documentation(
    service_name: str,
    category: str = "api_saas",
    base_url: Optional[str] = None,
    metadata_spec_url: Optional[str] = None,
    user_docs: Optional[str] = None,
) -> DocsResearchResult:
    """
    Convenience function to research documentation for a service.
    
    Args:
        service_name: Service name
        category: Connector category
        base_url: Base API URL
        metadata_spec_url: OpenAPI spec URL
        user_docs: User-provided docs
        
    Returns:
        DocsResearchResult
    """
    researcher = DocsResearcher()
    return await researcher.research(
        service_name=service_name,
        category=category,
        base_url=base_url,
        metadata_spec_url=metadata_spec_url,
        user_docs=user_docs,
    )
