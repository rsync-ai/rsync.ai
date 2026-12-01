"""
Fetch Manager with Rate Limiting and Caching

Provides managed HTTP fetching with:
- Per-domain rate limiting (token bucket)
- TTL-tiered caching with negative cache
- Conditional revalidation (ETag/Last-Modified)
- Automatic retry with backoff

VERSION: 1.0.0
"""

import os
import time
import asyncio
import hashlib
import json
import logging
from typing import Dict, Any, Optional, Tuple
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from urllib.parse import urlparse, urljoin

import httpx
import yaml

from .url_validator import resolve_hostname_safe, is_private_ip

try:
    import redis.asyncio as redis
except ImportError:
    redis = None

logger = logging.getLogger(__name__)


class CacheTier(Enum):
    """Cache TTL tiers"""
    TIER_1 = "tier_1"  # Trusted docs (7 days)
    TIER_2 = "tier_2"  # Heuristic docs (3 days)
    TIER_3 = "tier_3"  # Curated fallback (3 days)
    OPENAPI = "openapi"  # OpenAPI specs (7 days)
    NEGATIVE = "negative"  # Failed fetches (6 hours)


class FetchStatus(Enum):
    """Status of fetch operation"""
    SUCCESS = "success"
    CACHE_HIT = "cache_hit"
    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    ERROR = "error"
    BLOCKED = "blocked"
    NOT_FOUND = "not_found"


@dataclass
class FetchResult:
    """Result of a fetch operation"""
    success: bool
    status: FetchStatus
    content: Optional[str] = None
    content_length: int = 0
    url: str = ""
    cache_tier: Optional[CacheTier] = None
    from_cache: bool = False
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    error: Optional[str] = None
    fetch_time_ms: float = 0.0
    # Set when the page was longer than max_response_bytes: its full length. The
    # content is then only the first max_response_bytes characters.
    truncated_from: Optional[int] = None
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "success": self.success,
            "status": self.status.value,
            "content_length": self.content_length,
            "url": self.url,
            "cache_tier": self.cache_tier.value if self.cache_tier else None,
            "from_cache": self.from_cache,
            "error": self.error,
            "fetch_time_ms": self.fetch_time_ms,
            "truncated_from": self.truncated_from,
        }


@dataclass
class CacheEntry:
    """Cached content entry"""
    content: str
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    cached_at: str = ""
    expires_at: str = ""
    cache_tier: str = "tier_2"
    negative: bool = False  # True for negative cache (404, error)
    truncated_from: Optional[int] = None  # see FetchResult.truncated_from
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "content": self.content,
            "etag": self.etag,
            "last_modified": self.last_modified,
            "cached_at": self.cached_at,
            "expires_at": self.expires_at,
            "cache_tier": self.cache_tier,
            "negative": self.negative,
            "truncated_from": self.truncated_from,
        }
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CacheEntry":
        return cls(
            content=data.get("content", ""),
            etag=data.get("etag"),
            last_modified=data.get("last_modified"),
            cached_at=data.get("cached_at", ""),
            expires_at=data.get("expires_at", ""),
            cache_tier=data.get("cache_tier", "tier_2"),
            negative=data.get("negative", False),
            truncated_from=data.get("truncated_from"),
        )
    
    def is_expired(self) -> bool:
        """Check if cache entry is expired"""
        if not self.expires_at:
            return True
        try:
            expires = datetime.fromisoformat(self.expires_at)
            return datetime.utcnow() > expires
        except ValueError:
            return True


class TokenBucket:
    """Token bucket rate limiter for a single domain"""
    
    def __init__(
        self,
        tokens_per_minute: int = 10,
        burst_size: int = 5,
    ):
        self.tokens_per_minute = tokens_per_minute
        self.burst_size = burst_size
        self.tokens = float(burst_size)
        self.last_update = time.monotonic()
        self._lock = asyncio.Lock()
    
    async def acquire(self, timeout: float = 30.0) -> bool:
        """
        Acquire a token, waiting if necessary.
        
        Returns True if token acquired, False if timeout.
        """
        deadline = time.monotonic() + timeout
        
        while True:
            async with self._lock:
                now = time.monotonic()
                # Refill tokens based on elapsed time
                elapsed = now - self.last_update
                self.tokens = min(
                    self.burst_size,
                    self.tokens + (elapsed * self.tokens_per_minute / 60.0)
                )
                self.last_update = now
                
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return True
            
            # Check timeout
            if time.monotonic() >= deadline:
                return False
            
            # Wait a bit before retrying
            await asyncio.sleep(0.5)


