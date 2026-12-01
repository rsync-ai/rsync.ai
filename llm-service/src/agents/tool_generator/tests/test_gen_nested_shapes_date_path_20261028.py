"""Response shapes and path params the generator read wrong (Upstox, 2026-10-28).

Bug class: the OpenAPI document says exactly where the records are and what a
path parameter means, and the generated connector ignores it. Found generating
Upstox from a hand-written document; each case exported 0 rows or no table:

* one object under a data key (``{"status": ..., "data": {...}}``) exported 0
  rows, or the whole envelope as the row. An array of strings inside the object
  (``exchanges: [string]``) made it look like a collection;
* records one level down under a name the generator does not know
  (``data.candles``) were not found;
* rows that are positional arrays (``[ts, open, high, low, close, volume, oi]``)
  had no column names, though OpenAPI 3.1 ``prefixItems`` titles name them;
* two date path params (``.../{to_date}/{from_date}``) were taken for an item
  id: the table needed ``from_date`` as a connection setting, so it was hidden,
  and a pipeline's ``since`` never reached the URL;
* the record's own ``x-primary-key: [instrument_key, timestamp]`` was dropped,
  and the instrument the rows belong to (a path setting) was not on the rows;
* an inline document that fails to parse fell back to probing the vendor's
  host over the network, then said no document was given.

The generated module is imported for real against the canonical
``base_connector.py``; the HTTP layer is a fake that serves made-up bodies.
"""
from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlparse

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

try:  # dual-convention import (rootdir=tool_generator vs rootdir=src)
    from agents.architect_rest import build_rest_spec
    from agents.discoverer import build_contract_from_spec
    from generator.builder import ConnectorBuilder
    from utils.openapi_discovery import parse_endpoints
except ImportError:
    from agents.tool_generator.agents.architect_rest import build_rest_spec
    from agents.tool_generator.agents.discoverer import build_contract_from_spec
    from agents.tool_generator.generator.builder import ConnectorBuilder
    from agents.tool_generator.utils.openapi_discovery import parse_endpoints

BASE_CONNECTOR = Path(__file__).resolve().parents[5] / "shared" / "mcp-connectors" / "base_connector.py"

_PROFILE = {"type": "object", "properties": {
    "email": {"type": "string"},
    "exchanges": {"type": "array", "items": {"type": "string"}},
    "user_id": {"type": "string"},
    "is_active": {"type": "boolean"},
}}
_HOLIDAY = {"type": "object", "properties": {
    "date": {"type": "string", "format": "date"},
    "description": {"type": "string"},
    "closed_exchanges": {"type": "array", "items": {"type": "string"}},
}}
_CANDLE = {
    "type": "array",
    "prefixItems": [
        {"title": "timestamp", "type": "string", "format": "date-time"},
        {"title": "open", "type": "number"},
        {"title": "high", "type": "number"},
        {"title": "low", "type": "number"},
        {"title": "close", "type": "number"},
        {"title": "volume", "type": "integer"},
        {"title": "Open Interest", "type": "number"},
    ],
    "items": False,
    "x-primary-key": ["instrument_key", "timestamp"],
}
_CANDLE_PATH = "/v3/historical-candle/{instrument_key}/{unit}/{interval}/{to_date}/{from_date}"
COLUMNS = ["timestamp", "open", "high", "low", "close", "volume", "open_interest"]
SETTINGS = ["instrument_key", "unit", "interval"]


def _ok(schema):
    return {"200": {"description": "ok", "content": {"application/json": {"schema": schema}}}}


def _path_param(name, **schema):
    return {"name": name, "in": "path", "required": True, "schema": {"type": "string", **schema}}


def _doc(version="3.1.0", candle=None):
    return {
        "openapi": version,
        "info": {"title": "Market", "version": "1"},
        "servers": [{"url": "https://api.market.test"}],
        "components": {
            "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}},
            "schemas": {"Profile": _PROFILE, "Holiday": _HOLIDAY, "Candle": candle or _CANDLE},
        },
        "security": [{"bearer": []}],
        "paths": {
            "/v2/user/profile": {"get": {"operationId": "getProfile", "responses": _ok({
                "type": "object", "properties": {
                    "status": {"type": "string"},
                    "data": {"$ref": "#/components/schemas/Profile"}}})}},
            "/v2/market/holidays": {"get": {"operationId": "getHolidays", "responses": _ok({
                "type": "object", "properties": {
                    "status": {"type": "string"},
                    "data": {"type": "array", "items": {"$ref": "#/components/schemas/Holiday"}}}})}},
            _CANDLE_PATH: {"get": {
                "operationId": "getCandles",
                "parameters": [
                    _path_param("instrument_key"),
                    _path_param("unit", enum=["minutes", "days"]),
                    _path_param("interval"),
                    _path_param("to_date", format="date"),
                    _path_param("from_date", format="date"),
                ],
                "responses": _ok({"type": "object", "properties": {
                    "status": {"type": "string"},
                    "data": {"type": "object", "properties": {
                        "candles": {"type": "array", "items": {"$ref": "#/components/schemas/Candle"}}}}}}),
            }},
        },
    }


