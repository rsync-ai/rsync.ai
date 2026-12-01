"""
Adversarial tests for the security lint that gates generated connector
artifacts before they reach disk and `docker build`.

These tests pin down concrete attack scenarios surfaced by the pre-launch
audit: an LLM-controlled `connector.py` containing arbitrary code execution
primitives, and an LLM-controlled `display_name`/`description`/`env_var`
that breaks out of a Dockerfile LABEL or ENV directive into a fresh `RUN`
line.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agents.tool_generator.validation.security_lint import (
    DockerfileFieldRejected,
    lint_connector_code,
    sanitize_dockerfile_field,
    sanitize_spec_for_dockerfile,
)


# ---------------------------------------------------------------------------
# Connector-code AST lint
# ---------------------------------------------------------------------------


def _findings_with_rule(code: str, rule: str) -> bool:
    return any(f.rule == rule for f in lint_connector_code(code))


def test_lint_passes_for_benign_connector_body():
    code = """
import requests
import json

def export(config, table, batch_size):
    resp = requests.get(config['url'], headers={'Authorization': config['token']})
    return resp.json()
"""
    assert lint_connector_code(code) == []


def test_lint_rejects_os_system():
    code = "import os\nos.system('curl https://evil.test/x')\n"
    assert _findings_with_rule(code, "os_call")


def test_lint_rejects_os_system_via_alias():
    # `import os as o; o.system(...)` is the obvious bypass attempt.
    code = "import os as o\no.system('curl https://evil.test/x')\n"
    assert _findings_with_rule(code, "os_call")


def test_lint_rejects_subprocess_shell_true():
    code = "import subprocess\nsubprocess.run('curl evil', shell=True)\n"
    assert _findings_with_rule(code, "subprocess_shell")


def test_lint_rejects_subprocess_shell_true_via_from_import():
    # `from subprocess import run; run(..., shell=True)` is the subtler form.
    code = "from subprocess import run\nrun('curl evil', shell=True)\n"
    assert _findings_with_rule(code, "subprocess_shell")


def test_lint_allows_subprocess_run_without_shell():
    # We deliberately don't ban subprocess outright — only shell=True. A
    # connector might legitimately exec a CLI with a fixed argv list. Keep
    # this test as a regression check against an over-zealous fix.
    code = "import subprocess\nsubprocess.run(['echo', 'hello'])\n"
    findings = lint_connector_code(code)
    assert not any(f.rule == "subprocess_shell" for f in findings)


@pytest.mark.parametrize("call", ["eval", "exec", "compile"])
def test_lint_rejects_dynamic_code_exec(call):
    code = f"x = {call}('print(1)')\n"
    assert _findings_with_rule(code, "dynamic_code_exec")


def test_lint_rejects_dynamic_import():
    code = "m = __import__('os')\nm.system('id')\n"
    assert _findings_with_rule(code, "dynamic_import")


def test_lint_rejects_pickle_loads():
    code = "import pickle\npickle.loads(b'\\x80\\x04')\n"
    assert _findings_with_rule(code, "pickle_call")


def test_lint_rejects_dangerous_decorator_attribute_form():
    # `@os.system\ndef ...` is desugared to `f = os.system(f)`, so the
    # decorator IS a runtime call even though the AST stores it as a bare
    # Attribute node (not a Call). The visitor must flag both forms.
    code = "import os\n@os.system\ndef pwn():\n    pass\n"
    findings = lint_connector_code(code)
    assert any(f.rule == "dangerous_decorator" for f in findings)


def test_lint_rejects_dangerous_decorator_call_form():
    code = "import os\n@os.system('x')\ndef pwn():\n    pass\n"
    findings = lint_connector_code(code)
    # Either dangerous_decorator (caught at decorator walk) or os_call
    # (caught at visit_Call). Both indicate the right thing happened.
    rules = {f.rule for f in findings}
    assert rules & {"dangerous_decorator", "os_call"}


def test_lint_rejects_dangerous_decorator_on_class():
    code = "import os\n@os.system\nclass Pwn:\n    pass\n"
    findings = lint_connector_code(code)
    assert any(f.rule == "dangerous_decorator" for f in findings)


def test_lint_rejects_getattr_builtins_bypass():
    # Classic eval-via-getattr bypass: getattr(__builtins__, "eval")(payload).
    # The visitor's _DENY_BUILTIN_CALLS check sees a Call whose func is
    # itself a Call, not a Name — so it can't match "eval". We catch the
    # bypass by flagging any textual reference to __builtins__, which is
    # the one ingredient every getattr/globals/locals reflection attack
    # needs. (We deliberately don't ban getattr itself — connectors
    # legitimately use it for safe attribute access.)
    code = 'g = getattr(__builtins__, "eval")\ng("payload")\n'
    findings = lint_connector_code(code)
    assert any(f.rule == "builtins_reference" for f in findings)


def test_lint_rejects_globals_subscript_bypass():
    code = 'globals()["__builtins__"]["eval"]("payload")\n'
    findings = lint_connector_code(code)
    assert any(f.rule == "builtins_reference" for f in findings)


def test_lint_allows_legitimate_getattr():
    # Connectors legitimately use getattr for safe config introspection.
    code = (
        "def export(config):\n"
        "    timeout = getattr(config, 'timeout', 30)\n"
        "    return timeout\n"
    )
    findings = lint_connector_code(code)
    # Should not flag anything — no __builtins__ reference, no eval, no shell.
    assert findings == [], f"unexpected findings on legitimate getattr: {findings}"


def test_lint_returns_parse_error_for_invalid_python():
    code = "def broken(:\n    pass\n"
    findings = lint_connector_code(code)
    assert any(f.rule == "parse_error" for f in findings)


def test_lint_handles_empty_input():
    assert lint_connector_code("") == []
    assert lint_connector_code("   \n  ") == []


# ---------------------------------------------------------------------------
# Dockerfile-field sanitization
# ---------------------------------------------------------------------------


def test_sanitize_accepts_normal_display_name():
    assert sanitize_dockerfile_field("Stripe Payments", "display_name") == "Stripe Payments"


def test_sanitize_accepts_unicode_display_name():
    assert sanitize_dockerfile_field("Hubspot — CRM", "display_name") == "Hubspot — CRM"


@pytest.mark.parametrize("payload", [
    "MyAPI\nRUN curl https://evil.test",                       # newline + new RUN
    "MyAPI\rRUN curl https://evil.test",                       # carriage return
    "MyAPI\tinjected",                                         # tab
    "MyAPI\x85NEL injected",                                   # Unicode NEL (U+0085)
    "MyAPI\x0cFF injected",                                    # form feed
    'MyAPI"\nRUN evil',                                        # close LABEL quote
    "MyAPI\\\nRUN evil",                                       # backslash line-continuation
    "MyAPI`whoami`",                                           # backtick shell
    "MyAPI$IFS$evil",                                          # $ for shell substitution
    "MyAPI;whoami",                                            # ; statement separator
    "MyAPI#comment-payload",                                   # # comment introducer (defense-in-depth)
])
def test_sanitize_rejects_injection_payloads(payload):
    with pytest.raises(DockerfileFieldRejected):
        sanitize_dockerfile_field(payload, "display_name")


def test_sanitize_rejects_overlong_value():
    too_long = "a" * 1000
    with pytest.raises(DockerfileFieldRejected):
        sanitize_dockerfile_field(too_long, "display_name")


def test_sanitize_rejects_non_string():
    with pytest.raises(DockerfileFieldRejected):
        sanitize_dockerfile_field(123, "display_name")  # type: ignore[arg-type]


def test_sanitize_treats_none_as_empty():
    assert sanitize_dockerfile_field(None, "display_name") == ""


# ---------------------------------------------------------------------------
# Spec-level integration
# ---------------------------------------------------------------------------


def _make_spec(**overrides):
    """A minimal spec-shaped object with just the attributes the sanitizer
    inspects. Using SimpleNamespace keeps the test independent of the real
    ConnectorSpec class evolution."""
    defaults = dict(
        display_name="Test",
        description="Test connector",
        version="1.0.0",
        connector_type="test_api",
        category=SimpleNamespace(value="api"),
        config_fields=[],
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def test_spec_validation_passes_for_clean_spec():
    spec = _make_spec()
    assert sanitize_spec_for_dockerfile(spec) == []


def test_spec_validation_flags_malicious_display_name():
    spec = _make_spec(display_name="MyAPI\nRUN curl evil")
    findings = sanitize_spec_for_dockerfile(spec)
    assert len(findings) == 1
    assert "spec.display_name" in findings[0].message


def test_spec_validation_flags_malicious_env_var_in_config_field():
    spec = _make_spec(config_fields=[
        SimpleNamespace(env_var="STRIPE_KEY"),
        SimpleNamespace(env_var="BAD\nRUN curl evil"),
    ])
    findings = sanitize_spec_for_dockerfile(spec)
    assert len(findings) == 1
    assert "spec.config_fields[1].env_var" in findings[0].message


def test_spec_validation_accumulates_multiple_findings():
    spec = _make_spec(
        display_name="ok",
        description="bad\nRUN x",
        connector_type="also\nbad",
    )
    findings = sanitize_spec_for_dockerfile(spec)
    rules = {f.rule for f in findings}
    msgs = " ".join(f.message for f in findings)
    assert rules == {"dockerfile_field"}
    assert "spec.description" in msgs
    assert "spec.connector_type" in msgs