class DomainRateLimiter:
    """Per-domain rate limiter manager"""
    
    def __init__(
        self,
        tokens_per_minute: int = 10,
        concurrent_per_host: int = 2,
    ):
        self.tokens_per_minute = tokens_per_minute
        self.concurrent_per_host = concurrent_per_host
        self._buckets: Dict[str, TokenBucket] = {}
        self._semaphores: Dict[str, asyncio.Semaphore] = {}
        self._cooldowns: Dict[str, float] = {}  # domain -> cooldown_until
        self._lock = asyncio.Lock()
    
    def _get_domain(self, url: str) -> str:
        """Extract domain from URL"""
        parsed = urlparse(url)
        return parsed.netloc.lower()
    
    async def acquire(self, url: str, timeout: float = 30.0) -> bool:
        """
        Acquire permission to fetch URL.
        
        Checks:
        1. Domain cooldown
        2. Concurrent connection limit
        3. Rate limit tokens
        """
        domain = self._get_domain(url)
        
        # Check cooldown
        cooldown_until = self._cooldowns.get(domain, 0)
        if time.monotonic() < cooldown_until:
            wait_time = cooldown_until - time.monotonic()
            if wait_time > timeout:
                return False
            await asyncio.sleep(wait_time)
        
        # Get or create bucket and semaphore
        async with self._lock:
            if domain not in self._buckets:
                self._buckets[domain] = TokenBucket(
                    tokens_per_minute=self.tokens_per_minute
                )
            if domain not in self._semaphores:
                self._semaphores[domain] = asyncio.Semaphore(
                    self.concurrent_per_host
                )
        
        bucket = self._buckets[domain]
        semaphore = self._semaphores[domain]
        
        # Acquire semaphore (concurrent limit)
        try:
            await asyncio.wait_for(semaphore.acquire(), timeout=timeout)
        except asyncio.TimeoutError:
            return False
        
        # Acquire rate limit token
        if not await bucket.acquire(timeout):
            semaphore.release()
            return False
        
        return True
    
    def release(self, url: str):
        """Release concurrent connection slot"""
        domain = self._get_domain(url)
        if domain in self._semaphores:
            self._semaphores[domain].release()
    
    def set_cooldown(self, url: str, seconds: float):
        """Set cooldown for a domain (e.g., after 429)"""
        domain = self._get_domain(url)
        self._cooldowns[domain] = time.monotonic() + seconds
        logger.info(f"Rate limit cooldown for {domain}: {seconds}s")


