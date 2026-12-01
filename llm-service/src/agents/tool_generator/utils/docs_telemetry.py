"""
Documentation Fetching Telemetry and Feedback Loop

Provides:
- Per-run logging of doc sources, quality, confidence
- Aggregation of service-level statistics
- Report generation for override candidates
- Adaptive allowlist promotion tracking

VERSION: 1.0.0
"""

import os
import json
import logging
from typing import Dict, Any, Optional, List
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta

try:
    import redis.asyncio as redis
    REDIS_AVAILABLE = True
except ImportError:
    redis = None
    REDIS_AVAILABLE = False

logger = logging.getLogger(__name__)


@dataclass
class DocsRunMetrics:
    """Metrics from a single docs research run"""
    service_name: str
    category: str
    timestamp: str
    
    # Source selection
    doc_source: str  # "user_provided", "override", "openapi", "official_docs", "context7", "llm_knowledge"
    sources_tried: List[str] = field(default_factory=list)
    
    # Quality metrics
    quality_score: float = 0.0
    confidence: float = 0.0
    
    # OpenAPI
    openapi_found: bool = False
    openapi_url: Optional[str] = None
    
    # Auth extraction
    auth_type: Optional[str] = None
    auth_confidence: float = 0.0
    auth_source: Optional[str] = None  # "openapi_spec", "llm_consensus", "override"
    llm_consensus: Optional[str] = None  # "agree", "disagree", "single_model"
    needs_review: bool = False
    review_reason: Optional[str] = None
    
    # URLs
    doc_urls_tried: List[str] = field(default_factory=list)
    doc_url_used: Optional[str] = None
    
    # Timing
    total_time_ms: float = 0.0
    
    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ServiceStats:
    """Aggregated statistics for a service"""
    service_name: str
    total_runs: int = 0
    
    # Source distribution
    source_counts: Dict[str, int] = field(default_factory=dict)
    
    # Quality
    avg_quality_score: float = 0.0
    avg_confidence: float = 0.0
    
    # Issues
    llm_fallback_count: int = 0
    llm_disagreement_count: int = 0
    low_confidence_count: int = 0
    needs_review_count: int = 0
    
    # OpenAPI
    openapi_found_count: int = 0
    
    # Last run
    last_run: Optional[str] = None
    last_doc_source: Optional[str] = None
    
    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class DocsTelemetry:
    """
    Telemetry collector for documentation fetching.
    
    Stores metrics in Redis for aggregation and reporting.
    """
    
    METRICS_KEY_PREFIX = "toolgen:telemetry:docs"
    STATS_KEY_PREFIX = "toolgen:stats:service"
    OVERRIDE_CANDIDATES_KEY = "toolgen:override_candidates"
    OVERRIDE_CANDIDATES_TTL_SECONDS = 90 * 24 * 3600
    
    def __init__(self):
        self._redis: Optional[Any] = None
        self._enabled = os.getenv("DOCS_TELEMETRY_ENABLED", "true").lower() == "true"
    
    async def _get_redis(self) -> Optional[Any]:
        """Get Redis connection"""
        if not REDIS_AVAILABLE or not self._enabled:
            return None
        
        if self._redis is None:
            try:
                # The shared builder: REDIS_URL, else REDIS_HOST/PORT/DB/PASSWORD. A password-less
                # REDIS_URL default here failed AUTH on the self-host stack's Redis.
                from src.utils.ratelimit import _default_redis_url

                redis_url = _default_redis_url()
                self._redis = await redis.from_url(
                    redis_url,
                    encoding="utf-8",
                    decode_responses=True,
                    socket_connect_timeout=2,
                    socket_timeout=2,
                )
                await self._redis.ping()
            except Exception as e:
                logger.warning(f"Redis unavailable for telemetry: {e}")
                self._redis = None
        
        return self._redis
    
    async def log_run(self, metrics: DocsRunMetrics):
        """
        Log metrics from a docs research run.
        
        Args:
            metrics: Metrics from the run
        """
        if not self._enabled:
            return
        
        # Log to standard logger
        logger.info(
            f"DocsRun: service={metrics.service_name} "
            f"source={metrics.doc_source} "
            f"quality={metrics.quality_score:.2f} "
            f"confidence={metrics.confidence:.2f} "
            f"auth_type={metrics.auth_type} "
            f"needs_review={metrics.needs_review}"
        )
        
        r = await self._get_redis()
        if not r:
            return
        
        try:
            # Store individual run metrics (expire after 30 days)
            run_key = f"{self.METRICS_KEY_PREFIX}:{metrics.service_name}:{metrics.timestamp}"
            await r.setex(run_key, 30 * 24 * 3600, json.dumps(metrics.to_dict()))
            
            # Update service stats
            await self._update_service_stats(metrics)
            
            # Check if service needs override
            if metrics.doc_source == "llm_knowledge" or metrics.needs_review:
                await self._flag_override_candidate(metrics.service_name)
                
        except Exception as e:
            logger.warning(f"Failed to log telemetry: {e}")
    
    async def _update_service_stats(self, metrics: DocsRunMetrics):
        """Update aggregated service statistics"""
        r = await self._get_redis()
        if not r:
            return
        
        stats_key = f"{self.STATS_KEY_PREFIX}:{metrics.service_name}"
        
        try:
            # Get existing stats
            existing = await r.get(stats_key)
            if existing:
                stats_dict = json.loads(existing)
                stats = ServiceStats(
                    service_name=metrics.service_name,
                    **{k: v for k, v in stats_dict.items() if k != "service_name"}
                )
            else:
                stats = ServiceStats(service_name=metrics.service_name)
            
            # Update stats
            stats.total_runs += 1
            stats.source_counts[metrics.doc_source] = stats.source_counts.get(metrics.doc_source, 0) + 1
            
            # Rolling average for quality and confidence
            n = stats.total_runs
            stats.avg_quality_score = ((n - 1) * stats.avg_quality_score + metrics.quality_score) / n
            stats.avg_confidence = ((n - 1) * stats.avg_confidence + metrics.confidence) / n
            
            # Counters
            if metrics.doc_source == "llm_knowledge":
                stats.llm_fallback_count += 1
            if metrics.llm_consensus == "disagree":
                stats.llm_disagreement_count += 1
            if metrics.confidence < 0.6:
                stats.low_confidence_count += 1
            if metrics.needs_review:
                stats.needs_review_count += 1
            if metrics.openapi_found:
                stats.openapi_found_count += 1
            
            stats.last_run = metrics.timestamp
            stats.last_doc_source = metrics.doc_source
            
            # Save stats (expire after 90 days)
            await r.setex(stats_key, 90 * 24 * 3600, json.dumps(stats.to_dict()))
            
        except Exception as e:
            logger.warning(f"Failed to update service stats: {e}")
    
    async def _flag_override_candidate(self, service_name: str):
        """Flag a service as a candidate for explicit override"""
        r = await self._get_redis()
        if not r:
            return
        
        try:
            # Add to sorted set with timestamp as score
            timestamp = datetime.utcnow().timestamp()
            await r.zadd(self.OVERRIDE_CANDIDATES_KEY, {service_name: timestamp})
            # Same 90-day retention as the per-service stats above. This was the
            # one telemetry key with no expiry, and the Helm Redis runs
            # noeviction under a maxmemory cap: a key that only grows eventually
            # turns into OOM errors on the correlation writes sharing that Redis.
            # Drop members flagged more than 90 days ago, then let the whole set
            # lapse 90 days after the last flag.
            await r.zremrangebyscore(
                self.OVERRIDE_CANDIDATES_KEY, "-inf", timestamp - self.OVERRIDE_CANDIDATES_TTL_SECONDS
            )
            await r.expire(self.OVERRIDE_CANDIDATES_KEY, self.OVERRIDE_CANDIDATES_TTL_SECONDS)

        except Exception as e:
            logger.warning(f"Failed to flag override candidate: {e}")

    async def close(self):
        """Close Redis connection"""
        if self._redis:
            await self._redis.close()
            self._redis = None