def _hints(doc=None):
    eps = parse_endpoints(doc or _doc(), "openapi3")
    return {e.path: e for e in eps if e.method == "GET"}


def _rest_spec(doc=None):
    doc = doc or _doc()
    contract = asyncio.run(build_contract_from_spec(
        "market", openapi_spec=json.dumps(doc), base_url=doc["servers"][0]["url"]))
    assert contract is not None and contract.can_generate, getattr(contract, "refusal_reason", None)
    return build_rest_spec(contract)


def _resource(spec, fragment):
    return next(r for r in spec.resources if fragment in r.endpoint)


# ---------------------------------------------------------------------------
# 1. What the parser reads from the document
# ---------------------------------------------------------------------------

def test_one_object_under_a_data_key_is_the_record():
    rec = _hints()["/v2/user/profile"].record_hint
    assert rec.get("response_data_key") == "data"
    assert rec.get("record_is_object") is True
    assert rec.get("records_array") is False
    assert rec.get("id_field") == "user_id"


def test_a_list_under_a_data_key_is_still_a_list():  # control
    rec = _hints()["/v2/market/holidays"].record_hint
    assert rec.get("response_data_key") == "data"
    assert not rec.get("record_is_object")
    assert rec.get("records_array") is True


def test_records_one_level_down_under_any_name_are_found():
    rec = _hints()[_CANDLE_PATH].record_hint
    assert rec.get("response_data_key") == "data.candles"


def test_positional_rows_are_named_from_prefix_items_titles():
    rec = _hints()[_CANDLE_PATH].record_hint
    assert rec.get("record_columns") == COLUMNS
    assert rec.get("updated_field") == "timestamp"
    assert rec.get("records_array") is True


def test_positional_rows_without_titles_get_numbered_names():
    candle = {"type": "array", "minItems": 7, "maxItems": 7,
              "items": {"oneOf": [{"type": "string"}, {"type": "number"}]}}
    rec = _hints(_doc("3.0.3", candle))[_CANDLE_PATH].record_hint
    assert rec.get("record_columns") == [f"field_{i}" for i in range(1, 8)]
    assert not rec.get("updated_field")


def test_the_records_own_primary_key_is_kept():
    assert _hints()[_CANDLE_PATH].record_hint.get("primary_keys") == ["instrument_key", "timestamp"]


def test_two_date_path_params_are_a_date_range_not_an_item_id():
    pag = _hints()[_CANDLE_PATH].pagination_hint
    assert pag.get("date_range") == {"start": "from_date", "end": "to_date", "format": "date"}


def test_one_date_path_param_is_not_a_range():  # control
    doc = _doc()
    op = doc["paths"].pop(_CANDLE_PATH)
    op["get"]["parameters"] = [p for p in op["get"]["parameters"] if p["name"] != "to_date"]
    doc["paths"]["/v3/historical-candle/{instrument_key}/{unit}/{interval}/{from_date}"] = op
    hints = _hints(doc)
    assert not hints["/v3/historical-candle/{instrument_key}/{unit}/{interval}/{from_date}"].pagination_hint.get(
        "date_range")


# ---------------------------------------------------------------------------
# 2. What the architect makes of it
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def spec():
    return _rest_spec()


def test_a_date_range_resource_reads_from_since_with_no_paging(spec):
    r = _resource(spec, "historical-candle")
    assert r.date_range == {"start": "from_date", "end": "to_date", "format": "date"}
    assert r.pagination_type == "none"
    assert r.paging_undocumented is False
    assert r.incremental_param == "from_date"
    assert r.incremental_field == "timestamp"
    assert r.supports_incremental is True
    assert r.record_columns == COLUMNS
    assert r.primary_keys == ["instrument_key", "timestamp"]
    assert r.stamp_params == SETTINGS


def test_the_date_params_are_not_connection_settings(spec):
    names = [f["name"] if isinstance(f, dict) else f.name for f in spec.config_fields]
    assert set(SETTINGS) <= set(names)
    assert not {"from_date", "to_date"} & set(names)


