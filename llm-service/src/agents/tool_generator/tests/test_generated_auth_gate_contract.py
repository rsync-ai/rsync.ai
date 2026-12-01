"""A generated connector must clear the shipped auth-gate contract.

``llm-service/tests/test_connector_auth_contract.py`` refuses to merge a
connector whose selected auth method gates on nothing: no credential field of
that method appears in ``config_schema.required``, so the connection form and
the orchestrator's ``missingRequiredConfig`` both accept a save with every
credential blank, and the connection fails at first use instead of at save
time. The honest exception -- a method that really does work with no
credential -- says so with ``"credentials_optional": true``.

That gate runs over every checked-in ``metadata.json``, generated ones
included, so the generator has to be able to produce metadata that passes it.
One generator path *deliberately* creates the ungated shape: the api_saas
"API token now, OAuth later" branch in ``agents/architect.py`` downgrades
access_token/api_key to optional and moves the one-of rule into the generated
``validate_config``, which neither gate can see. This file pins that path to
the claim, and pins everything else to *not* making it.

The two halves:

  * the generator emits the claim only where it is earned -- a declared value
    on ``AuthConfig`` / ``SupportedAuthMethod``, never derived from ``required``
    (a derived flag could never disagree with ``required``, which would make
    the shipped gate incapable of failing for any generated connector);
  * freshly rendered metadata is fed to the shipped gate's own checker, loaded
    by file path, with a mutation control so an always-empty checker cannot
    read as a pass.

VERSION: 1.0.0
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import sys
from functools import lru_cache
from pathlib import Path

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

# <repo>/llm-service — the shipped gate imports ``src.utils.connector_paths``.
_LLM_SERVICE = Path(__file__).resolve().parents[4]
if str(_LLM_SERVICE) not in sys.path:
    sys.path.insert(0, str(_LLM_SERVICE))

from schemas.spec import (  # noqa: E402
    AuthConfig,
    AuthType,
    ConnectorCategory,
    ConnectorSpec,
    OperationConfig,
    OperationType,
    Protocol,
    SupportedAuthMethod,
)

_SHIPPED_GATE = _LLM_SERVICE / "tests" / "test_connector_auth_contract.py"


# ---------------------------------------------------------------------------
# Harness. Mirrors _build_metadata/_minimal_spec from
# test_metadata_auth_methods_phase_13b.py rather than importing them: this
# package is imported under two different module names in the same pytest run
# (see tests/conftest.py), so a cross-test import is not reliably resolvable.
# ---------------------------------------------------------------------------


def _build_metadata(spec: ConnectorSpec) -> dict:
    """Render metadata.json.j2 against `spec` and parse the result."""
    from generator.builder import ConnectorBuilder

    builder = ConnectorBuilder()
    template = builder.env.get_template("metadata.json.j2")
    spec.__dict__["connector_type"] = spec.name
    return json.loads(
        template.render(spec=spec, generation_timestamp="2026-05-10T00:00:00Z")
    )


def _minimal_spec(**auth_kwargs) -> ConnectorSpec:
    """The smallest valid spec; `auth_kwargs` go straight to AuthConfig."""
    auth_kwargs.setdefault("type", AuthType.BEARER)
    return ConnectorSpec(
        name="acme",
        display_name="Acme",
        category=ConnectorCategory.API_SAAS,
        protocol=Protocol.REST,
        base_url="https://api.acme.com",
        auth=AuthConfig(**auth_kwargs),
        operations=[
            OperationConfig(name="test_connection", type=OperationType.CORE),
            OperationConfig(name="validate_config", type=OperationType.CORE),
            OperationConfig(name="discover_schema", type=OperationType.CORE),
            OperationConfig(name="get_capabilities", type=OperationType.CORE),
            OperationConfig(name="export", type=OperationType.SOURCE),
        ],
    )


def _methods(meta: dict) -> list:
    return meta.get("supported_auth_methods") or []


# This package is imported under more than one module name in the same pytest
# run (tests/conftest.py spells out why), so ``agents.architect`` resolves only
# when tool_generator is the rootdir; under llm-service's own rootdir ``agents``
# is src/agents and the architect sits two levels further down. Try each spelling
# rather than pinning one — and raise rather than skip if none of them import,
# because a skipped binding looks exactly like a satisfied one.
_ARCHITECT_MODULES = (
    "agents.architect",
    "agents.tool_generator.agents.architect",
    "src.agents.tool_generator.agents.architect",
)


@lru_cache(maxsize=None)
def _import_architect():
    tried = []
    for name in _ARCHITECT_MODULES:
        try:
            return importlib.import_module(name)
        except ModuleNotFoundError as exc:  # a *different* missing module is a real error
            if not str(exc).startswith(f"No module named '{name.split('.')[0]}"):
                raise
            tried.append(f"{name}: {exc}")
    raise ImportError(
        "could not import the architect agent under any known module name:\n  "
        + "\n  ".join(tried)
    )


@lru_cache(maxsize=None)
def _architect_spec(connector_name: str) -> ConnectorSpec:
    """Run the real architect spec builder for an api_saas connector.

    `connector_name` matters: the optional-OAuth branch only fires when the
    auth inferrer resolves an ``oauth_provider``, which it does from the OAuth
    registry. "pipedrive" is registered and stays api_key (branch fires);
    "hubspot" is registered and resolves to oauth2 (branch does not).
    """
    architect = _import_architect()
    ArchitectAgent = architect.ArchitectAgent
    ArchitectOutput = architect.ArchitectOutput

    raw = {
        "name": connector_name,
        "display_name": connector_name.title(),
        "base_url": f"https://api.{connector_name}.com/v1",
        "auth": {"type": "api_key"},
        "resources": [{"name": "deals", "endpoint": "/deals", "methods": ["GET"]}],
        "config_fields": [
            {"name": "api_key", "type": "string", "required": True, "secret": True}
        ],
    }
    output = ArchitectOutput(
        raw_spec=raw, category="api_saas", auth_type="api_key", resource_count=1
    )
    return ArchitectAgent()._build_connector_spec(output, ConnectorCategory.API_SAAS)


@lru_cache(maxsize=None)
def _load_shipped_gate():
    """Import the shipped auth-contract gate by file path.

    By path, not by module name: ``llm-service/tests`` and this directory both
    sit under packages that pytest imports under more than one name, and the
    gate's own ``schemas`` would collide with tool_generator's. A failure here
    is a hard error, never a skip — a gate that cannot be loaded must not read
    as a gate that passed.
    """
    spec = importlib.util.spec_from_file_location("shipped_auth_gate", _SHIPPED_GATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# The claim is declared, and only where it is earned
# ---------------------------------------------------------------------------


def test_an_ordinary_spec_emits_no_claim_at_all():
    """The key is absent, not ``false``.

    Every connector already on disk renders unchanged, and a reader of the
    metadata can tell "nobody has decided" from "decided: optional".
    """
    meta = _build_metadata(_minimal_spec())
    assert _methods(meta), "no auth methods rendered — the rest of this file is vacuous"
    for i, method in enumerate(_methods(meta)):
        assert "credentials_optional" not in method, (
            f"supported_auth_methods[{i}] carries credentials_optional="
            f"{method['credentials_optional']!r} for a spec that never claimed it"
        )


def test_the_connector_level_claim_reaches_every_non_oauth_method():
    meta = _build_metadata(
        _minimal_spec(
            type=AuthType.API_KEY,
            credentials_optional=True,
            supported_methods=[
                SupportedAuthMethod(method=AuthType.API_KEY, config_keys=["api_key"]),
                SupportedAuthMethod(method=AuthType.BASIC, config_keys=["user", "password"]),
            ],
        )
    )
    assert len(_methods(meta)) == 2
    for method in _methods(meta):
        assert method.get("credentials_optional") is True, method


def test_oauth_methods_are_never_stamped():
    """The Connect flow owns the credential; the form renders no field for it.

    The shipped gate skips oauth2/oauth outright, so stamping them would put a
    claim in the metadata that nothing reads and that a reader would have to
    interpret.
    """
    meta = _build_metadata(
        _minimal_spec(
            type=AuthType.OAUTH2, oauth_provider="acme", credentials_optional=True
        )
    )
    assert _methods(meta), "no oauth method rendered"
    for method in _methods(meta):
        assert method["method"] in ("oauth2", "oauth")
        assert "credentials_optional" not in method, method


def test_a_method_may_carry_the_claim_by_itself():
    """Hand-written specs can mark one method without marking the connector."""
    meta = _build_metadata(
        _minimal_spec(
            type=AuthType.BEARER,
            supported_methods=[
                SupportedAuthMethod(
                    method=AuthType.BASIC,
                    config_keys=["user", "password"],
                    credentials_optional=True,
                ),
                SupportedAuthMethod(method=AuthType.BEARER, config_keys=["access_token"]),
            ],
        )
    )
    assert _methods(meta)[0].get("credentials_optional") is True
    assert "credentials_optional" not in _methods(meta)[1]


def test_the_rendered_claim_is_a_json_boolean():
    """A string "false" is truthy in JS and would silently disarm the form gate."""
    meta = _build_metadata(_minimal_spec(credentials_optional=True))
    value = _methods(meta)[0]["credentials_optional"]
    assert isinstance(value, bool) and value is True, repr(value)


def test_the_claim_survives_the_assignment_the_architect_makes():
    """architect.py sets the flag inside ``try: ... except Exception: pass``.

    If the model ever rejected assignment (frozen, or validate_assignment with
    a stricter type), the stamp would vanish with no error and generated
    connectors would silently start failing the shipped gate.
    """
    auth = AuthConfig(type=AuthType.BEARER)
    auth.credentials_optional = True
    assert auth.credentials_optional is True
    assert [m.credentials_optional for m in auth.declared_methods] == [True]


# ---------------------------------------------------------------------------
# The architect path that creates the ungated shape declares it
# ---------------------------------------------------------------------------


def test_the_generator_still_produces_the_shape_that_needs_the_claim():
    """Non-vacuity for the two tests below.

    If the optional-OAuth branch ever leaves a credential required, this fails
    — and the right response is to drop the claim from architect.py, not to
    relax this assertion.
    """
    spec = _architect_spec("pipedrive")
    required = [f.name for f in spec.config_fields if f.required]
    optional = [f.name for f in spec.config_fields if not f.required]
    assert required == [], f"expected every credential optional, got required={required}"
    assert "access_token" in optional and "api_key" in optional, optional


def test_the_architect_declares_the_claim_where_it_creates_the_condition():
    assert _architect_spec("pipedrive").auth.credentials_optional is True


def test_the_architect_does_not_stamp_a_connector_it_did_not_downgrade():
    """Control: the stamp is branch-local, not applied to every api_saas spec."""
    spec = _architect_spec("hubspot")
    # By value, not by identity: under the alternate module name the architect's
    # AuthType is a different class object than the one imported above.
    assert getattr(spec.auth.type, "value", spec.auth.type) == "oauth2", spec.auth.type
    assert spec.auth.credentials_optional is False


# ---------------------------------------------------------------------------
# Bind the generator to the gate that actually blocks a merge
# ---------------------------------------------------------------------------


def test_the_shipped_gate_loads_and_still_rejects_a_dishonest_contract():
    """Arm the checker before trusting an empty result from it."""
    gate = _load_shipped_gate()
    assert hasattr(gate, "_ungated_auth_methods"), (
        f"{_SHIPPED_GATE} no longer exposes _ungated_auth_methods — the binding "
        f"below would pass without checking anything"
    )
    assert len(gate._CONNECTORS) >= 10, (
        f"the shipped gate discovered {len(gate._CONNECTORS)} connectors"
    )
    dishonest = {
        "supported_auth_methods": [
            {"method": "bearer", "config_keys": ["access_token", "token"]}
        ],
        "config_schema": {"properties": {"access_token": {}}, "required": []},
    }
    assert gate._ungated_auth_methods(dishonest), (
        "the shipped checker accepted the shape it exists to catch"
    )


def test_generated_metadata_clears_the_shipped_gate():
    """End to end: architect -> template -> the gate that blocks the merge."""
    gate = _load_shipped_gate()
    meta = _build_metadata(_architect_spec("pipedrive"))

    assert meta.get("required_config") == [], meta.get("required_config")
    assert gate._ungated_auth_methods(meta) == [], (
        "a connector this generator writes today could not be merged"
    )

    # Mutation control: without the claim, this exact metadata is the shape the
    # gate rejects. Proves the pass above came from the claim, not from the
    # checker having nothing to say about generated metadata.
    stripped = json.loads(json.dumps(meta))
    for method in stripped["supported_auth_methods"]:
        method.pop("credentials_optional", None)
    assert len(gate._ungated_auth_methods(stripped)) == 1, gate._ungated_auth_methods(
        stripped
    )
