"""
Smoke-fixture loader.

Parses the connector matrix (``scripts/mcp-connectors/smoke_fixtures.yaml``) —
the serialized candidate-connector table — into typed :class:`Fixture` rows the
Tier-2 driver consumes. Validates eagerly so a malformed matrix fails before any
connector is generated.

VERSION: 1.0.0
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Union

import yaml

_VALID_PROTOCOLS = {"rest", "graphql", "openapi", "db"}
# Auth modes the matrix is allowed to assert (mirrors AuthType + the smoke plan).
_VALID_AUTH = {
    "none", "apikey_header", "apikey_query", "bearer", "basic",
    "custom_header", "oauth2", "oauth2_authcode", "oauth2_clientcreds", "session",
}
_SPEC_SOURCE_KEYS = (
    "openapi_spec_url", "openapi_spec", "inline_spec",
    "graphql_endpoint", "graphql_schema", "docs_url", "curl_example",
)


@dataclass
class Fixture:
    name: str
    protocol: str
    expect_source: bool
    expect_destination: bool
    expect_auth: str
    expect_pagination: bool
    spec: Dict[str, Any] = field(default_factory=dict)
    protected: bool = False
    xfail: List[str] = field(default_factory=list)

    @property
    def deployed_only(self) -> bool:
        return bool(self.spec.get("deployed_only"))

    @property
    def inline_spec(self) -> Optional[Dict[str, Any]]:
        return self.spec.get("inline_spec")

    @property
    def openapi_spec_url(self) -> Optional[str]:
        return self.spec.get("openapi_spec_url")

    @property
    def graphql_endpoint(self) -> Optional[str]:
        return self.spec.get("graphql_endpoint")


def _read(source: Union[str, "os.PathLike[str]"]) -> str:
    s = str(source)
    # A path won't contain a newline; YAML text will. Fall back to exists().
    if "\n" not in s and os.path.exists(s):
        with open(s, "r", encoding="utf-8") as fh:
            return fh.read()
    return s


def load_fixtures(source: Union[str, "os.PathLike[str]"]) -> List[Fixture]:
    """Load + validate the connector matrix from a YAML path or YAML text."""
    data = yaml.safe_load(_read(source)) or {}
    rows = data.get("connectors") or []
    if not isinstance(rows, list):
        raise ValueError("smoke fixtures: 'connectors' must be a list")

    fixtures: List[Fixture] = []
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f"connector #{idx}: must be a mapping")

        name = row.get("name")
        if not name or not isinstance(name, str):
            raise ValueError(f"connector #{idx}: missing or non-string 'name'")

        protocol = str(row.get("protocol") or "").strip().lower()
        if protocol not in _VALID_PROTOCOLS:
            raise ValueError(
                f"{name}: protocol '{protocol}' not in {sorted(_VALID_PROTOCOLS)}"
            )

        spec = row.get("spec") or {}
        if not isinstance(spec, dict):
            raise ValueError(f"{name}: 'spec' must be a mapping")
        protected = bool(row.get("protected"))

        if not protected and not spec.get("deployed_only"):
            if not any(spec.get(k) for k in _SPEC_SOURCE_KEYS):
                raise ValueError(
                    f"{name}: missing a spec source ({', '.join(_SPEC_SOURCE_KEYS)}) "
                    "— required unless 'protected' or spec.deployed_only"
                )

        expect = row.get("expect") or {}
        if not isinstance(expect, dict):
            raise ValueError(f"{name}: 'expect' must be a mapping")
        auth = str(expect.get("auth") or "none").strip().lower()
        if auth not in _VALID_AUTH:
            raise ValueError(f"{name}: expect.auth '{auth}' not in {sorted(_VALID_AUTH)}")

        xfail = row.get("xfail") or []
        if not isinstance(xfail, list):
            raise ValueError(f"{name}: 'xfail' must be a list")

        fixtures.append(Fixture(
            name=name,
            protocol=protocol,
            expect_source=bool(expect.get("source")),
            expect_destination=bool(expect.get("destination")),
            expect_auth=auth,
            expect_pagination=bool(expect.get("pagination")),
            spec=spec,
            protected=protected,
            xfail=[str(x) for x in xfail],
        ))

    return fixtures