def test_the_profile_resource_reads_the_object_under_data(spec):
    r = _resource(spec, "/user/profile")
    assert r.response_data_key == "data"
    assert r.record_is_object is True


def test_an_unshaped_resource_gets_none_of_the_new_settings(spec):  # control
    r = _resource(spec, "/market/holidays")
    assert r.date_range is None and r.record_columns is None
    assert r.stamp_params is None and r.primary_keys is None


# ---------------------------------------------------------------------------
# 3. The generated connector, run against a fake API
# ---------------------------------------------------------------------------

PROFILE = {"status": "success", "data": {
    "email": "someone@example.invalid", "exchanges": ["NSE", "BSE"], "user_id": "T01", "is_active": True}}
HOLIDAYS = {"status": "success", "data": [
    {"date": "2026-01-26", "description": "A", "closed_exchanges": ["NSE"]},
    {"date": "2026-03-03", "description": "B", "closed_exchanges": []}]}
CANDLES = {"status": "success", "data": {"candles": [
    ["2026-10-27T00:00:00+05:30", 100.0, 101.5, 99.5, 100.75, 12345, 0],
    ["2026-10-26T00:00:00+05:30", 99.0, 100.5, 98.5, 100.0, 11111, 0],
    ["2026-10-23T00:00:00+05:30", 98.0, 99.5, 97.5, 99.0, 10000, 0]]}}
CANDLE_CFG = {"access_token": "dummy", "instrument_key": "NSE_EQ|INE000000000", "unit": "days", "interval": "1"}


@pytest.fixture
def connector(tmp_path, monkeypatch, spec):
    base_spec = importlib.util.spec_from_file_location("base_connector", BASE_CONNECTOR)
    base = importlib.util.module_from_spec(base_spec)
    base_spec.loader.exec_module(base)
    monkeypatch.setitem(sys.modules, "base_connector", base)
    monkeypatch.setattr(sys, "path", list(sys.path))  # the module prepends its parent dir
    path = tmp_path / "market" / "connector.py"
    path.parent.mkdir()
    path.write_text(ConnectorBuilder().build(spec).code)
    mod_spec = importlib.util.spec_from_file_location("generated_market_connector", path)
    mod = importlib.util.module_from_spec(mod_spec)
    mod_spec.loader.exec_module(mod)
    cls = next(v for v in vars(mod).values()
               if isinstance(v, type) and issubclass(v, base.BaseMCPConnector) and v is not base.BaseMCPConnector)

    calls = []

    def fake_request(self, method, url, *, headers=None, params=None, json_data=None,
                     timeout=30.0, form_encoded=False):
        calls.append({"url": url, "params": dict(params or {})})
        path = urlparse(url).path
        if path == "/v2/user/profile":
            return True, 200, copy.deepcopy(PROFILE), {}
        if path == "/v2/market/holidays":
            return True, 200, copy.deepcopy(HOLIDAYS), {}
        if path.startswith("/v3/historical-candle/"):
            return True, 200, copy.deepcopy(CANDLES), {}
        return False, 404, {"error": "not found"}, {}

    monkeypatch.setattr(base.BaseMCPConnector, "_make_request_v2", fake_request)
    names = {fragment: _resource(spec, fragment).name
             for fragment in ("/user/profile", "/market/holidays", "historical-candle")}
    return cls, calls, names


def _today():
    return datetime.now(timezone.utc).date()


def test_export_of_one_object_under_data_is_one_row(connector):
    cls, _, names = connector
    out = cls().export({"config": {"access_token": "dummy"}, "object": names["/user/profile"]})
    assert out["success"] is True, out
    assert out["records"] == [PROFILE["data"]]


def test_export_of_a_list_under_data_is_unchanged(connector):  # control
    cls, _, names = connector
    out = cls().export({"config": {"access_token": "dummy"}, "object": names["/market/holidays"]})
    assert out["records"] == HOLIDAYS["data"]


def test_export_names_positional_rows_and_stamps_the_settings(connector):
    cls, _, names = connector
    out = cls().export({"config": dict(CANDLE_CFG), "object": names["historical-candle"]})
    assert out["success"] is True, out
    assert out["records"][0] == {
        **dict(zip(COLUMNS, CANDLES["data"]["candles"][0])),
        "instrument_key": "NSE_EQ|INE000000000", "unit": "days", "interval": "1"}
    assert len(out["records"]) == 3


