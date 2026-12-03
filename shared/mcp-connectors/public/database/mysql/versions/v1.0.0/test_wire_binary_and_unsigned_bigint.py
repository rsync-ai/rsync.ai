"""MySQL halves of two v0.3.0 type bugs found on the rel030 VM (2026-12-03).

- As a SOURCE, discovery typed BIGINT UNSIGNED from DATA_TYPE ("bigint", no
  "unsigned"), so the destination got a BIGINT column and every row with an id above
  2^63-1 went to the DLQ. Discovery now canonicalizes COLUMN_TYPE.
- As a DESTINATION, a source's wire-binary object ({"__binary_base64__": ...}) was
  bound as JSON text into a BLOB. It binds the source's bytes now.
Offline: a fake catalog answers discovery by SQL shape.
"""
import base64
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from connector import MysqlMCPServer, _canonical_mysql_type, _mysql_bind_value  # noqa: E402

RAW = bytes([0x00, 0xFF, 0x10, 0x80])
WIRE = {"__binary_base64__": base64.b64encode(RAW).decode("ascii")}

COLUMNS = [
    # (name, DATA_TYPE, COLUMN_TYPE)
    ("id", "bigint", "bigint unsigned"),
    ("legacy_id", "bigint", "bigint(20) unsigned"),
    ("qty", "int", "int(10) unsigned"),
    ("signed_id", "bigint", "bigint"),
    ("flag", "tinyint", "tinyint(1)"),
    ("price", "decimal", "decimal(12,4)"),
    ("status", "enum", "enum('a','b c')"),
    ("blob_col", "varbinary", "varbinary(16)"),
]


class Catalog:
    def __init__(self):
        self._rows = []

    def execute(self, sql, params=None):
        q = " ".join(sql.split())
        self._rows = []
        if "SELECT COUNT(*) AS cnt FROM information_schema.tables" in q:
            self._rows = [{"cnt": 1}]
        elif "TABLE_ROWS AS row_estimate" in q:
            self._rows = [{"name": "products", "schema_name": "shop", "row_estimate": 1}]
        elif "FROM information_schema.columns" in q:
            self._rows = [
                {"table_name": "products", "name": n, "data_type": dt,
                 "column_type": ct, "is_nullable": "NO"}
                for n, dt, ct in COLUMNS
            ]

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self):
        pass


class Conn:
    def __init__(self, cur):
        self.cur = cur

    def cursor(self, *a, **k):
        return self.cur

    def close(self):
        pass


def _discovered_types():
    s = MysqlMCPServer()
    conn = Conn(Catalog())
    s._get_connection = lambda config: conn
    s._get_cursor = lambda c, as_dict=True: c.cursor()
    out = s.discover_schema({"config": {"host": "h", "port": 3306, "user": "u",
                                        "password": "p", "database": "shop"}})
    (table,) = out["tables"]
    return {c["name"]: (c["type"], c["source_type"]) for c in table["columns"]}


def test_discovery_types_bigint_unsigned_as_decimal():
    types = _discovered_types()
    assert types["id"] == ("decimal", "bigint unsigned")
    assert types["legacy_id"] == ("decimal", "bigint(20) unsigned")


def test_discovery_keeps_every_other_canonical_type():
    types = _discovered_types()
    assert types["qty"][0] == "integer"
    assert types["signed_id"][0] == "integer"
    assert types["flag"][0] == "integer"
    assert types["price"][0] == "decimal"
    assert types["status"][0] == "string"
    assert types["blob_col"][0] == "binary"


def test_canonical_mysql_type_reads_unsigned():
    assert _canonical_mysql_type("bigint unsigned") == "decimal"
    assert _canonical_mysql_type("bigint") == "integer"


def test_wire_binary_binds_the_source_bytes_into_a_binary_column():
    assert _mysql_bind_value(WIRE, "binary") == RAW
    assert _mysql_bind_value(WIRE) == RAW


def test_wire_binary_into_a_text_column_is_base64_text():
    assert _mysql_bind_value(WIRE, "string") == WIRE["__binary_base64__"]


def test_an_ordinary_object_still_binds_as_json():
    assert _mysql_bind_value({"a": 1}, "json") == '{"a": 1}'
