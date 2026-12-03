#!/usr/bin/env python3
"""A pymongo error reaches the user as its own message, not the driver's dump.

v0.3.0 release test: Test connection with a wrong MongoDB password showed
"Authentication failed., full error: {'ok': 0.0, 'errmsg': ..., 'code': 18, ...}".
pymongo's ``str()`` of an OperationFailure appends the whole server reply, and of
a ServerSelectionTimeoutError the whole topology description; the connector passed
``str(e)`` through.

The class: a driver exception's ``str()`` used as the user-facing error. For a
BulkWriteError the appended reply carries each rejected document (``op``), so the
same pass-through put row values into an error message. Every ``str(e)`` that can
hold a driver error now goes through ``_driver_error_text``: the server's
``errmsg``, else the text before the driver's appendix, and for a bulk write only
the count and first error code. A wrong password is also named as one
(``error_code: auth_failed``), worded so the healer's auth rule matches it.

Run: python3 -m pytest test_driver_error_text.py -q
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

import connector as mg  # noqa: E402
import _mongo_fakes  # noqa: E402

from pymongo.errors import BulkWriteError, OperationFailure, ServerSelectionTimeoutError  # noqa: E402

CFG = {"config": {"host": "localhost", "port": 27017, "database": "appdb",
                  "user": "u", "password": "p"}}

_AUTH = OperationFailure("Authentication failed.", 18, {
    "ok": 0.0, "errmsg": "Authentication failed.", "code": 18, "codeName": "AuthenticationFailed"})


def test_a_wrong_password_is_named_as_an_auth_failure_without_the_reply_dump():
    s, _ = _mongo_fakes.make_connector(mg, ping_error=_AUTH)
    out = s.test_connection(CFG)
    assert out["success"] is False, out
    assert "full error" not in out["error"] and "codeName" not in out["error"], (
        "the driver's reply dict reaches the user: " + out["error"])
    assert "authentication failed" in out["error"].lower(), out
    assert out.get("error_code") == "auth_failed", out


def test_another_server_refusal_keeps_its_message_and_drops_the_dump():
    e = OperationFailure("not authorized on admin to execute command { ping: 1 }", 13, {
        "ok": 0.0, "errmsg": "not authorized on admin to execute command { ping: 1 }",
        "code": 13, "codeName": "Unauthorized", "$clusterTime": {"signature": {"hash": b"x" * 20}}})
    s, _ = _mongo_fakes.make_connector(mg, ping_error=e)
    out = s.test_connection(CFG)
    assert out["success"] is False, out
    assert "not authorized" in out["error"], out
    assert "full error" not in out["error"] and "clusterTime" not in out["error"], out
    assert "error_code" not in out or out["error_code"] != "auth_failed", out


def test_an_unreachable_host_keeps_the_reason_and_drops_the_topology_dump():
    e = ServerSelectionTimeoutError(
        "db.example.com:27017: [Errno 111] Connection refused (configured timeouts: socketTimeoutMS: "
        "20000.0ms, connectTimeoutMS: 20000.0ms), Timeout: 5.0s, Topology Description: "
        "<TopologyDescription id: 1, topology_type: Unknown, servers: [" + "x" * 2000 + "]>")
    s, _ = _mongo_fakes.make_connector(mg, ping_error=e)
    out = s.test_connection(CFG)
    assert out["success"] is False, out
    assert "Connection refused" in out["error"], out  # the healer's transient rule keys on this
    assert "Topology Description" not in out["error"], out
    assert len(out["error"]) < 600, len(out["error"])


def test_a_refused_bulk_write_never_quotes_the_rejected_document():
    secret = "4111-1111-1111-1111"
    err = BulkWriteError({"writeErrors": [{"index": 0, "code": 121, "errmsg": "Document failed validation",
                                           "op": {"_id": 7, "card": secret}}], "nInserted": 0})
    s, client = _mongo_fakes.make_connector(mg)
    coll = client["appdb"]["users"]

    def refuse(ops, ordered=True, **kw):
        raise err
    coll.bulk_write = refuse
    out = s.upsert_data({**CFG, "table": "users", "data": [{"_id": 7, "card": secret}]})
    assert out["success"] is False, out
    assert secret not in str(out), "a row value reached the error message: " + str(out)
    assert "121" in out["error"], out


def test_a_plain_exception_text_is_unchanged():
    assert mg._driver_error_text(ValueError("Missing 'collection'/'table' parameter")) == (
        "Missing 'collection'/'table' parameter")
