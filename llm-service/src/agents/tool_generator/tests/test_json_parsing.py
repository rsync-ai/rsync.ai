"""
Tests for tolerant JSON parsing in BaseAgent.parse_json_response.
"""

import os
import sys
import pytest
import importlib.util
from pathlib import Path

# Add parent directory for imports (matches existing test style)
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

def _load_base_agent_class():
    """
    Load BaseAgent directly from file to avoid importing agents/__init__.py,
    which assumes package execution context.
    """
    base_path = Path(__file__).parent.parent / "agents" / "base.py"
    spec = importlib.util.spec_from_file_location("tool_generator_agents_base", base_path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)  # type: ignore[attr-defined]
    return module.BaseAgent


BaseAgent = _load_base_agent_class()


class DummyAgent(BaseAgent):
    async def execute(self, **kwargs):
        raise NotImplementedError


def test_json_parse_trailing_commas():
    agent = DummyAgent("Dummy")
    assert agent.parse_json_response('{"key": "value",}') == {"key": "value"}


def test_json_parse_with_single_line_comments():
    agent = DummyAgent("Dummy")
    text = """
    {
      // This is a comment
      "key": "value"
    }
    """
    assert agent.parse_json_response(text) == {"key": "value"}


def test_json_parse_with_multiline_comments():
    agent = DummyAgent("Dummy")
    text = """
    {
      /* comment block */
      "key": "value"
    }
    """
    assert agent.parse_json_response(text) == {"key": "value"}


def test_json_parse_markdown_wrapper():
    agent = DummyAgent("Dummy")
    text = """
```json
{"key": "value"}
```
    """
    assert agent.parse_json_response(text) == {"key": "value"}


def test_json_parse_python_literal_single_quotes():
    agent = DummyAgent("Dummy")
    assert agent.parse_json_response("{'key': 'value'}") == {"key": "value"}


def test_json_parse_unquoted_keys_simple():
    agent = DummyAgent("Dummy")
    assert agent.parse_json_response("{key: \"value\"}") == {"key": "value"}


def test_yaml_parse_fallback_with_leading_noise():
    agent = DummyAgent("Dummy")
    text = """
Sure — here's the structured output:

api_name: freshdesk
display_name: Freshdesk
base_url: https://example.com
auth:
  type: bearer
endpoints:
  - path: /tickets
    methods: [GET]
    description: List tickets
"""
    parsed = agent.parse_json_response(text)
    assert parsed["api_name"] == "freshdesk"


