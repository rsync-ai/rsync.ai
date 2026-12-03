"""A source's wire-binary object reaches a Postgres BYTEA column as the source's bytes.

v0.3.0 (rel030 VM, 2026-12-03): a MySQL VARBINARY/BLOB column arrived as
{"__binary_base64__": "<b64>"} and _pg_bind_value json.dumps'd it, so BYTEA held the
bytes of that JSON text. Both load paths are covered: parameter binding and COPY.
"""
import base64
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from connector import _build_pg_copy_csv, _pg_bind_value  # noqa: E402

RAW = bytes([0x00, 0xFF, 0x10, 0x80])
B64 = base64.b64encode(RAW).decode("ascii")
WIRE = {"__binary_base64__": B64}


def test_wire_binary_binds_the_source_bytes_into_bytea():
    assert _pg_bind_value(WIRE, "binary") == RAW
    assert _pg_bind_value(WIRE) == RAW


def test_wire_binary_into_a_text_column_is_base64_text():
    assert _pg_bind_value(WIRE, "string") == B64


def test_copy_renders_the_source_bytes_as_a_bytea_hex_literal():
    csv_text = _build_pg_copy_csv([{"b": WIRE}], ["b"], {"b": "binary"})
    assert "\\x00ff1080" in csv_text
    assert "__binary_base64__" not in csv_text


def test_an_ordinary_object_still_binds_as_json():
    assert _pg_bind_value({"a": 1}, "json") == '{"a": 1}'
