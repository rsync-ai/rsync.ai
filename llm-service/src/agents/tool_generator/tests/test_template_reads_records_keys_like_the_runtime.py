"""A generated connector reads its records key the way the runtime paginator does.

The template walked a ``response_data_key`` as dots only, in two places: column
discovery (``_extract_first_row``) and each resource's export. The paginator in
``base_connector.py`` tries the literal key first (a key may hold a dot), then the
dots (#1420). A key like ``a.b`` therefore named one array to discovery and another
to the run. Both template readers now call ``base_connector.resolve_key_path``.

Bug class: two readers of one records key that disagree. The generated module is
imported for real, against the canonical ``base_connector.py``.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

try:  # dual-convention import (rootdir=tool_generator vs rootdir=src)
    from agents.architect_rest import build_rest_spec
    from agents.discoverer import build_contract_from_spec
    from generator.builder import ConnectorBuilder
except ImportError:
    from agents.tool_generator.agents.architect_rest import build_rest_spec
    from agents.tool_generator.agents.discoverer import build_contract_from_spec
    from agents.tool_generator.generator.builder import ConnectorBuilder

BASE_CONNECTOR = Path(__file__).resolve().parents[5] / "shared" / "mcp-connectors" / "base_connector.py"

ROWS = [{"id": "a1", "name": "Nina"}]
NESTED = [{"id": "n1", "name": "Nested"}]

_ARTIST = {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}}}
_OPENAPI = {
    "openapi": "3.0.3",
    "info": {"title": "Music", "version": "1"},
    "servers": [{"url": "https://api.music.test/v1"}],
    "components": {"securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}},
    "security": [{"bearer": []}],
    "paths": {"/artists": {"get": {
        "operationId": "listArtists",
        "responses": {"200": {"description": "ok", "content": {"application/json": {"schema": {
            "type": "object", "properties": {"artists": {"type": "object", "properties": {
                "items": {"type": "array", "items": _ARTIST}}}}}}}}},
    }}},
}


def _generated_code() -> str:
    contract = asyncio.run(build_contract_from_spec(
        "music", openapi_spec=json.dumps(_OPENAPI), base_url=_OPENAPI["servers"][0]["url"]))
    assert contract is not None and contract.can_generate, getattr(contract, "refusal_reason", None)
    return ConnectorBuilder().build(build_rest_spec(contract)).code


def _connector_class(tmp_path, monkeypatch, code: str):
    """Import the generated module with the canonical base_connector."""
    spec = importlib.util.spec_from_file_location("base_connector", BASE_CONNECTOR)
    base = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(base)
    monkeypatch.setitem(sys.modules, "base_connector", base)
    monkeypatch.setattr(sys, "path", list(sys.path))  # the module prepends its parent dir
    path = tmp_path / "music" / "connector.py"
    path.parent.mkdir()
    path.write_text(code)
    spec = importlib.util.spec_from_file_location("generated_music_connector", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return next(v for v in vars(mod).values()
                if isinstance(v, type) and issubclass(v, base.BaseMCPConnector) and v is not base.BaseMCPConnector)


def test_discovery_reads_a_literal_dotted_key_first_then_the_nested_path(tmp_path, monkeypatch):
    cls = _connector_class(tmp_path, monkeypatch, _generated_code())
    first_row = cls._extract_first_row
    assert first_row(None, {"artists": {"items": ROWS}}, "artists.items") == ROWS[0]
    assert first_row(None, {"a.b": ROWS, "a": {"b": NESTED}}, "a.b") == ROWS[0]
    assert first_row(None, {"a": {"b": NESTED}}, "a.b") == NESTED[0]


def test_every_records_key_reader_in_the_template_is_the_runtimes():
    code = _generated_code()
    assert re.search(r"data_key\.split\(", code) is None, (
        "the generated connector walks a records key by hand; use resolve_key_path "
        "so it reads the key the way base_connector's paginator does")
    assert len(re.findall(r"\bresolve_key_path\((?:body|data), ", code)) >= 2
