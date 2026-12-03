"""The shared halves of two v0.3.0 type bugs a MySQL source found (rel030 VM, 2026-12-03).

1. Wire binary. The batch sources (mysql, mongodb, oracle, sqlserver) send a binary
   value as {"__binary_base64__": "<b64>"} (base_connector._json_safe). v0.3.0
   destinations bound that dict as JSON, so a Postgres BYTEA column held the bytes of
   the JSON text, not the source's bytes. unwrap_wire_binary is the one decoder every
   destination uses.
2. BIGINT UNSIGNED. It reaches 2^64-1, past int64. canonicalize_type stripped
   " unsigned" and called it "integer" -> a BIGINT column, so every row holding an id
   above 2^63-1 went to the DLQ. It is "decimal" now, like ClickHouse UInt64.
"""
from __future__ import annotations

import base64
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "public")))
from canonical_types import (  # noqa: E402
    WIRE_BINARY_KEY,
    canonicalize_type,
    unwrap_wire_binary,
)

RAW = bytes([0x00, 0xFF, 0x10, 0x80, 0x7B, 0x22])  # NUL, high bytes, and '{"'
B64 = base64.b64encode(RAW).decode("ascii")


def test_wire_binary_unwraps_to_the_source_bytes():
    assert WIRE_BINARY_KEY == "__binary_base64__"
    assert unwrap_wire_binary({WIRE_BINARY_KEY: B64}) == RAW


def test_wire_binary_as_text_is_the_base64_the_cdc_path_writes():
    assert unwrap_wire_binary({WIRE_BINARY_KEY: B64}, as_text=True) == B64


@pytest.mark.parametrize(
    "value",
    [
        {WIRE_BINARY_KEY: "!!not base64!!"},  # invalid base64 stays as the user's data
        {WIRE_BINARY_KEY: B64, "other": 1},  # a JSON object that happens to use the key
        {WIRE_BINARY_KEY: 123},
        {"a": 1},
        "plain text",
        RAW,
        None,
        [1, 2],
    ],
)
def test_anything_else_passes_through_unchanged(value):
    assert unwrap_wire_binary(value) is value
    assert unwrap_wire_binary(value, as_text=True) is value


@pytest.mark.parametrize("dialect", [None, "mysql"])
@pytest.mark.parametrize(
    "declared",
    ["bigint unsigned", "BIGINT UNSIGNED", "bigint(20) unsigned", "bigint(20) unsigned zerofill"],
)
def test_bigint_unsigned_is_decimal(declared, dialect):
    assert canonicalize_type(declared, dialect=dialect) == "decimal"


@pytest.mark.parametrize(
    "declared, canonical",
    [
        ("bigint", "integer"),
        ("bigint(20)", "integer"),
        ("int(10) unsigned", "integer"),  # max 2^32-1: fits int64
        ("mediumint unsigned", "integer"),
        ("tinyint(1)", "integer"),
        ("double unsigned", "number"),
        ("decimal(20,0) unsigned", "decimal"),
    ],
)
def test_narrower_unsigned_types_keep_their_canonical_type(declared, canonical):
    assert canonicalize_type(declared, dialect="mysql") == canonical


# --- The generated-connector template carries both fixes (CAPABILITIES §3) -------
# A database connector the generator writes is rendered from connector_database.py.j2,
# so the hand-curated fixes must be in the template too, or every generated connector
# brings both bugs back.
TEMPLATE = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "..", "..",
    "llm-service", "src", "agents", "tool_generator", "templates", "connector_database.py.j2",
))


def _template():
    with open(TEMPLATE, encoding="utf-8") as fh:
        return fh.read()


def test_template_imports_the_decoder_with_a_safe_fallback():
    src = _template()
    head = src[: src.index("except Exception:")]
    assert "unwrap_wire_binary" in head.split("from canonical_types import", 1)[1].split("\n", 1)[0]
    fallback = src[src.index("except Exception:"): src.index("except Exception:") + 1500]
    assert "def unwrap_wire_binary(v, *, as_text=False)" in fallback


def test_template_bind_value_unwraps_wire_binary_as_text():
    src = _template()
    start = src.index("def _mysql_bind_value(")
    body = src[start: src.index("\ndef ", start + 10)]
    assert "unwrap_wire_binary(v, as_text=True)" in body
    # the unwrap must run before the json branch, which would serialise the dict
    assert body.index("unwrap_wire_binary(") < body.index('if ct == "json"')


def test_template_mysql_discovery_keeps_bigint_unsigned():
    src = _template()
    start = src.index('_raw_dt = cr.get("data_type") or ""')
    block = src[start: start + 900]
    assert 'cr.get("column_type")' in block
    assert '"unsigned"' in block and '"bigint"' in block