def test_a_first_run_reads_the_last_365_days_up_to_today(connector):
    cls, calls, names = connector
    before = _today()
    cls().export({"config": dict(CANDLE_CFG), "object": names["historical-candle"]})
    after = _today()
    url, params = calls[-1]["url"], calls[-1]["params"]
    *_, to_date, from_date = urlparse(url).path.split("/")
    assert to_date in {before.isoformat(), after.isoformat()}
    assert from_date == (datetime.fromisoformat(to_date).date() - timedelta(days=365)).isoformat()
    assert "/days/1/" in url
    assert not {"from_date", "to_date"} & set(params), params


def test_since_is_the_start_of_the_range(connector):
    cls, calls, names = connector
    before = _today()
    out = cls().export({"config": dict(CANDLE_CFG), "object": names["historical-candle"],
                        "since": "2026-10-20"})
    after = _today()
    url, params = calls[-1]["url"], calls[-1]["params"]
    assert url.endswith(f"/{before.isoformat()}/2026-10-20") or url.endswith(f"/{after.isoformat()}/2026-10-20")
    assert not {"from_date", "to_date"} & set(params), params
    assert out["stats"]["watermark"] == {"field": "timestamp", "value": "2026-10-27T00:00:00+05:30"}


def test_a_timestamp_watermark_starts_the_range_on_its_day(connector):
    cls, calls, names = connector
    cls().export({"config": dict(CANDLE_CFG), "object": names["historical-candle"],
                  "since": "2026-10-27T00:00:00+05:30"})
    assert calls[-1]["url"].endswith("/2026-10-27")


def test_a_date_saved_on_the_connection_does_not_freeze_the_range(connector):
    cls, calls, names = connector
    cfg = dict(CANDLE_CFG, to_date="2026-01-01", from_date="2025-01-01")
    cls().export({"config": cfg, "object": names["historical-candle"], "since": "2026-10-20"})
    assert calls[-1]["url"].endswith("/2026-10-20")
    assert "/2026-01-01/" not in calls[-1]["url"]
    assert not {"from_date", "to_date"} & set(calls[-1]["params"])


def _discover(cls, config):
    conn = cls()
    conn.test_connection = lambda cfg: {"success": True}
    out = conn.discover_schema({"config": dict(config)})
    assert out["success"] is True, out
    return {t["name"]: t for t in out["tables"]}, {
        t["name"]: t["missing_settings"] for t in out["tables_needing_settings"]}


def test_discover_asks_for_the_settings_but_never_the_dates(connector):
    cls, _, names = connector
    tables, needing = _discover(cls, {"access_token": "dummy"})
    assert needing == {names["historical-candle"]: SETTINGS}
    assert names["/user/profile"] in tables


def test_discover_lists_named_columns_and_the_declared_key(connector):
    cls, calls, names = connector
    tables, needing = _discover(cls, CANDLE_CFG)
    candle = tables[names["historical-candle"]]
    assert [c["name"] for c in candle["columns"]] == COLUMNS + SETTINGS
    assert candle["primary_keys"] == ["instrument_key", "timestamp"]
    assert needing == {}
    probe = next(c for c in calls if "/historical-candle/" in c["url"])
    assert "{" not in probe["url"]


def test_discover_reads_the_columns_of_one_object_under_data(connector):
    cls, _, names = connector
    tables, _ = _discover(cls, {"access_token": "dummy"})
    cols = [c["name"] for c in tables[names["/user/profile"]]["columns"]]
    assert cols == ["email", "exchanges", "user_id", "is_active"]


# ---------------------------------------------------------------------------
# 4. An inline document that does not parse is refused, with no network
# ---------------------------------------------------------------------------

disc = sys.modules[build_contract_from_spec.__module__]  # whichever convention imported it


@pytest.mark.asyncio
@pytest.mark.parametrize("inline", ["{not: [valid", "title: not an openapi document\n"])
async def test_an_inline_document_that_does_not_parse_is_refused_without_the_network(monkeypatch, inline):
    from src.utils.spec_limits import SpecUnreadableError

    found = AsyncMock(side_effect=AssertionError("fell through to network discovery"))
    monkeypatch.setattr(disc, "discover_openapi_spec", found)
    with pytest.raises(SpecUnreadableError) as err:
        await disc._rest_probe(disc.GenerationContract(session_id="s-1", api_name="market"), None, None,
                               inline_spec=inline)
    assert err.value.status_code == 422
    assert err.value.code == "spec_unreadable"
    assert "could not be read" in err.value.message
    found.assert_not_awaited()
