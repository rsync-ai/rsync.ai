"""A source's wire-binary object reaches SQL Server as base64 text, not JSON.

Canonical binary is NVARCHAR(MAX) here (the CDC path writes the same base64 text).
v0.3.0 bound {"__binary_base64__": "<b64>"} as its JSON text (rel030 VM, 2026-12-03).
"""
import base64
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from connector import _mysql_bind_value  # noqa: E402  (SQL Server's own copy)

B64 = base64.b64encode(bytes([0x00, 0xFF, 0x10, 0x80])).decode("ascii")
WIRE = {"__binary_base64__": B64}


def test_wire_binary_binds_as_base64_text():
    assert _mysql_bind_value(WIRE, "binary") == B64
    assert _mysql_bind_value(WIRE) == B64


def test_an_ordinary_object_still_binds_as_json():
    assert _mysql_bind_value({"a": 1}, "json") == '{"a": 1}'