# Global telemetry instance
_telemetry: Optional[DocsTelemetry] = None


def get_telemetry() -> DocsTelemetry:
    """Get or create global telemetry instance"""
    global _telemetry
    if _telemetry is None:
        _telemetry = DocsTelemetry()
    return _telemetry


async def log_docs_run(
    service_name: str,
    category: str,
    doc_source: str,
    quality_score: float = 0.0,
    confidence: float = 0.0,
    sources_tried: Optional[List[str]] = None,
    openapi_found: bool = False,
    auth_type: Optional[str] = None,
    auth_confidence: float = 0.0,
    auth_source: Optional[str] = None,
    llm_consensus: Optional[str] = None,
    needs_review: bool = False,
    review_reason: Optional[str] = None,
    doc_url_used: Optional[str] = None,
    total_time_ms: float = 0.0,
):
    """
    Convenience function to log a docs research run.
    """
    metrics = DocsRunMetrics(
        service_name=service_name,
        category=category,
        timestamp=datetime.utcnow().isoformat(),
        doc_source=doc_source,
        sources_tried=sources_tried or [],
        quality_score=quality_score,
        confidence=confidence,
        openapi_found=openapi_found,
        auth_type=auth_type,
        auth_confidence=auth_confidence,
        auth_source=auth_source,
        llm_consensus=llm_consensus,
        needs_review=needs_review,
        review_reason=review_reason,
        doc_url_used=doc_url_used,
        total_time_ms=total_time_ms,
    )
    
    telemetry = get_telemetry()
    await telemetry.log_run(metrics)
