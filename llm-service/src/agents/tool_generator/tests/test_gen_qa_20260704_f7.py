"""RED→GREEN regression for the 2026-07-04 Metabase code-quality round — defect F7.

  F7 — spec declares NO auth → connector silently 401s. The generator treats an
       OpenAPI spec with zero ``components.securitySchemes`` as a POSITIVE no-auth
       signal (``auth_type=none``) — correct for genuinely public APIs, but wrong
       for the large class of specs that require a credential yet express it
       OUTSIDE the scheme block: hand-written specs, and framework-generated ones
       (Malli/reitit — Metabase's generator) that omit ``securitySchemes`` but
       still read an auth header. Such a connector compiles + is "gold", but every
       real call 401s because ``_get_headers`` sends no credential.

  Fix, in two positive-evidence-only halves (never demands a credential from a
  genuinely public API):

    (A) ``infer_auth_header_from_endpoints`` recovers an (auth_type, header) from
        an ``in: header`` credential PARAMETER or a header token named verbatim in
        the description. Wired into discovery BEFORE the spec-silence `none`
        default, so a spec that carries the signal authenticates for real.

    (B) When auth stays `none` from spec-SILENCE (no scheme AND no recovered
        signal), the connector is marked ``auth_undetermined`` — it still injects
        an OPTIONAL user/env credential into ``X-API-Key`` WHEN ONE IS CONFIGURED
        (Metabase's actual header), and surfaces an optional ``api_key`` field.
        A public API leaves it blank → no header → byte-identical to plain none.
"""

from __future__ import annotations

import os
import sys
import py_compile
import tempfile

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

# Dual-convention import (rootdir=tool_generator vs rootdir=src) — see
# test_gen_qa_20260704_f5f6.py for the rationale.
try:
    from utils.openapi_discovery import (  # noqa: E402
        OpenAPIEndpoint,
        infer_auth_header_from_endpoints,
    )
    from agents.architect_rest import _merge_auth_config_fields  # noqa: E402
    from schemas.spec import (  # noqa: E402
        AuthConfig,
        AuthType,
        ConfigField,
        ConnectorSpec,
        ConnectorCategory,
        Protocol,
        ResourceConfig,
        ParameterType,
    )
    from generator.builder import ConnectorBuilder  # noqa: E402
except ModuleNotFoundError:  # rootdir=src (CI full lane)
    from agents.tool_generator.utils.openapi_discovery import (  # noqa: E402
        OpenAPIEndpoint,
        infer_auth_header_from_endpoints,
    )
    from agents.tool_generator.agents.architect_rest import _merge_auth_config_fields  # noqa: E402
    from agents.tool_generator.schemas.spec import (  # noqa: E402
        AuthConfig,
        AuthType,
        ConfigField,
        ConnectorSpec,
        ConnectorCategory,
        Protocol,
        ResourceConfig,
        ParameterType,
    )
    from agents.tool_generator.generator.builder import ConnectorBuilder  # noqa: E402


def _ep(path="/api/database", method="get", parameters=None, description=None, summary=None):
    return OpenAPIEndpoint(
        path=path,
        method=method,
        parameters=parameters or [],
        description=description,
        summary=summary,
    )


# ---------------------------------------------------------------------------
# F7(A) — positive auth-signal recovery from a scheme-less spec
# ---------------------------------------------------------------------------

def test_f7a_header_param_x_api_key_recovered():
    eps = [_ep(parameters=[{"name": "X-API-Key", "in": "header", "required": True}])]
    assert infer_auth_header_from_endpoints(eps, {}) == ("api_key", "X-API-Key")


def test_f7a_header_param_authorization_recovered_as_bearer():
    eps = [_ep(parameters=[{"name": "Authorization", "in": "header"}])]
    assert infer_auth_header_from_endpoints(eps, {}) == ("bearer", "Authorization")


def test_f7a_header_param_private_token_recovered():
    # GitLab-style PRIVATE-TOKEN header (case-insensitive match).
    eps = [_ep(parameters=[{"name": "PRIVATE-TOKEN", "in": "header"}])]
    assert infer_auth_header_from_endpoints(eps, {}) == ("api_key", "Private-Token")


def test_f7a_prose_mention_recovered():
    info = {"description": "All requests must include the X-API-Key header for authentication."}
    assert infer_auth_header_from_endpoints([_ep()], info) == ("api_key", "X-API-Key")


def test_f7a_specific_header_beats_authorization():
    # When BOTH appear, the more informative X-API-Key wins (bearer is already
    # the safe default, so the explicit api_key header is the stronger signal).
    eps = [_ep(parameters=[
        {"name": "Authorization", "in": "header"},
        {"name": "X-API-Key", "in": "header"},
    ])]
    assert infer_auth_header_from_endpoints(eps, {}) == ("api_key", "X-API-Key")


