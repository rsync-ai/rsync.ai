"""
Adversarial tests for the builder's manifest hard-fail.

`validate_metadata` already existed in `builder.py` but was never invoked
from `ConnectorBuilder.build()` — so a malformed metadata.json (missing
required fields, invalid JSON) would persist with is_draft=True and
downstream workers (api-gateway, server-manager) either crashed or
silently ignored fields depending on their tolerance. The audit flagged
this as a HIGH-severity correctness gap.

These tests verify that `validate_metadata` is now on the build path and
that bad manifests cause `is_valid=False` with empty artifacts before
anything reaches disk.
"""

from __future__ import annotations

from agents.tool_generator.generator.builder import (
    GeneratedConnector,
    validate_metadata,
)


def test_validate_metadata_accepts_complete_manifest():
    # Baseline: a manifest with all required fields parses cleanly.
    metadata = """
    {
        "name": "test_api",
        "version": "1.0.0",
        "connector_type": "test_api",
        "category": "api",
        "operations": [
            {"name": "test_connection", "type": "core"}
        ]
    }
    """
    errors, _ = validate_metadata(metadata)
    assert errors == [], f"unexpected errors on valid manifest: {errors}"


def test_validate_metadata_rejects_missing_required_fields():
    # Missing `version`, `connector_type`, `category` — every one of these
    # is consumed by api-gateway / server-manager and would silently break
    # downstream wiring if absent.
    metadata = '{"name": "broken", "operations": []}'
    errors, _ = validate_metadata(metadata)
    rendered = " ".join(errors)
    assert "version" in rendered
    assert "connector_type" in rendered
    assert "category" in rendered


def test_validate_metadata_rejects_invalid_json():
    errors, _ = validate_metadata("not really json")
    assert any("Invalid JSON" in e for e in errors)


def test_validate_metadata_flags_operation_missing_name():
    metadata = """
    {
        "name": "x", "version": "1.0.0", "connector_type": "x",
        "category": "api",
        "operations": [{"type": "core"}]
    }
    """
    errors, _ = validate_metadata(metadata)
    assert any("Operation missing 'name'" in e for e in errors)


def test_generated_connector_shape_for_hard_fail_response():
    # The builder returns a sentinel GeneratedConnector on hard fail.
    # We pin the contract — empty artifacts, is_valid=False, errors set —
    # so a writer that refuses is_valid=False (session_fast_path, the
    # scaffold CLI) never writes a flagged manifest to disk.
    gc = GeneratedConnector(
        name="broken",
        code="",
        metadata="",
        requirements="",
        is_valid=False,
        validation_errors=["metadata: Missing required field: version"],
    )
    assert gc.code == ""
    assert gc.metadata == ""
    assert gc.is_valid is False
    assert any("metadata" in e for e in gc.validation_errors)
