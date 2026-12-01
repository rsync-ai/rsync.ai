"""
Discovery session store — Redis-backed with in-memory fallback.

Sessions persist `GenerationContract` instances for ~30 minutes while a user
answers clarifying questions. Keyed by opaque UUIDs so concurrent generations
of the same vendor never collide.

Fallback to in-memory is for unit tests / local dev without Redis. Production
deployments should always have Redis (already in stack via REDIS_URL).

VERSION: 1.0.0
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from typing import Optional

try:
    import redis.asyncio as _redis  # redis>=4
except Exception:  # pragma: no cover
    _redis = None

from schemas.contract import GenerationContract
from src.utils.masking import mask_connection_string

logger = logging.getLogger(__name__)


# Defaults — overridable via env
SESSION_TTL_SECONDS = int(os.getenv("DISCOVERY_SESSION_TTL", "1800"))   # 30 min
SESSION_KEY_PREFIX = "tool_gen:discovery:"


def _redis_url() -> Optional[str]:
    url = (os.getenv("REDIS_URL") or "").strip()
    if url:
        return url
    host = (os.getenv("REDIS_HOST") or "").strip() or "redis"
    port = (os.getenv("REDIS_PORT") or "").strip() or "6379"
    db = (os.getenv("REDIS_DB") or "").strip() or "0"
    password = (os.getenv("REDIS_PASSWORD") or "").strip()
    if password:
        return f"redis://:{password}@{host}:{port}/{db}"
    return f"redis://{host}:{port}/{db}"


def new_session_id() -> str:
    """Generate a fresh opaque session id."""
    return uuid.uuid4().hex


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------


class SessionStore:
    """Abstract interface."""

    async def get(self, session_id: str) -> Optional[GenerationContract]:
        raise NotImplementedError

    async def put(self, contract: GenerationContract, ttl: int = SESSION_TTL_SECONDS) -> None:
        raise NotImplementedError

    async def delete(self, session_id: str) -> None:
        raise NotImplementedError


class InMemorySessionStore(SessionStore):
    """Process-local store with TTL — for tests / single-instance dev only.

    NOT safe for multi-replica deployments (sessions won't be visible across
    instances). Production must use RedisSessionStore.
    """

    def __init__(self) -> None:
        self._data: dict[str, tuple[GenerationContract, float]] = {}
        self._lock = asyncio.Lock()

    async def get(self, session_id: str) -> Optional[GenerationContract]:
        async with self._lock:
            cur = self._data.get(session_id)
            if cur is None:
                return None
            contract, expires_at = cur
            if expires_at <= time.time():
                self._data.pop(session_id, None)
                return None
            return contract

    async def put(self, contract: GenerationContract, ttl: int = SESSION_TTL_SECONDS) -> None:
        async with self._lock:
            self._data[contract.session_id] = (contract, time.time() + ttl)

    async def delete(self, session_id: str) -> None:
        async with self._lock:
            self._data.pop(session_id, None)

    # --- Test helpers ----------------------------------------------------
    async def _expire_now(self, session_id: str) -> None:
        """Force a session to expire — only used in tests."""
        async with self._lock:
            cur = self._data.get(session_id)
            if cur is not None:
                self._data[session_id] = (cur[0], time.time() - 1)

    async def _size(self) -> int:
        async with self._lock:
            return len(self._data)


class RedisSessionStore(SessionStore):
    """Redis-backed store. Multi-replica safe."""

    def __init__(self, client: "_redis.Redis") -> None:
        self._client = client

    @staticmethod
    def _key(session_id: str) -> str:
        return f"{SESSION_KEY_PREFIX}{session_id}"

    async def get(self, session_id: str) -> Optional[GenerationContract]:
        try:
            raw = await self._client.get(self._key(session_id))
        except Exception as e:
            logger.warning("Redis get failed for session %s: %s", session_id, e)
            return None
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        try:
            return GenerationContract.from_redis_payload(raw)
        except Exception as e:
            logger.warning("Could not deserialize session %s: %s", session_id, e)
            return None

    async def put(self, contract: GenerationContract, ttl: int = SESSION_TTL_SECONDS) -> None:
        payload = contract.to_redis_payload()
        try:
            await self._client.set(self._key(contract.session_id), payload, ex=ttl)
        except Exception as e:
            logger.warning("Redis set failed for session %s: %s", contract.session_id, e)

    async def delete(self, session_id: str) -> None:
        try:
            await self._client.delete(self._key(session_id))
        except Exception as e:
            logger.warning("Redis delete failed for session %s: %s", session_id, e)


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_store: Optional[SessionStore] = None
_store_lock = asyncio.Lock()


async def get_session_store() -> SessionStore:
    """Return the active session store, initialising on first call.

    Tries Redis first; falls back to in-memory if Redis is unreachable.
    """
    global _store
    if _store is not None:
        return _store

    async with _store_lock:
        if _store is not None:
            return _store

        if _redis is not None:
            try:
                client = _redis.from_url(_redis_url(), decode_responses=False)
                # Cheap ping to confirm connectivity
                await client.ping()
                _store = RedisSessionStore(client)
                logger.info(
                    "Discovery session store: Redis at %s",
                    mask_connection_string(_redis_url()),
                )
                return _store
            except Exception as e:
                logger.warning("Redis unavailable (%s); using in-memory session store", e)

        _store = InMemorySessionStore()
        logger.warning("Discovery session store: in-memory (NOT safe for multi-replica)")
        return _store


# Test-only: reset the singleton so a test can inject a custom store
def _reset_store_for_tests(store: Optional[SessionStore] = None) -> None:
    global _store
    _store = store
