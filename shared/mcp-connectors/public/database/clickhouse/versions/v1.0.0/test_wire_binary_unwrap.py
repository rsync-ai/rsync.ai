"""A source's wire-binary object reaches ClickHouse as base64 text, not JSON.

Canonical binary is String here and JSONEachRow cannot carry raw bytes, so the value
is the base64 text the CDC path writes. v0.3.0 inserted the JSON text of
{"__binary_base64__": "<b64>"} (rel030 VM, 2026-12-03).
"""
import base64
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from connector import ClickHouseMCPServer  # noqa: E402

B64 = base64.b64encode(bytes([0x00, 0xFF, 0x10, 0x80])).decode("ascii")
WIRE = {"__binary_base64__": B64}


def test_wire_binary_inserts_as_base64_text():
    assert ClickHouseMCPServer._json_for_insert(WIRE) == B64


def test_an_ordinary_object_still_inserts_as_json():
    assert ClickHouseMCPServer._json_for_insert({"a": 1}) == '{"a": 1}'
