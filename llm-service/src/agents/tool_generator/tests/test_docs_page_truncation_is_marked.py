"""A docs page over the fetch limit is cut — and the cut is said, not hidden.

``FetchManager.fetch`` keeps the first ``max_response_bytes`` characters of a page
(5,242,880 in ``config/docs_fetch_rules.yaml``). Before this, the cut copy came back
and went into the cache exactly like a whole page: nothing on the result, nothing in
the log, nothing on the doc research a generation run is built from. Bug class: a
silent truncation — the same class as the spec cap the trust plan fixed, where a
partial answer is passed on as the whole one.

The mark rides every hop a page takes:
  fetch result (fresh, cache hit, 304) → official-docs SourceResult → the
  DocResearcher's metadata (``doc_truncated_from``).

Reachable only with ``DOCS_RESEARCH_MODE=hybrid`` (no compose file sets it), so this
was found by reading, not on a live run.
"""

import logging
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from utils import docs_fetcher
from utils.fetch_manager import CacheEntry, CacheTier, FetchManager, FetchResult, FetchStatus
from utils.url_validator import AllowlistTier

_URL = "https://docs.example.com/api"
_LIMIT = 10


class _FakeRedis:
    def __init__(self):
        self.store = {}

    async def get(self, key):
        return self.store.get(key)

    async def setex(self, key, ttl, value):
        self.store[key] = value


def _manager(monkeypatch, *responses):
    """A FetchManager with a dict for Redis and a canned answer per GET."""
    fm = FetchManager()
    fm._config["max_response_bytes"] = _LIMIT
    redis = _FakeRedis()
    queue = list(responses)

    async def _redis():
        return redis

    async def _acquire(url, timeout=30.0):
        return True

    async def _client():
        return object()

    async def _get(client, url, headers):
        return queue.pop(0)

    monkeypatch.setattr(fm, "_get_redis", _redis)
    monkeypatch.setattr(fm._rate_limiter, "acquire", _acquire)
    monkeypatch.setattr(fm, "_get_client", _client)
    monkeypatch.setattr(fm, "_get_with_redirect_guard", _get)
    return fm, redis


def _page(text, status=200):
    return SimpleNamespace(status_code=status, text=text, headers={"ETag": '"e1"'})


async def test_a_page_over_the_limit_is_marked_cut_and_logged(monkeypatch, caplog):
    fm, _ = _manager(monkeypatch, _page("x" * 25))
    with caplog.at_level(logging.WARNING):
        r = await fm.fetch(_URL, CacheTier.TIER_1, skip_cache=True)
    assert r.success and r.content == "x" * _LIMIT
    assert r.truncated_from == 25
    assert r.to_dict()["truncated_from"] == 25
    assert any(_URL in m and "25" in m for m in caplog.messages), caplog.messages


async def test_control_a_page_under_the_limit_is_not_marked(monkeypatch, caplog):
    fm, _ = _manager(monkeypatch, _page("x" * _LIMIT))
    with caplog.at_level(logging.WARNING):
        r = await fm.fetch(_URL, CacheTier.TIER_1, skip_cache=True)
    assert r.content == "x" * _LIMIT
    assert r.truncated_from is None
    assert not [m for m in caplog.messages if _URL in m]


async def test_the_cached_copy_keeps_the_mark(monkeypatch):
    fm, redis = _manager(monkeypatch, _page("x" * 25))
    await fm.fetch(_URL, CacheTier.TIER_1)
    hit = await fm.fetch(_URL, CacheTier.TIER_1)
    assert hit.status == FetchStatus.CACHE_HIT
    assert hit.truncated_from == 25