class FetchManager:
    """
    Managed HTTP fetcher with rate limiting and caching.
    
    Features:
    - Per-domain rate limiting
    - TTL-tiered caching
    - Negative caching for 404s
    - Conditional revalidation
    - Automatic retries
    """
    
    def __init__(self):
        self._config = self._load_config()
        self._rate_limiter = DomainRateLimiter(
            tokens_per_minute=self._config["rate_limit"]["requests_per_minute"],
            concurrent_per_host=self._config["rate_limit"]["concurrent_per_host"],
        )
        self._http_client: Optional[httpx.AsyncClient] = None
        self._redis: Optional[Any] = None
        self._cache_enabled = os.getenv("DOC_CACHE_ENABLED", "true").lower() == "true"
    
    def _load_config(self) -> Dict[str, Any]:
        """Load fetch configuration"""
        config = {
            "connect_timeout": 5,
            "read_timeout": 15,
            "total_timeout": 30,
            "max_response_bytes": 5242880,  # 5MB
            "rate_limit": {
                "requests_per_minute": 10,
                "concurrent_per_host": 2,
                "backoff_base_seconds": 2,
                "backoff_max_seconds": 60,
            },
            "retry": {
                "max_retries": 2,
                "retry_on_status": [429, 500, 502, 503, 504],
            },
            "cache": {
                "enabled": True,
                "version": "1.1",  # 1.1: entries carry truncated_from
                "ttl_tiers": {
                    "tier_1": {"ttl_hours": 168},  # 7 days
                    "tier_2": {"ttl_hours": 72},  # 3 days
                    "tier_3": {"ttl_hours": 72},
                    "openapi": {"ttl_hours": 168},
                    "negative": {"ttl_hours": 6},
                },
            },
            "user_agent": "RsyncAI-DocFetcher/1.0",
        }
        
        try:
            config_path = os.path.join(
                os.path.dirname(os.path.dirname(__file__)),
                "config",
                "docs_fetch_rules.yaml"
            )
            if os.path.exists(config_path):
                with open(config_path, 'r') as f:
                    yaml_config = yaml.safe_load(f) or {}
                
                fetch_config = yaml_config.get("fetch", {})
                cache_config = yaml_config.get("cache", {})
                
                if fetch_config:
                    config["connect_timeout"] = fetch_config.get(
                        "connect_timeout_seconds", config["connect_timeout"]
                    )
                    config["read_timeout"] = fetch_config.get(
                        "read_timeout_seconds", config["read_timeout"]
                    )
                    config["total_timeout"] = fetch_config.get(
                        "total_timeout_seconds", config["total_timeout"]
                    )
                    config["max_response_bytes"] = fetch_config.get(
                        "max_response_bytes", config["max_response_bytes"]
                    )
                    config["rate_limit"] = fetch_config.get(
                        "rate_limit", config["rate_limit"]
                    )
                    config["retry"] = fetch_config.get(
                        "retry", config["retry"]
                    )
                    config["user_agent"] = fetch_config.get(
                        "user_agent", config["user_agent"]
                    )
                
                if cache_config:
                    config["cache"]["enabled"] = cache_config.get(
                        "enabled", config["cache"]["enabled"]
                    )
                    config["cache"]["version"] = cache_config.get(
                        "version", config["cache"]["version"]
                    )
                    config["cache"]["ttl_tiers"] = cache_config.get(
                        "ttl_tiers", config["cache"]["ttl_tiers"]
                    )
        except Exception as e:
            logger.debug(f"Using default fetch config: {e}")
        
        return config
    
    async def _get_client(self) -> httpx.AsyncClient:
        """Get or create HTTP client"""
        if self._http_client is None:
            timeout = httpx.Timeout(
                connect=self._config["connect_timeout"],
                read=self._config["read_timeout"],
                write=10.0,
                pool=5.0,
            )
            self._http_client = httpx.AsyncClient(
                timeout=timeout,
                # follow_redirects=False + manual per-hop SSRF revalidation:
                # this client fetches user-influenced doc URLs, so an auto-
                # followed 30x to http://169.254.169.254/ (cloud IMDS) or an
                # RFC1918 host would bypass the initial host check. Redirects
                # are followed manually in fetch() via _redirect_hop_is_safe().
                follow_redirects=False,
                headers={
                    "User-Agent": self._config["user_agent"],
                    "Accept": "text/html,application/json,application/yaml,*/*",
                },
            )
        return self._http_client
    
    async def _get_redis(self) -> Optional[Any]:
        """Get Redis connection"""
        if redis is None or not self._cache_enabled:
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
                logger.warning(f"Redis unavailable: {e}")
                self._redis = None
        
        return self._redis
    
    def _cache_key(self, url: str, cache_tier: CacheTier) -> str:
        """Generate cache key"""
        url_hash = hashlib.sha256(url.encode()).hexdigest()[:16]
        version = self._config["cache"]["version"]
        return f"toolgen:fetch:v{version}:{cache_tier.value}:{url_hash}"
    
    async def _get_cached(
        self,
        url: str,
        cache_tier: CacheTier,
    ) -> Optional[CacheEntry]:
        """Get cached entry if valid"""
        r = await self._get_redis()
        if not r:
            return None
        
        try:
            key = self._cache_key(url, cache_tier)
            cached_json = await r.get(key)
            
            if not cached_json:
                return None
            
            entry = CacheEntry.from_dict(json.loads(cached_json))
            
            if entry.is_expired():
                return None
            
            return entry
            
        except Exception as e:
            logger.debug(f"Cache read error: {e}")
            return None
    
    async def _set_cached(
        self,
        url: str,
        cache_tier: CacheTier,
        entry: CacheEntry,
    ):
        """Store cache entry"""
        r = await self._get_redis()
        if not r:
            return
        
        try:
            key = self._cache_key(url, cache_tier)
            ttl_config = self._config["cache"]["ttl_tiers"].get(
                cache_tier.value,
                {"ttl_hours": 24}
            )
            ttl_seconds = ttl_config["ttl_hours"] * 3600
            
            # Set expiration timestamp
            entry.expires_at = (
                datetime.utcnow() + timedelta(seconds=ttl_seconds)
            ).isoformat()
            entry.cached_at = datetime.utcnow().isoformat()
            entry.cache_tier = cache_tier.value
            
            await r.setex(key, ttl_seconds, json.dumps(entry.to_dict()))
            
        except Exception as e:
            logger.debug(f"Cache write error: {e}")
    
    async def _set_negative_cache(self, url: str, error: str):
        """Set negative cache entry for failed fetch"""
        entry = CacheEntry(
            content="",
            negative=True,
        )
        await self._set_cached(url, CacheTier.NEGATIVE, entry)
    
    @staticmethod
    def _redirect_hop_is_safe(target_url: str) -> bool:
        """Re-run SSRF host safety on a redirect target before following it.

        The client has follow_redirects=False, so this runs on every hop.
        Rejects IP-literal private hosts and hostnames resolving to a private /
        loopback / link-local IP (blocks cloud IMDS 169.254.169.254).
        """
        try:
            hostname = urlparse(target_url).hostname or ""
        except Exception:
            return False
        if not hostname:
            return False
        if is_private_ip(hostname):
            return False
        _ip, err = resolve_hostname_safe(hostname)
        if err is not None:
            return False
        return True

    async def _get_with_redirect_guard(self, client, url, headers, max_redirects: int = 5):
        """GET following redirects manually, SSRF-checking every hop's host."""
        current = url
        for _ in range(max_redirects + 1):
            response = await client.get(current, headers=headers)
            if not response.is_redirect:
                return response
            location = response.headers.get("location")
            if not location:
                return response
            next_url = urljoin(current, location)
            if not self._redirect_hop_is_safe(next_url):
                logger.warning(f"SSRF guard blocked redirect target: {next_url}")
                raise httpx.RequestError(f"blocked redirect to non-public host: {next_url}")
            current = next_url
        raise httpx.RequestError(f"redirect budget exhausted for {url}")

    async def fetch(
        self,
        url: str,
        cache_tier: CacheTier = CacheTier.TIER_2,
        skip_cache: bool = False,
        timeout: Optional[float] = None,
    ) -> FetchResult:
        """
        Fetch URL with rate limiting and caching.
        
        Args:
            url: URL to fetch
            cache_tier: Cache tier for TTL
            skip_cache: Skip cache lookup
            timeout: Override timeout
            
        Returns:
            FetchResult with content or error
        """
        start_time = time.monotonic()
        
        # Check cache first
        if not skip_cache:
            cached = await self._get_cached(url, cache_tier)
            if cached:
                if cached.negative:
                    return FetchResult(
                        success=False,
                        status=FetchStatus.NOT_FOUND,
                        url=url,
                        from_cache=True,
                        error="Negative cache hit",
                        fetch_time_ms=(time.monotonic() - start_time) * 1000,
                    )
                return FetchResult(
                    success=True,
                    status=FetchStatus.CACHE_HIT,
                    content=cached.content,
                    content_length=len(cached.content),
                    url=url,
                    cache_tier=cache_tier,
                    from_cache=True,
                    etag=cached.etag,
                    last_modified=cached.last_modified,
                    fetch_time_ms=(time.monotonic() - start_time) * 1000,
                    truncated_from=cached.truncated_from,
                )
        
        # Acquire rate limit
        if not await self._rate_limiter.acquire(url, timeout or 30.0):
            return FetchResult(
                success=False,
                status=FetchStatus.RATE_LIMITED,
                url=url,
                error="Rate limit exceeded",
                fetch_time_ms=(time.monotonic() - start_time) * 1000,
            )
        
        try:
            client = await self._get_client()
            retry_config = self._config["retry"]
            
            # Try with retries
            last_error = None
            for attempt in range(retry_config["max_retries"] + 1):
                try:
                    headers = {}
                    
                    # Conditional request headers
                    if not skip_cache:
                        cached = await self._get_cached(url, cache_tier)
                        if cached and not cached.negative:
                            if cached.etag:
                                headers["If-None-Match"] = cached.etag
                            if cached.last_modified:
                                headers["If-Modified-Since"] = cached.last_modified
                    
                    response = await self._get_with_redirect_guard(client, url, headers)

                    # Handle 304 Not Modified
                    if response.status_code == 304 and cached:
                        return FetchResult(
                            success=True,
                            status=FetchStatus.CACHE_HIT,
                            content=cached.content,
                            content_length=len(cached.content),
                            url=url,
                            cache_tier=cache_tier,
                            from_cache=True,
                            etag=cached.etag,
                            last_modified=cached.last_modified,
                            fetch_time_ms=(time.monotonic() - start_time) * 1000,
                            truncated_from=cached.truncated_from,
                        )
                    
                    # Handle 429 Too Many Requests
                    if response.status_code == 429:
                        retry_after = response.headers.get("Retry-After", "60")
                        try:
                            cooldown = float(retry_after)
                        except ValueError:
                            cooldown = 60.0
                        self._rate_limiter.set_cooldown(url, cooldown)
                        
                        if attempt < retry_config["max_retries"]:
                            await asyncio.sleep(min(cooldown, 30))
                            continue
                        
                        return FetchResult(
                            success=False,
                            status=FetchStatus.RATE_LIMITED,
                            url=url,
                            error="429 Too Many Requests",
                            fetch_time_ms=(time.monotonic() - start_time) * 1000,
                        )
                    
                    # Handle success
                    if response.status_code == 200:
                        content = response.text
                        
                        # Size limit: keep the first max_response_bytes characters,
                        # and say so — on the result, in the cache, in the log.
                        truncated_from = None
                        limit = self._config["max_response_bytes"]
                        if len(content) > limit:
                            truncated_from = len(content)
                            content = content[:limit]
                            logger.warning(
                                "docs page %s is %d characters; read the first %d",
                                url, truncated_from, limit,
                            )
                        
                        # Cache the result
                        entry = CacheEntry(
                            content=content,
                            etag=response.headers.get("ETag"),
                            last_modified=response.headers.get("Last-Modified"),
                            truncated_from=truncated_from,
                        )
                        await self._set_cached(url, cache_tier, entry)
                        
                        return FetchResult(
                            success=True,
                            status=FetchStatus.SUCCESS,
                            content=content,
                            content_length=len(content),
                            url=url,
                            cache_tier=cache_tier,
                            etag=entry.etag,
                            last_modified=entry.last_modified,
                            fetch_time_ms=(time.monotonic() - start_time) * 1000,
                            truncated_from=truncated_from,
                        )
                    
                    # Handle 404
                    if response.status_code == 404:
                        await self._set_negative_cache(url, "404 Not Found")
                        return FetchResult(
                            success=False,
                            status=FetchStatus.NOT_FOUND,
                            url=url,
                            error="404 Not Found",
                            fetch_time_ms=(time.monotonic() - start_time) * 1000,
                        )
                    
                    # Handle retriable errors
                    if response.status_code in retry_config["retry_on_status"]:
                        last_error = f"HTTP {response.status_code}"
                        if attempt < retry_config["max_retries"]:
                            backoff = self._config["rate_limit"]["backoff_base_seconds"] * (2 ** attempt)
                            backoff = min(backoff, self._config["rate_limit"]["backoff_max_seconds"])
                            await asyncio.sleep(backoff)
                            continue
                    
                    # Non-retriable error
                    return FetchResult(
                        success=False,
                        status=FetchStatus.ERROR,
                        url=url,
                        error=f"HTTP {response.status_code}",
                        fetch_time_ms=(time.monotonic() - start_time) * 1000,
                    )
                    
                except httpx.TimeoutException:
                    last_error = "Timeout"
                    if attempt < retry_config["max_retries"]:
                        continue
                except httpx.RequestError as e:
                    last_error = str(e)
                    if attempt < retry_config["max_retries"]:
                        continue
            
            # All retries exhausted
            await self._set_negative_cache(url, last_error or "Unknown error")
            return FetchResult(
                success=False,
                status=FetchStatus.ERROR,
                url=url,
                error=last_error or "Unknown error",
                fetch_time_ms=(time.monotonic() - start_time) * 1000,
            )
            
        finally:
            self._rate_limiter.release(url)
    
    async def close(self):
        """Close HTTP client and Redis connection"""
        if self._http_client:
            await self._http_client.aclose()
            self._http_client = None
        if self._redis:
            await self._redis.close()
            self._redis = None


# Global fetch manager instance
_fetch_manager: Optional[FetchManager] = None


def get_fetch_manager() -> FetchManager:
    """Get or create global fetch manager"""
    global _fetch_manager
    if _fetch_manager is None:
        _fetch_manager = FetchManager()
    return _fetch_manager


async def fetch_url(
    url: str,
    cache_tier: CacheTier = CacheTier.TIER_2,
    skip_cache: bool = False,
) -> FetchResult:
    """
    Convenience function to fetch a URL.
    
    Args:
        url: URL to fetch
        cache_tier: Cache tier for TTL
        skip_cache: Skip cache lookup
        
    Returns:
        FetchResult
    """
    manager = get_fetch_manager()
    return await manager.fetch(url, cache_tier, skip_cache)
