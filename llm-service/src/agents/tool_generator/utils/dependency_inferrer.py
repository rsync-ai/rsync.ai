"""
Dependency Inferrer + Normalizer (Fail-Closed)
=============================================
We want generated connectors to be:
- buildable in a minimal base image (e.g. python:3.13-slim)
- deterministic (same inputs -> same requirements list)
- safe (do not blindly trust arbitrary package names from docs/LLM)

We treat Context7 documentation as a *hint*, not a source of truth.
Only dependencies that match a small curated allowlist (module->pip requirement mapping)
are accepted automatically.
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, List, Optional, Set

# -----------------------------------------------------------------------------
# Allowlisted mappings (module/import name -> pip requirement string)
# Keep this tight: only packages that are commonly used and known to install cleanly
# in slim images without extra OS deps.
# -----------------------------------------------------------------------------

_MODULE_TO_REQUIREMENT: Dict[str, str] = {
    # HTTP
    "requests": "requests>=2.28.0",
    "httpx": "httpx>=0.25.0",

    # Cloud storage
    "boto3": "boto3>=1.26.0",
    "botocore": "boto3>=1.26.0",

    # Databases (pure-python or widely-compatible wheels)
    "pymysql": "PyMySQL==1.1.3",
    "psycopg2": "psycopg2-binary>=2.9.0",
    "oracledb": "oracledb>=1.2.0",
    "pymongo": "pymongo>=4.0.0",
    "redis": "redis>=5.0.0",
    "cassandra": "cassandra-driver>=3.29.0",
    "cassandra.cluster": "cassandra-driver>=3.29.0",
    "elasticsearch": "elasticsearch>=8.0.0",
}

# Names we should *never* include automatically (frequently breaks docker builds).
_DISALLOWED_REQUIREMENT_NAMES: Set[str] = {
    # Requires Oracle Instant Client / native libs; prefer `oracledb` thin mode.
    "cx_oracle",
}

_REQ_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*")


def _normalize_key(s: str) -> str:
    return (s or "").strip().lower().replace("-", "_")


def _extract_req_name(req: str) -> str:
    """
    Best-effort parse of requirement 'name' from a requirements.txt style string.
    """
    if not req:
        return ""
    s = str(req).strip()
    if not s or s.startswith("#"):
        return ""
    # Strip trailing comment
    if "#" in s:
        s = s.split("#", 1)[0].strip()
    m = _REQ_NAME_RE.match(s)
    if not m:
        return ""
    return _normalize_key(m.group(0))


def infer_python_dependencies_from_documentation(documentation: Optional[str]) -> List[str]:
    """
    Infer *safe* python dependencies from documentation text.

    This is intentionally fail-closed: only returns packages from `_MODULE_TO_REQUIREMENT`.
    """
    if not documentation:
        return []

    doc = str(documentation)
    inferred: Set[str] = set()

    # 1) Parse pip install snippets (common in Context7 docs)
    # Examples:
    # - pip install boto3
    # - python -m pip install --upgrade oracledb
    pip_re = re.compile(
        r"(?:^|[\r\n])\s*(?:python\s+-m\s+pip|pip3?|pip)\s+install\b[^\r\n]*",
        re.IGNORECASE,
    )
    for line in pip_re.findall(doc):
        # Keep only the portion after 'install'
        try:
            tail = re.split(r"\binstall\b", line, maxsplit=1, flags=re.IGNORECASE)[1]
        except Exception:
            continue
        tail = tail.replace("\\", " ")
        parts = re.split(r"\s+", tail.strip())
        for p in parts:
            if not p or p.startswith("-"):
                continue
            # stop on shell operators
            if p in {"&&", "||", "|", ";"}:
                break
            token = p.strip(" ,;\"'`()")
            key = _normalize_key(token)
            # allow module->pip mapping (ex: 'psycopg2' -> psycopg2-binary)
            req = _MODULE_TO_REQUIREMENT.get(key)
            if req:
                inferred.add(req)

    # 2) Parse python import snippets
    # Examples:
    # - import boto3
    # - from mysql.connector import connect
    import_re = re.compile(r"^\s*(?:from|import)\s+([a-zA-Z0-9_\.]+)", re.MULTILINE)
    for m in import_re.finditer(doc):
        mod = (m.group(1) or "").strip()
        if not mod:
            continue
        full = _normalize_key(mod.replace(".", "."))
        root = _normalize_key(mod.split(".", 1)[0])

        for candidate in (full, root):
            req = _MODULE_TO_REQUIREMENT.get(candidate)
            if req:
                inferred.add(req)
                break

    return sorted(inferred)


def normalize_python_dependencies(
    *,
    connector_name: str,
    category: str,
    deps: Iterable[str],
) -> List[str]:
    """
    Normalize and sanitize dependency list.

    - Drops disallowed/broken packages (e.g. cx_Oracle)
    - Canonicalizes common mistakes (e.g. psycopg2 -> psycopg2-binary)
    - Ensures required safe driver deps for known DB families (oracle -> oracledb)
    """
    name_norm = _normalize_key(connector_name)
    cat_norm = _normalize_key(category)

    out: Set[str] = set()

    for dep in deps or []:
        s = str(dep).strip()
        if not s:
            continue

        dep_name = _extract_req_name(s)
        if not dep_name:
            continue

        # Blocklisted deps
        if dep_name in _DISALLOWED_REQUIREMENT_NAMES:
            continue

        # Canonicalize common DB driver mistakes
        if dep_name == "psycopg2":
            s = "psycopg2-binary>=2.9.0"
            dep_name = "psycopg2_binary"

        if dep_name in {"mysql.connector", "mysql_connector", "pymysql"}:
            s = "PyMySQL==1.1.3"
            dep_name = "pymysql"

        # Another common alias
        if dep_name == "psycopg2_binary":
            s = "psycopg2-binary>=2.9.0"

        out.add(s)

    # Ensure oracle connectors have oracledb (thin mode) and never cx_Oracle
    if "oracle" in name_norm and cat_norm in {"relational_db", "data_warehouse"}:
        has_oracledb = any(_extract_req_name(x) == "oracledb" for x in out)
        if not has_oracledb:
            out.add("oracledb>=1.2.0")

    return sorted(out)


