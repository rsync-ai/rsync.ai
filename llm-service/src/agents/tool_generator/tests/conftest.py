"""Shared fixtures for tool_generator tests.

SSRF-guard bypass (autouse): the discovery / spec-resolution fetch path now
validates that user-supplied URLs resolve to a public host (``_is_public_host``,
added for the connector-generation SSRF fix). Almost every fetch/probe test
mocks the HTTP transport (``_httpx``) and uses placeholder hostnames that do not
resolve when the test host is offline — without this fixture the new guard would
reject them *before* the mocked transport is reached, breaking unrelated tests.

We therefore default ``_is_public_host`` -> True for these tests. Tests that
exercise the guard itself opt out with ``@pytest.mark.real_ssrf`` (see
test_discoverer_ssrf_guard.py).

NOTE: this conftest intentionally does NOT touch ``sys.path``. The tool_generator
test suite is imported under two conventions in the same run — ``agents.*``
(rootdir=tool_generator) and ``agents.tool_generator.*`` (rootdir=src) — so
inserting a path here would shadow one of them. We instead patch whichever
``discoverer`` module is already loaded in ``sys.modules``.
"""
from __future__ import annotations

import sys

import pytest


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_ssrf: run against the real _is_public_host SSRF guard (no autouse bypass)",
    )


def _loaded_discoverer_modules():
    for name, mod in list(sys.modules.items()):
        if mod is None:
            continue
        if name == "agents.discoverer" or name.endswith(".agents.discoverer"):
            yield mod


@pytest.fixture(autouse=True)
def _bypass_ssrf_host_check(request, monkeypatch):
    if request.node.get_closest_marker("real_ssrf"):
        return
    for mod in _loaded_discoverer_modules():
        if hasattr(mod, "_is_public_host"):
            monkeypatch.setattr(mod, "_is_public_host", lambda url: True)


# ---------------------------------------------------------------------------
# Keep the generator's writes out of the working copy.
#
# `resolve_connector_output_dir` (agents/session_fast_path.py) falls back to a
# path relative to its own file when neither TOOLS_DIR nor MCP_CONNECTORS_PATH
# is set. In a source checkout that IS the tracked tree, so every test that
# drives the fast path without passing `output_dir` regenerated a real
# connector in place -- `shared/mcp-connectors/public/stripe/` picked up a
# fresh `updated_at` and a reordered `metadata.json` on every run.
#
# Nothing announced it. CI never noticed either: ci.yml's TG_IGNORES skips the
# suites that do the writing, so this only ever bit someone running the broad
# suite locally and then reaching for `git commit -a`. Per CLAUDE.md
# `versions/<current_version>/` is the Docker build context, so churn there is
# not cosmetic.
# ---------------------------------------------------------------------------

_CONNECTOR_TREE = (
    __import__("pathlib").Path(__file__).resolve().parents[5] / "shared" / "mcp-connectors"
)


def _snapshot_connector_tree():
    """(relative path -> (size, mtime_ns)) for every file in the tracked tree.

    Cheap on purpose -- 405 files, ~4 ms -- so it can run around every test and
    name the exact one that wrote. Skips caches, which are not tracked.
    """
    import os

    snap = {}
    if not _CONNECTOR_TREE.is_dir():
        return snap
    for root, dirs, files in os.walk(_CONNECTOR_TREE):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git", "node_modules")]
        for f in files:
            if f.endswith((".pyc", ".pyo")):
                continue
            full = os.path.join(root, f)
            try:
                st = os.stat(full)
            except OSError:
                continue
            snap[os.path.relpath(full, _CONNECTOR_TREE)] = (st.st_size, st.st_mtime_ns)
    return snap


@pytest.fixture(autouse=True)
def _sandbox_generated_connector_output(tmp_path, monkeypatch):
    """Point the generator's default output root at tmp_path.

    TOOLS_DIR is checked first by `resolve_connector_output_dir`, so setting it
    is enough; MCP_CONNECTORS_PATH is left alone because it also feeds READ
    paths that some tests rely on. The `public/` subdir mirrors the production
    layout so the same branch of the resolver is taken.

    Scope, stated honestly: this reaches the readers that call `os.getenv` at
    call time. It CANNOT reach `service.py`, which freezes TOOLS_DIR into a
    module constant at import (`service.py:227`) and whose source-checkout
    default is the tracked tree -- a per-test setenv is invisible to it. That
    is precisely why `_connector_tree_stays_clean` below exists as a second,
    mechanism-independent layer: it watches the tree itself, so it catches a
    writer no matter which knob that writer read.
    """
    sandbox = tmp_path / "_tools_dir"
    (sandbox / "public").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TOOLS_DIR", str(sandbox))
    return sandbox


@pytest.fixture(autouse=True)
def _connector_tree_stays_clean():
    """Fail the test that writes into the tracked connector tree.

    Backstop for the sandbox above: it catches any writer, not just the fast
    path, and it names the offending test instead of leaving a dirty tree for
    whoever runs `git status` next.
    """
    before = _snapshot_connector_tree()
    yield
    after = _snapshot_connector_tree()
    if before == after:
        return
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    changed = sorted(p for p in set(before) & set(after) if before[p] != after[p])
    raise AssertionError(
        "this test wrote into the tracked connector tree "
        f"({_CONNECTOR_TREE}) -- pass output_dir=tmp_path, or let the autouse "
        "_sandbox_generated_connector_output fixture set TOOLS_DIR.\n"
        f"  changed: {changed}\n  added: {added}\n  removed: {removed}\n"
        "Restore with: git checkout -- shared/mcp-connectors/"
    )


@pytest.fixture
def connector_tree():
    """The tracked tree the guard above watches, exposed so the guard's own
    test arms the real constant rather than a re-derived copy of it."""
    return _CONNECTOR_TREE


@pytest.fixture
def snapshot_connector_tree():
    """The guard's own snapshot function, same reason as `connector_tree`."""
    return _snapshot_connector_tree
