"""A source's wire-binary object reaches Oracle as base64 text, not JSON.

Canonical binary is CLOB here (the CDC path writes the same base64 text). v0.3.0
bound {"__binary_base64__": "<b64>"} as its JSON text (rel030 VM, 2026-12-03). Both
bind helpers are covered: the shared-shape one and the Oracle-specific one.
"""
import base64
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from connector import _mysql_bind_value, _oracle_bind_value  # noqa: E402

B64 = base64.b64encode(bytes([0x00, 0xFF, 0x10, 0x80])).decode("ascii")
WIRE = {"__binary_base64__": B64}


def test_wire_binary_binds_as_base64_text():
    for bind in (_mysql_bind_value, _oracle_bind_value):
        assert bind(WIRE, "binary") == B64, bind.__name__
        assert bind(WIRE) == B64, bind.__name__


def test_an_ordinary_object_still_binds_as_json():
    for bind in (_mysql_bind_value, _oracle_bind_value):
        assert bind({"a": 1}, "json") == '{"a": 1}', bind.__name__
