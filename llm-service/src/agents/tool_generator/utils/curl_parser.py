"""Deterministic curl → minimal OpenAPI 3.0 converter.

A non-technical user rarely has an OpenAPI spec on hand, but API docs almost
always show a `curl` example. Converting that curl into a 1-path OpenAPI spec
lets the existing spec-first discovery path build a correct contract with ZERO
LLM guessing — the endpoint, base URL, HTTP method, and auth scheme all come
straight from the user's pasted command.

This is the P0 "paste a curl" escape hatch: when discovery can't resolve an API
by name/docs, the user copies any example request from the docs and we turn it
into a real (if minimal) contract.

VERSION: 1.0.0
"""
from __future__ import annotations

import json
import logging
import re
import shlex
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
_DATA_FLAGS = {"-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "--json"}


def _split_header(raw: str) -> Optional[Tuple[str, str]]:
    """'Authorization: Bearer x' -> ('Authorization', 'Bearer x')."""
    if ":" not in raw:
        return None
    name, _, value = raw.partition(":")
    name = name.strip()
    value = value.strip()
    return (name, value) if name else None


def parse_curl(curl_command: str) -> Optional[Dict[str, Any]]:
    """Tokenize a curl command into {method, url, headers, has_body}.

    Returns None when the command isn't a recognizable curl with a URL.
    Best-effort + tolerant of shell line-continuations and a leading prompt.
    """
    if not curl_command or "curl" not in curl_command:
        return None
    # Collapse line-continuations so shlex sees one logical command.
    text = curl_command.replace("\\\r\n", " ").replace("\\\n", " ").strip()
    try:
        tokens = shlex.split(text)
    except ValueError as e:  # unbalanced quotes etc.
        logger.debug("curl parse: shlex failed: %s", e)
        return None
    if not tokens:
        return None
    # Tolerate a leading "$" prompt or other noise before "curl".
    if tokens[0] != "curl":
        if "curl" in tokens:
            tokens = tokens[tokens.index("curl"):]
        else:
            return None

    method: Optional[str] = None
    url: Optional[str] = None
    headers: Dict[str, str] = {}
    has_body = False

    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("-X", "--request"):
            i += 1
            if i < len(tokens):
                method = tokens[i].upper()
        elif tok in ("-H", "--header"):
            i += 1
            if i < len(tokens):
                hv = _split_header(tokens[i])
                if hv:
                    headers[hv[0]] = hv[1]
        elif tok in _DATA_FLAGS:
            has_body = True
            i += 1  # skip the payload token
        elif tok in ("-u", "--user"):
            i += 1
            headers.setdefault("Authorization", "Basic <credentials>")
        elif tok in ("--url",):
            i += 1
            if i < len(tokens):
                url = tokens[i]
        elif tok.startswith("http://") or tok.startswith("https://"):
            url = tok
        # All other flags (-s, -L, --compressed, -o, …) are ignored.
        i += 1

    if not url:
        return None
    method = method or ("POST" if has_body else "GET")
    if method not in _METHODS:
        method = "GET"
    return {"method": method, "url": url, "headers": headers, "has_body": has_body}


def _auth_scheme(headers: Dict[str, str]) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Map curl headers to an OpenAPI securityScheme (name, object)."""
    lower = {k.lower(): v for k, v in headers.items()}
    auth = lower.get("authorization", "")
    if auth.lower().startswith("bearer"):
        return "bearerAuth", {"type": "http", "scheme": "bearer"}
    if auth.lower().startswith("basic"):
        return "basicAuth", {"type": "http", "scheme": "basic"}
    for hk in headers:
        if hk.lower() in ("x-api-key", "api-key", "apikey", "x-auth-token", "x-access-token"):
            return "apiKeyAuth", {"type": "apiKey", "in": "header", "name": hk}
    if auth:
        # Unknown Authorization style → treat as an apiKey header.
        return "apiKeyAuth", {"type": "apiKey", "in": "header", "name": "Authorization"}
    return None, None


def _operation_id(method: str, path: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", path).strip("_") or "root"
    return f"{method.lower()}_{slug}"


def curl_to_openapi(curl_command: str) -> Optional[Dict[str, Any]]:
    """Convert a curl command to a minimal OpenAPI 3.0 dict, or None on failure."""
    parsed = parse_curl(curl_command)
    if not parsed:
        return None
    u = urlparse(parsed["url"])
    if u.scheme not in ("http", "https") or not u.netloc:
        return None
    base_url = f"{u.scheme}://{u.netloc}"
    path = u.path or "/"
    method = parsed["method"].lower()

    sec_name, sec_obj = _auth_scheme(parsed["headers"])

    operation: Dict[str, Any] = {
        "summary": f"{parsed['method']} {path}",
        "operationId": _operation_id(parsed["method"], path),
        "responses": {"200": {"description": "OK"}},
    }
    if sec_name:
        operation["security"] = [{sec_name: []}]

    spec: Dict[str, Any] = {
        "openapi": "3.0.0",
        "info": {"title": u.netloc, "version": "1.0.0"},
        "servers": [{"url": base_url}],
        "paths": {path: {method: operation}},
    }
    if sec_name and sec_obj:
        spec["components"] = {"securitySchemes": {sec_name: sec_obj}}
    return spec


def curl_to_openapi_json(curl_command: str) -> Optional[str]:
    """Convenience: curl → OpenAPI 3.0 JSON string (or None)."""
    spec = curl_to_openapi(curl_command)
    return json.dumps(spec) if spec is not None else None
