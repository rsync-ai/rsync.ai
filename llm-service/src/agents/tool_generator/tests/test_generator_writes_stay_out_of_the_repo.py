"""The generator must not write into the tracked connector tree.

Regression cover for a silent one: driving the session fast path without an
explicit ``output_dir`` resolved to a path relative to
``agents/session_fast_path.py``, which in a source checkout is the real
``shared/mcp-connectors`` tree. Every broad local run regenerated
``public/stripe/`` in place -- fresh ``updated_at``, reordered
``metadata.json`` -- and nothing said so. CI never caught it because ci.yml's
``TG_IGNORES`` skips the suites that do the writing.

Two layers are under test here:

1. the autouse ``_sandbox_generated_connector_output`` fixture, which points
   ``TOOLS_DIR`` at ``tmp_path``, and
2. the autouse ``_connector_tree_stays_clean`` guard, which fails whichever
   test dirties the tree anyway.

Both are armed below. A guard that cannot fail is not a guard, so each
positive assertion is paired with a control that shows it discriminates.
"""
from __future__ import annotations

from pathlib import Path

import pytest


def _resolver():
    # The suite is imported under two conventions in the same run; see the
    # conftest docstring.
    try:
        from agents.session_fast_path import resolve_connector_output_dir
    except ImportError:  # pragma: no cover — depends on rootdir
        from agents.tool_generator.agents.session_fast_path import (
            resolve_connector_output_dir,
        )
    return resolve_connector_output_dir


class TestDefaultOutputDir:
    def test_sandbox_redirects_the_default_output_dir(
        self, _sandbox_generated_connector_output, connector_tree
    ):
        """With the autouse fixture in effect, a connector lands in tmp_path."""
        out = _resolver()("stripe")

        assert _sandbox_generated_connector_output in out.parents
        assert connector_tree not in out.resolve().parents

    def test_without_the_sandbox_the_default_targets_the_tracked_tree(
        self, monkeypatch, connector_tree
    ):
        """The control: this is the behaviour the sandbox exists to prevent.

        Pure path arithmetic -- nothing is written. If this ever stops
        resolving into the tracked tree, the fixture above has become
        decorative and the test above would pass for the wrong reason.
        """
        monkeypatch.delenv("TOOLS_DIR", raising=False)
        monkeypatch.delenv("MCP_CONNECTORS_PATH", raising=False)

        out = _resolver()("stripe").resolve()

        assert connector_tree.resolve() in out.parents, (
            "expected the unsandboxed default to point into the working copy; "
            f"got {out}"
        )
        assert out.name == "stripe"

    def test_explicit_output_dir_still_wins(self, tmp_path):
        """Extraction must not have changed the caller-supplied branch."""
        explicit = tmp_path / "somewhere" / "else"

        assert _resolver()("stripe", str(explicit)) == explicit

    @pytest.mark.parametrize("canonical_id", ["stripe", "shopify", "some-new-api"])
    def test_the_sandbox_holds_for_any_connector_id(
        self, canonical_id, _sandbox_generated_connector_output
    ):
        out = _resolver()(canonical_id)

        assert _sandbox_generated_connector_output in out.parents
        assert out.name == canonical_id


class TestTreeGuard:
    """Arm ``_connector_tree_stays_clean`` itself."""

    def test_snapshot_sees_a_write_into_the_tree(
        self, connector_tree, snapshot_connector_tree
    ):
        """A file appearing in the tree must change the snapshot.

        This deliberately touches the tracked tree -- it is the only honest way
        to show the comparison discriminates. The probe is created and removed
        inside the test, so the autouse guard wrapping this very test still
        sees an unchanged tree at teardown.
        """
        probe = connector_tree / "public" / ".pytest-tree-guard-probe"
        before = snapshot_connector_tree()
        try:
            probe.write_text("probe")
            during = snapshot_connector_tree()
        finally:
            probe.unlink(missing_ok=True)
        after = snapshot_connector_tree()

        assert during != before, "snapshot did not notice an added file"
        assert after == before, "probe was not cleaned up"

    def test_snapshot_sees_an_edit_to_an_existing_file(
        self, connector_tree, snapshot_connector_tree
    ):
        """Size/mtime must move when a tracked file is rewritten.

        The real symptom was an in-place rewrite, not a new file, so the
        added-file control above is not sufficient on its own.
        """
        target = connector_tree / "public" / "stripe" / "latest.json"
        if not target.is_file():
            pytest.skip(f"{target} is not in this tree")

        import os

        original = target.read_bytes()
        st = os.stat(target)
        before = snapshot_connector_tree()
        try:
            target.write_bytes(original + b"\n")
            during = snapshot_connector_tree()
        finally:
            # Bytes alone are not enough: the guard keys on (size, mtime_ns),
            # and it failed this very test on the first run because rewriting
            # identical bytes still moves mtime. Put the timestamp back too.
            target.write_bytes(original)
            os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
        after = snapshot_connector_tree()

        rel = "public/stripe/latest.json"
        assert during[rel] != before[rel], "snapshot did not notice an in-place edit"
        assert after == before, "probe did not fully restore the tree"

    def test_the_snapshot_covers_the_tree_it_claims_to(
        self, connector_tree, snapshot_connector_tree
    ):
        """A snapshot of an empty or wrong directory compares equal to itself
        forever, so the guard would pass while watching nothing."""
        snap = snapshot_connector_tree()

        assert connector_tree.is_dir(), f"{connector_tree} does not exist"
        assert len(snap) > 100, f"suspiciously small denominator: {len(snap)}"
        assert any(p.startswith("public/") for p in snap)
        assert not any(p.endswith(".pyc") for p in snap)


def test_tools_dir_is_set_for_every_test_in_this_suite(monkeypatch):
    """The sandbox is autouse; a test that never asks for it is still covered."""
    import os

    tools_dir = os.getenv("TOOLS_DIR")

    assert tools_dir, "TOOLS_DIR was not set by the autouse sandbox fixture"
    assert Path(tools_dir).is_dir()