def test_f7a_metabase_zero_signal_returns_none():
    # Metabase's Malli-generated spec: no header params, no auth prose anywhere.
    # MUST return None so the connector stays auth_type=none (no false positive).
    eps = [
        _ep(path="/api/database", parameters=[{"name": "include", "in": "query"}]),
        _ep(path="/api/card", description="Returns all Cards."),
    ]
    info = {"title": "Metabase API", "description": "Metabase's API."}
    assert infer_auth_header_from_endpoints(eps, info) is None


def test_f7a_non_credential_headers_never_match():
    # Content-Type / Accept / version-pin headers must NOT be read as auth.
    eps = [_ep(parameters=[
        {"name": "Content-Type", "in": "header"},
        {"name": "Accept", "in": "header"},
        {"name": "X-Request-Id", "in": "header"},
        {"name": "Notion-Version", "in": "header"},
    ])]
    assert infer_auth_header_from_endpoints(eps, {}) is None


def test_f7a_bare_authorization_word_in_prose_does_not_match():
    # The word "authorization" in prose is too common to be a header signal —
    # only a declared Authorization *param* counts (test above).
    info = {"description": "Access is subject to authorization by your admin."}
    assert infer_auth_header_from_endpoints([_ep()], info) is None


# ---------------------------------------------------------------------------
# F7(B) — undetermined-none connectors gain an OPTIONAL credential field
# ---------------------------------------------------------------------------

def test_f7b_undetermined_adds_optional_api_key_field():
    none_auth = AuthConfig(type=AuthType.NONE)
    out = _merge_auth_config_fields([], none_auth, auth_undetermined=True)
    api_key = [f for f in out if f.name == "api_key"]
    assert len(api_key) == 1
    assert api_key[0].required is False
    assert api_key[0].secret is True


def test_f7b_plain_none_adds_no_credential_field():
    # A confirmed-public (not undetermined) none connector stays field-free.
    none_auth = AuthConfig(type=AuthType.NONE)
    out = _merge_auth_config_fields([], none_auth, auth_undetermined=False)
    assert [f for f in out if f.name == "api_key"] == []


def test_f7b_undetermined_does_not_duplicate_existing_api_key():
    none_auth = AuthConfig(type=AuthType.NONE)
    seed = [ConfigField(name="api_key", type=ParameterType.STRING, required=False, secret=True)]
    out = _merge_auth_config_fields(seed, none_auth, auth_undetermined=True)
    assert len([f for f in out if f.name == "api_key"]) == 1


# ---------------------------------------------------------------------------
# F7(B) — the rendered template actually injects the optional credential
# ---------------------------------------------------------------------------

def _render(spec: ConnectorSpec) -> str:
    builder = ConnectorBuilder()
    return builder._render_template(
        "connector.py.j2", {"spec": spec, "generation_timestamp": "t"}
    )


def _none_spec(*, undetermined: bool, header: str = "X-API-Key") -> ConnectorSpec:
    return ConnectorSpec(
        name="f7demo",
        display_name="F7 Demo",
        description="f7",
        category=ConnectorCategory.API_SAAS,
        protocol=Protocol.REST,
        base_url="https://mb.example.com",
        auth=AuthConfig(type=AuthType.NONE),
        auth_undetermined=undetermined,
        auth_undetermined_header=header,
        config_fields=[ConfigField(name="api_key", type=ParameterType.STRING, required=False, secret=True)],
        resources=[ResourceConfig(name="database", endpoint="/api/database")],
        operations=[],
        supports_source=True,
    )


def _compiles(code: str) -> bool:
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as fh:
        fh.write(code)
        path = fh.name
    try:
        py_compile.compile(path, doraise=True)
        return True
    finally:
        os.unlink(path)


def test_f7b_undetermined_template_injects_credential_header():
    code = _render(_none_spec(undetermined=True, header="X-API-Key"))
    assert _compiles(code)
    # The undetermined branch reads the optional credential and stamps it into
    # the discovered header only when present.
    assert "config.get('api_key')" in code
    assert 'headers["X-API-Key"] = token' in code


def test_f7b_undetermined_template_honors_recovered_header():
    code = _render(_none_spec(undetermined=True, header="X-Auth-Token"))
    assert _compiles(code)
    assert 'headers["X-Auth-Token"] = token' in code


def test_f7b_plain_none_template_sends_no_credential():
    # Control: a confirmed-public none connector must NOT inject any auth header
    # — byte-identical to today's public-API behavior (zero regression). The
    # credential-injection line the undetermined branch emits must be absent.
    code = _render(_none_spec(undetermined=False))
    assert _compiles(code)
    assert 'headers["X-API-Key"] = token' not in code
    assert "config.get('api_key') or config.get('token') or config.get('access_token')" not in code
