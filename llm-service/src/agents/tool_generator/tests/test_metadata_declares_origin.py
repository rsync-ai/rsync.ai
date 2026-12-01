"""
The tool generator's metadata.json must declare its origin: ``"source"``.

The fast path set ``spec.source = "generated"`` but metadata.json.j2 never
rendered it, so every generated connector shipped with no ``source`` key. The
api-gateway then inferred the origin from ``qa_metadata.generated_at`` — a key
this template never writes (it writes ``generated_at`` at the top level) — and
listed github-rest, notion-rest, stripe and widgets-graphql as ``built_in``,
which also suppressed their confidence chip.

Bug class: a reader looks for a field where the writer does not put it. This
file pins the writer; api-gateway's tools_source_test.go pins the reader
against the same shape, and shared/mcp-connectors/tests/
test_connector_declares_origin.py pins every shipped connector.

VERSION: 1.0.0
"""

from __future__ import annotations

import json
import os
import sys

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from schemas.spec import (
    AuthConfig,
    AuthType,
    ConnectorCategory,
    ConnectorSpec,
    OperationConfig,
    OperationType,
    Protocol,
)


def _render(spec: ConnectorSpec) -> dict:
    from generator.builder import ConnectorBuilder

    template = ConnectorBuilder().env.get_template("metadata.json.j2")
    spec.__dict__["connector_type"] = spec.name
    return json.loads(template.render(spec=spec, generation_timestamp="2026-05-10T00:00:00Z"))


def _spec(**overrides) -> ConnectorSpec:
    return ConnectorSpec(
        name="acme",
        display_name="Acme",
        category=ConnectorCategory.API_SAAS,
        protocol=Protocol.REST,
        base_url="https://api.acme.com",
        auth=AuthConfig(type=AuthType.BEARER),
        operations=[
            OperationConfig(name="test_connection", type=OperationType.CORE),
            OperationConfig(name="validate_config", type=OperationType.CORE),
            OperationConfig(name="discover_schema", type=OperationType.CORE),
            OperationConfig(name="get_capabilities", type=OperationType.CORE),
            OperationConfig(name="export", type=OperationType.SOURCE),
        ],
        **overrides,
    )


def test_generated_connector_declares_generated_origin():
    """A spec with no explicit source still renders ``"source": "generated"``.

    Anything this template writes was written by the tool generator, so the
    default is not a guess — and a reader never has to infer it.
    """
    meta = _render(_spec())
    assert meta["source"] == "generated"
    # The timestamp stays where it always was; the gateway's fallback for
    # connectors generated before this fix reads it from here.
    assert meta["generated_at"] == "2026-05-10T00:00:00Z"


def test_explicit_source_is_rendered_verbatim():
    meta = _render(_spec(source="partner"))
    assert meta["source"] == "partner"
