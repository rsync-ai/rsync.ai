"""
Minimal JSON-RPC 2.0 client for a deployed MCP connector (:8000/mcp).

Used by the Tier-2 smoke driver to drive a live connector container the same way
the orchestrator does: ``tools/list`` to discover the connector's exact tool
names, then ``tools/call`` for ``test_connection`` / ``export`` with a
per-request ``config``.

Tool names are prefixed with the connector_type **verbatim** — including any
hyphen (``countries-gql_export``) — so callers must DISCOVER names rather than
assume an underscore-normalised prefix. :func:`find_tool` anchors on the
canonical ``_test_connection`` tool to recover the exact prefix.

Standard library only (``urllib``); safe to run inside the tool-generator
container with no extra deps.

VERSION: 1.0.0
"""

from __future__ import annotations

import json
import os
import urllib.request
from typing import Any, Dict, List, Optional

_CORE_ANCHOR = "_test_connection"


class JsonRpcError(RuntimeError):
    """A connector returned a JSON-RPC error object."""

    def __init__(self, code: Any, message: str, data: Any = None):
        super().__init__(f"JSON-RPC error {code}: {message}")
        self.code = code
        self.message = message
        self.data = data


# --- envelopes (pure) -----------------------------------------------------

def build_call_envelope(
    tool_name: str,
    config: Optional[Dict[str, Any]] = None,
    params: Optional[Dict[str, Any]] = None,
    request_id: int = 1,
) -> Dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {
            "name": tool_name,
            "arguments": {"config": config or {}, "params": params or {}},
        },
    }


def build_list_envelope(request_id: int = 1) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/list", "params": {}}


# --- discovery (pure) -----------------------------------------------------

def tool_names(list_response: Dict[str, Any]) -> List[str]:
    tools = (list_response or {}).get("result", {}).get("tools") or []
    return [t["name"] for t in tools if isinstance(t, dict) and t.get("name")]


def _connector_prefix(names: List[str]) -> str:
    """Recover the ``<connector_type>_`` prefix from the canonical
    ``_test_connection`` tool, falling back to the common prefix."""
    for name in names:
        if name.endswith(_CORE_ANCHOR):
            return name[: -len("test_connection")]  # keep trailing "_"
    return os.path.commonprefix(names) if names else ""


def find_tool(list_response: Dict[str, Any], suffix: str) -> Optional[str]:
    """Return the exact tool whose name is ``<prefix><suffix>`` (e.g. suffix
    ``"export"`` -> ``"countries-gql_export"``), or None. Matches the full
    trailing tool name, never a loose substring."""
    names = tool_names(list_response)
    prefix = _connector_prefix(names)
    target = f"{prefix}{suffix}"
    return target if target in names else None


# --- result parsing (pure) ------------------------------------------------

def parse_result(response: Dict[str, Any]) -> Dict[str, Any]:
    if isinstance(response, dict) and response.get("error"):
        err = response["error"]
        if isinstance(err, dict):
            raise JsonRpcError(err.get("code"), err.get("message", ""), err.get("data"))
        raise JsonRpcError(None, str(err))
    return (response or {}).get("result", {}) or {}


def extract_records(export_result: Dict[str, Any]) -> List[Any]:
    """Pull the row array out of an ``export`` result. Deployed REST/GraphQL
    connectors use ``ExportResult`` -> ``records``; DB/storage use ``data``;
    a few legacy shapes use ``rows``."""
    r = export_result or {}
    for key in ("records", "data", "rows"):
        val = r.get(key)
        if isinstance(val, list):
            return val
    return []


# --- network (stdlib) -----------------------------------------------------

def post(base_url: str, envelope: Dict[str, Any], timeout: float = 20.0) -> Dict[str, Any]:
    """POST a JSON-RPC envelope to ``<base_url>/mcp`` and return the parsed
    response dict."""
    url = base_url.rstrip("/") + "/mcp"
    body = json.dumps(envelope).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (trusted in-network host)
        return json.loads(resp.read().decode("utf-8"))


def list_tools(base_url: str, timeout: float = 20.0) -> Dict[str, Any]:
    return post(base_url, build_list_envelope(), timeout=timeout)


def call_tool(
    base_url: str,
    tool_name: str,
    config: Optional[Dict[str, Any]] = None,
    params: Optional[Dict[str, Any]] = None,
    timeout: float = 30.0,
) -> Dict[str, Any]:
    """Call a tool and return its ``result`` block (raises on JSON-RPC error)."""
    resp = post(base_url, build_call_envelope(tool_name, config, params), timeout=timeout)
    return parse_result(resp)
