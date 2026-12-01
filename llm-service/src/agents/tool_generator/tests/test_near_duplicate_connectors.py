"""Unit tests for `_find_near_duplicate_connectors` (service.py).

The near-duplicate advisory warns, non-blockingly, when a NEW connector id shares a
vendor root with (or has the same display name as) an already-installed connector —
e.g. generating `stripe-demo` beside the built-in `stripe`. This is what nudges the
shared registry to fragment; the advisory makes it visible without blocking generation.

These tests exercise the matching logic in isolation by monkeypatching
`_iter_connector_entries` so no filesystem/TOOLS_DIR is required.
"""

import sys
import types
from pathlib import Path

import pytest

# service.py wires OpenTelemetry at import time. Prefer the REAL telemetry module when
# it is importable (e.g. inside the tool-generator container); only fall back to a stub
# in lightweight local envs where the OpenTelemetry stack isn't installed. The stub must
# expose every name service.py imports from it.
try:  # pragma: no cover - env-dependent
    import src.utils.telemetry  # noqa: F401
except Exception:  # pragma: no cover - lightweight local fallback
    def _noop(*args, **kwargs):
        return None

    _telemetry_stub = types.ModuleType("src.utils.telemetry")
    for _name in (
        "init_tracer", "instrument_fastapi", "instrument_requests", "setup_logging",
        "bind_log_context", "reset_log_context", "ids_from_carrier",
    ):
        setattr(_telemetry_stub, _name, _noop)
    sys.modules["src.utils.telemetry"] = _telemetry_stub

from agents.tool_generator import service as toolgen_service  # noqa: E402


def _entry(cid: str, display_name: str) -> dict:
    """Build a synthetic connector-index entry shaped like `_iter_connector_entries`."""
    return {
        "connector_dir": Path(f"/fake/public/{cid}"),
        "asset_dir": Path(f"/fake/public/{cid}"),
        "metadata": {"id": cid, "display_name": display_name},
        "internal": False,
    }


def _patch_entries(monkeypatch, entries):
    def _fake_iter(include_internal=True):
        return list(entries)

    monkeypatch.setattr(toolgen_service, "_iter_connector_entries", _fake_iter)


def test_shared_vendor_root_is_flagged(monkeypatch):
    """`stripe-demo` beside built-in `stripe` → flagged (shared root + separator)."""
    _patch_entries(monkeypatch, [_entry("stripe", "Stripe"), _entry("hubspot", "HubSpot")])
    result = toolgen_service._find_near_duplicate_connectors("stripe-demo", "stripe-demo")
    assert result == ["Stripe (stripe)"]


def test_unrelated_name_is_not_flagged(monkeypatch):
    """A genuinely new, unrelated connector → no advisory."""
    _patch_entries(monkeypatch, [_entry("stripe", "Stripe")])
    assert toolgen_service._find_near_duplicate_connectors("hubspot", "hubspot") == []


def test_exact_existing_id_is_excluded(monkeypatch):
    """An exact id match is the `already_exists` path, not a near-duplicate."""
    _patch_entries(monkeypatch, [_entry("stripe", "Stripe")])
    assert toolgen_service._find_near_duplicate_connectors("stripe", "stripe") == []


def test_separator_guard_avoids_substring_false_positive(monkeypatch):
    """`stripergram` must NOT match `stripe` — the shared-root rule requires a `-`."""
    _patch_entries(monkeypatch, [_entry("stripe", "Stripe")])
    assert toolgen_service._find_near_duplicate_connectors("stripergram", "stripergram") == []


def test_same_display_name_under_different_id_is_flagged(monkeypatch):
    """Different id but identical display name (case-insensitive) → flagged."""
    _patch_entries(monkeypatch, [_entry("billing-pro", "Stripe")])
    result = toolgen_service._find_near_duplicate_connectors("stripe", "Stripe")
    assert result == ["Stripe (billing-pro)"]


def test_reverse_prefix_new_root_beside_existing_variant(monkeypatch):
    """New base id `stripe` beside existing `stripe-demo` → flagged (reverse prefix)."""
    _patch_entries(monkeypatch, [_entry("stripe-demo", "Stripe")])
    result = toolgen_service._find_near_duplicate_connectors("stripe", "stripe")
    assert result == ["Stripe (stripe-demo)"]


def test_dedupes_by_connector_dir(monkeypatch):
    """The same connector visited twice (alias keys) must appear once."""
    e = _entry("stripe", "Stripe")
    _patch_entries(monkeypatch, [e, e])
    result = toolgen_service._find_near_duplicate_connectors("stripe-demo", "stripe-demo")
    assert result == ["Stripe (stripe)"]


def test_empty_canonical_id_returns_empty(monkeypatch):
    _patch_entries(monkeypatch, [_entry("stripe", "Stripe")])
    assert toolgen_service._find_near_duplicate_connectors("", "") == []