async def test_a_304_answered_from_the_cut_copy_keeps_the_mark(monkeypatch):
    fm, _ = _manager(monkeypatch, _page("x" * 25), _page("", status=304))
    await fm.fetch(_URL, CacheTier.TIER_1)

    # The first lookup misses (as if expired), so the fetch revalidates with the
    # cached ETag and the server answers 304 — served from the cut copy.
    real_get, calls = fm._get_cached, []

    async def _get_cached(url, tier):
        calls.append(url)
        return None if len(calls) == 1 else await real_get(url, tier)

    monkeypatch.setattr(fm, "_get_cached", _get_cached)
    r = await fm.fetch(_URL, CacheTier.TIER_1)
    assert r.status == FetchStatus.CACHE_HIT and r.from_cache
    assert r.truncated_from == 25


def test_a_cache_entry_written_before_the_mark_reads_as_unmarked():
    # The cache key version is bumped with this change, so such an entry is never
    # looked up; this pins that from_dict tolerates the missing key all the same.
    assert CacheEntry.from_dict({"content": "x"}).truncated_from is None


def _official_docs(monkeypatch, fetch_result):
    async def _fetch_url(url, cache_tier=None):
        return fetch_result

    monkeypatch.setattr(docs_fetcher, "fetch_url", _fetch_url)
    monkeypatch.setattr(
        docs_fetcher, "generate_candidate_urls",
        lambda name: [(_URL, AllowlistTier.TIER_1_TRUSTED)],
    )
    monkeypatch.setattr(docs_fetcher, "validate_url", lambda *a, **k: SimpleNamespace(valid=True))
    monkeypatch.setattr(
        docs_fetcher, "extract_and_score",
        lambda content, max_length=0: SimpleNamespace(success=True, text="docs", quality_score=0.9),
    )
    monkeypatch.setattr(docs_fetcher, "meets_quality_threshold", lambda e: True)


async def test_the_official_docs_source_carries_the_mark(monkeypatch):
    _official_docs(monkeypatch, FetchResult(
        success=True, status=FetchStatus.SUCCESS, content="x" * _LIMIT, url=_URL, truncated_from=25,
    ))
    out = await docs_fetcher.DocsResearcher()._fetch_official_docs("example", None)
    assert out.success and out.url == _URL
    assert out.truncated_from == 25
    assert out.to_dict()["truncated_from"] == 25


async def test_control_a_whole_official_docs_page_is_unmarked(monkeypatch):
    _official_docs(monkeypatch, FetchResult(
        success=True, status=FetchStatus.SUCCESS, content="x" * _LIMIT, url=_URL,
    ))
    out = await docs_fetcher.DocsResearcher()._fetch_official_docs("example", None)
    assert out.success and out.truncated_from is None


@pytest.mark.parametrize("truncated_from", [25, None])
async def test_the_doc_research_metadata_says_the_page_was_cut(monkeypatch, truncated_from):
    # Imported by its package path: the bare `agents` name that this directory puts on
    # sys.path cannot resolve doc_researcher's relative `..utils` import, so there the
    # hybrid pipeline is None and this branch never runs.
    from src.agents.tool_generator.agents import doc_researcher as dr

    used = SimpleNamespace(url=_URL, truncated_from=truncated_from)
    source = SimpleNamespace(value="official_docs")

    class _Hybrid:
        async def research(self, **kwargs):
            return SimpleNamespace(
                success=True, documentation="docs", source=source, quality_score=0.9,
                confidence=0.9, source_results={"official_docs": used},
                openapi_result=None, auth_info=None, error=None,
            )

    async def _none(*a, **k):
        return None

    async def _same(docs_result):
        return docs_result

    monkeypatch.setenv("DOCS_RESEARCH_MODE", "hybrid")
    monkeypatch.setattr(dr, "HybridDocsResearcher", _Hybrid)
    agent = dr.DocResearcherAgent()
    monkeypatch.setattr(agent, "_get_cached_docs", _none)
    monkeypatch.setattr(agent, "_cache_docs", _none)
    monkeypatch.setattr(agent, "_structure_documentation", _same)

    result = await agent.execute(library_name="example", topics=["api"])
    assert result.success
    assert result.output.metadata["doc_url_used"] == _URL
    assert result.output.metadata["doc_truncated_from"] == truncated_from
