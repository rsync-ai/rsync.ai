"""The connector generator's agents use the model and provider the stack is set to.

They did not. ``BaseAgent`` read RSYNC_TOOL_GENERATOR_MODEL, then the Azure
deployment, then its own "gpt-4o", and Ollama read only OLLAMA_MODEL, so the
LLM_MODEL every other part of llm-service honours (``get_default_model``) never
reached connector generation. And ``_detect_llm_provider`` knew no "groq": with
LLM_PROVIDER=groq it fell through to auto-detect and generated connectors on
Ollama, or on OpenAI when a key was set, while the rest of the stack used Groq.

base.py reads the environment when it is loaded, so each test sets it and then
loads the file fresh (the same direct load as test_json_parsing.py, which keeps
agents/__init__.py out of it).
"""

import asyncio
import importlib.util
from pathlib import Path

import pytest

_BASE = Path(__file__).parent.parent / "agents" / "base.py"

_ENV = (
    "LLM_PROVIDER",
    "LLM_MODEL",
    "RSYNC_TOOL_GENERATOR_MODEL",
    "OLLAMA_MODEL",
    "OPENAI_API_KEY",
    "OPENAI_API_KEY_SOURCE",
    "OPENAI_BASE_URL",
    "AZURE_OPENAI_ENDPOINT",
    "AZURE_OPENAI_API_KEY",
    "AZURE_OPENAI_DEPLOYMENT",
    "GROQ_API_KEY",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)


def _agent():
    spec = importlib.util.spec_from_file_location("tool_generator_agents_base_model_test", _BASE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[attr-defined]

    class DummyAgent(module.BaseAgent):
        async def execute(self, **kwargs):
            raise NotImplementedError

    return DummyAgent("Dummy")


@pytest.mark.parametrize(
    "provider_env",
    [
        {"LLM_PROVIDER": "openai", "OPENAI_API_KEY": "sk-proj-model-test-0123456789"},
        {
            "LLM_PROVIDER": "azure",
            "AZURE_OPENAI_ENDPOINT": "https://example-resource.openai.azure.com",
            "AZURE_OPENAI_API_KEY": "azure-key-model-test-0123456789",
            "AZURE_OPENAI_DEPLOYMENT": "my-gpt4o-deployment",
        },
    ],
    ids=["openai", "azure"],
)
def test_the_agents_follow_llm_model(monkeypatch, provider_env):
    for name, value in provider_env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("LLM_MODEL", "gpt-4.1-mini")

    assert _agent()._default_model == "gpt-4.1-mini"


def test_the_tool_generator_override_still_wins_over_llm_model(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-model-test-0123456789")
    monkeypatch.setenv("LLM_MODEL", "gpt-4.1-mini")
    monkeypatch.setenv("RSYNC_TOOL_GENERATOR_MODEL", "gpt-4.1")

    assert _agent()._default_model == "gpt-4.1"


def test_control_without_llm_model_the_agents_keep_their_default(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-model-test-0123456789")

    agent = _agent()
    assert agent._default_model == agent.DEFAULT_MODEL


def test_ollama_follows_llm_model_before_ollama_model(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("LLM_MODEL", "llama3.1:8b")
    monkeypatch.setenv("OLLAMA_MODEL", "qwen2.5:7b")

    assert _agent()._ollama_model == "llama3.1:8b"


def test_control_ollama_without_llm_model_reads_ollama_model(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("OLLAMA_MODEL", "qwen2.5:7b")

    assert _agent()._ollama_model == "qwen2.5:7b"


def test_groq_generates_on_groq(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "groq")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_model_test_0123456789")
    # A stray OpenAI key must not pull generation to OpenAI.
    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-model-test-0123456789")

    agent = _agent()

    assert agent._llm_provider == "groq"
    assert asyncio.run(agent._get_async_llm_client()).base_url.host == "api.groq.com"
    # "gpt-4o" is not a Groq model; the default is the one get_default_model names.
    assert agent._default_model == "llama-3.3-70b-versatile"


@pytest.mark.parametrize("base_url", ["", "  "], ids=["empty", "blank"])
def test_an_empty_openai_base_url_still_goes_to_openai(monkeypatch, base_url):
    # Compose passes OPENAI_BASE_URL through as "" when it is unset. An empty
    # value was skipped, so the SDK read the variable itself and took "" as the
    # address. Same bug as src/utils/openai_client.py's factories
    # (tests/test_llm_placeholder_keys.py).
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-model-test-0123456789")
    monkeypatch.setenv("OPENAI_BASE_URL", base_url)

    agent = _agent()

    assert asyncio.run(agent._get_async_llm_client()).base_url.host == "api.openai.com"


def test_groq_follows_llm_model(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "groq")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_model_test_0123456789")
    monkeypatch.setenv("LLM_MODEL", "llama-3.1-8b-instant")

    assert _agent()._default_model == "llama-3.1-8b-instant"
