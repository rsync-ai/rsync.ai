"""The connector generator reads its environment the way the self-host compose writes it.

THE BUG CLASS. ``docker-compose.quickstart.yml`` passes an operator setting as
``NAME: ${NAME:-}``, so a variable the operator left alone reaches the container
SET, to the empty string. ``os.getenv(NAME, default)`` returns that empty string,
never the default -- and a reader that builds its own value from one variable
never sees the sibling variable the compose file actually filled in.

Two readers in the generator fell into it once the generator started shipping
in the self-host stack (v0.3.0):

* ``agents/base.py`` read ``OLLAMA_BASE_URL`` with a default, so the quickstart's
  ``OLLAMA_BASE_URL: ""`` gave the Ollama client an empty base URL, and the
  ``OLLAMA_URL`` the quickstart DOES set was never read. ``OLLAMA_MODEL: ""``
  likewise gave an empty model name. The rest of llm-service resolves both
  through ``src.utils.openai_client``; base.py now does too.
* The three doc-cache readers (``doc_researcher``, ``fetch_manager``,
  ``docs_telemetry``) re-derived the Redis URL from ``REDIS_URL`` with a
  password-less default. The quickstart's Redis requires a password and sets
  REDIS_HOST/PORT/DB/PASSWORD, never REDIS_URL, so every one of them failed AUTH
  and silently ran without its cache. They now use the shared builder that
  ``src.utils.ratelimit`` and the discovery session store already use.

base.py reads the environment when it is loaded, so each test sets it and then
loads the file fresh -- the same direct load as
test_tool_generator_model_and_provider.py.
"""

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_TG_DIR = Path(__file__).resolve().parent.parent
_BASE = _TG_DIR / "agents" / "base.py"

_OLLAMA_ENV = ("LLM_PROVIDER", "LLM_MODEL", "OLLAMA_BASE_URL", "OLLAMA_URL", "OLLAMA_MODEL")
_REDIS_ENV = ("REDIS_URL", "REDIS_HOST", "REDIS_PORT", "REDIS_DB", "REDIS_PASSWORD")


def _agent():
    spec = importlib.util.spec_from_file_location("tool_generator_agents_base_env_test", _BASE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[attr-defined]

    class DummyAgent(module.BaseAgent):
        async def execute(self, **kwargs):
            raise NotImplementedError

    return DummyAgent("Dummy")


# --- Ollama: the quickstart's exact shape --------------------------------------


@pytest.mark.parametrize(
    "env, expected",
    [
        # The quickstart as shipped: OLLAMA_BASE_URL set empty, OLLAMA_URL filled.
        ({"OLLAMA_BASE_URL": "", "OLLAMA_URL": "http://ollama-box:11434"}, "http://ollama-box:11434/v1"),
        # Both empty: the documented default, not "".
        ({"OLLAMA_BASE_URL": "", "OLLAMA_URL": ""}, "http://host.docker.internal:11434/v1"),
        # An explicit OLLAMA_BASE_URL still wins, with or without its /v1.
        ({"OLLAMA_BASE_URL": "http://gpu:11434/v1", "OLLAMA_URL": "http://other:11434"}, "http://gpu:11434/v1"),
        ({"OLLAMA_BASE_URL": "http://gpu:11434", "OLLAMA_URL": ""}, "http://gpu:11434/v1"),
    ],
)
def test_the_ollama_url_survives_an_empty_compose_variable(monkeypatch, env, expected):
    for name in _OLLAMA_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    assert _agent()._ollama_url == expected


def test_the_ollama_url_matches_the_one_the_egress_guard_knows(monkeypatch):
    # src/egress/context.py names the egress host by comparing the client's host
    # to _ollama_base_url(). A generator on a different URL is a host the guard
    # does not recognise, so the two must come from the same function.
    from src.utils.openai_client import _ollama_base_url

    for name in _OLLAMA_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("OLLAMA_BASE_URL", "")
    monkeypatch.setenv("OLLAMA_URL", "http://ollama-box:11434")

    assert _agent()._ollama_url == _ollama_base_url()


@pytest.mark.parametrize(
    "env, expected",
    [
        ({"LLM_MODEL": "", "OLLAMA_MODEL": ""}, "qwen2.5:7b"),
        ({"LLM_MODEL": "", "OLLAMA_MODEL": "llama3.1:8b"}, "llama3.1:8b"),
        ({"LLM_MODEL": "mistral:7b", "OLLAMA_MODEL": ""}, "mistral:7b"),
    ],
)
def test_the_ollama_model_survives_an_empty_compose_variable(monkeypatch, env, expected):
    for name in _OLLAMA_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    assert _agent()._ollama_model == expected


# --- Redis: the doc caches on a password-protected Redis -----------------------


def _doc_researcher():
    from src.agents.tool_generator.agents import doc_researcher as dr

    return dr, dr.DocResearcherAgent()


def _fetch_manager():
    if str(_TG_DIR) not in sys.path:
        sys.path.insert(0, str(_TG_DIR))
    from utils import fetch_manager as fm

    return fm, fm.FetchManager()


def _docs_telemetry():
    if str(_TG_DIR) not in sys.path:
        sys.path.insert(0, str(_TG_DIR))
    from utils import docs_telemetry as dt

    return dt, dt.DocsTelemetry()


_READERS = {
    "doc_researcher": _doc_researcher,
    "fetch_manager": _fetch_manager,
    "docs_telemetry": _docs_telemetry,
}


@pytest.mark.parametrize("reader", sorted(_READERS))
def test_a_doc_cache_connects_with_the_redis_password(monkeypatch, reader):
    for name in _REDIS_ENV:
        monkeypatch.delenv(name, raising=False)
    # The quickstart's shape: host and password, no REDIS_URL.
    monkeypatch.setenv("REDIS_HOST", "redis")
    monkeypatch.setenv("REDIS_PORT", "6379")
    monkeypatch.setenv("REDIS_DB", "0")
    monkeypatch.setenv("REDIS_PASSWORD", "s3cret-pw")

    module, instance = _READERS[reader]()
    seen = []

    async def _from_url(url, **_kw):
        seen.append(url)
        raise ConnectionError("stop here: the URL is what this test checks")

    monkeypatch.setattr(module, "redis", SimpleNamespace(from_url=_from_url))
    if hasattr(module, "REDIS_AVAILABLE"):
        monkeypatch.setattr(module, "REDIS_AVAILABLE", True)
    for flag in ("_cache_enabled", "_enabled"):
        if hasattr(instance, flag):
            setattr(instance, flag, True)

    assert asyncio.run(instance._get_redis()) is None  # degrades, never raises
    assert seen == ["redis://:s3cret-pw@redis:6379/0"]


@pytest.mark.parametrize("reader", sorted(_READERS))
def test_an_explicit_redis_url_still_wins(monkeypatch, reader):
    for name in _REDIS_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("REDIS_URL", "redis://:other@cache-a:6380/2")
    monkeypatch.setenv("REDIS_PASSWORD", "ignored")

    module, instance = _READERS[reader]()
    seen = []

    async def _from_url(url, **_kw):
        seen.append(url)
        raise ConnectionError("stop")

    monkeypatch.setattr(module, "redis", SimpleNamespace(from_url=_from_url))
    if hasattr(module, "REDIS_AVAILABLE"):
        monkeypatch.setattr(module, "REDIS_AVAILABLE", True)
    for flag in ("_cache_enabled", "_enabled"):
        if hasattr(instance, flag):
            setattr(instance, flag, True)

    asyncio.run(instance._get_redis())
    assert seen == ["redis://:other@cache-a:6380/2"]
