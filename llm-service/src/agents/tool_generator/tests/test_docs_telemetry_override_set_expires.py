"""The override-candidates sorted set ages out like the rest of docs telemetry.

``DocsTelemetry._flag_override_candidate`` ZADDed ``toolgen:override_candidates`` with
no expiry, the one telemetry key without one (run metrics expire at 30 days, service
stats at 90). Under the chart's Redis (noeviction, maxmemory 512mb) a key that only
grows ends as OOM errors on the correlation writes sharing that Redis. Bug class: a
Redis key written with no TTL.

Now each flag drops members flagged more than 90 days ago and re-arms a 90-day TTL.
"""

import asyncio
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from utils.docs_telemetry import DocsTelemetry  # noqa: E402


class _FakeRedis:
    """The three sorted-set commands the code calls, with Redis's semantics."""

    def __init__(self):
        self.zsets = {}
        self.ttls = {}

    async def zadd(self, key, mapping):
        self.zsets.setdefault(key, {}).update(mapping)

    async def zremrangebyscore(self, key, lo, hi):
        lo = float("-inf") if lo == "-inf" else float(lo)
        z = self.zsets.get(key, {})
        for member in [m for m, s in z.items() if lo <= s <= float(hi)]:
            del z[member]

    async def expire(self, key, seconds):
        self.ttls[key] = seconds


def _telemetry(fake):
    t = DocsTelemetry()

    async def _get_redis():
        return fake

    t._get_redis = _get_redis
    return t


def test_flag_sets_a_ttl_on_the_override_set():
    fake = _FakeRedis()
    asyncio.run(_telemetry(fake)._flag_override_candidate("stripe"))

    key = DocsTelemetry.OVERRIDE_CANDIDATES_KEY
    assert "stripe" in fake.zsets[key]
    assert fake.ttls.get(key) == 90 * 24 * 3600


def test_flag_drops_members_older_than_the_retention():
    fake = _FakeRedis()
    key = DocsTelemetry.OVERRIDE_CANDIDATES_KEY
    now = datetime.utcnow().timestamp()
    fake.zsets[key] = {
        "stale": now - 91 * 24 * 3600,
        "recent": now - 10 * 24 * 3600,
    }

    asyncio.run(_telemetry(fake)._flag_override_candidate("stripe"))

    assert set(fake.zsets[key]) == {"recent", "stripe"}
