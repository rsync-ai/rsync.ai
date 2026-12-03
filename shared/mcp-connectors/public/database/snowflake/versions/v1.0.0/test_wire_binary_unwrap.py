"""A source's wire-binary object reaches a Snowflake BINARY column as the source's bytes.

v0.3.0 json.dumps'd {"__binary_base64__": "<b64>"} (rel030 VM, 2026-12-03).
"""
import base64
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from connector import SnowflakeMCPServer  # noqa: E402

RAW = bytes([0x00, 0xFF, 0x10, 0x80])
WIRE = {"__binary_base64__": base64.b64encode(RAW).decode("ascii")}


def test_wire_binary_coerces_to_the_source_bytes():
    assert SnowflakeMCPServer._coerce(WIRE) == RAW


def test_an_ordinary_object_still_coerces_to_json():
    assert SnowflakeMCPServer._coerce({"a": 1}) == '{"a": 1}'
