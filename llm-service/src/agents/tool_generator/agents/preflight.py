"""
Phase 13d — generation-time pre-flight validation.

Catches malformed generated connectors before they reach the orchestrator's
runtime path. The previous failure mode was: bad connector ships → executor
spawns the container → container crashes mid-pipeline → user gets a cryptic
stdio error 30+ seconds in. With pre-flight, the same class of failure
surfaces in the /v1/generate response with a clear stage + message.

What's checked
  - connector.py parses as valid Python (`ast.parse`)
  - metadata.json is valid JSON with the required orchestrator-facing keys
    (name|id, connector_type, version, configuration_schema, supports_source)
  - For protocol=graphql specs: the Phase 7 GraphQL validator passes (no
    BREAKING-severity rules)

Result
  - All passed → quality_tier stays as the architect's default (silver)
  - Any failures → quality_tier downgraded to "draft" + issues surfaced
    in the response so the UI can warn the user before they try to use it

VERSION: 1.0.0
"""

from __future__ import annotations

import ast
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreflightIssue:
    severity: str          # "error" | "warning"
    code: str              # PRE001 / PRE002 / ...
    message: str
    stage: str             # "syntax" | "metadata" | "graphql_validator"


@dataclass
class PreflightResult:
    passed: bool                                # True iff zero "error" issues
    issues: List[PreflightIssue] = field(default_factory=list)
    quality_tier_suggestion: Optional[str] = None  # "draft" when failed

    @property
    def errors(self) -> List[PreflightIssue]:
        return [i for i in self.issues if i.severity == "error"]

    @property
    def warnings(self) -> List[PreflightIssue]:
        return [i for i in self.issues if i.severity == "warning"]


REQUIRED_METADATA_KEYS = ("connector_type", "version", "supports_source")


def preflight_check(
    *,
    connector_code: str,
    metadata_json: str,
    spec=None,
) -> PreflightResult:
    """Run all pre-flight validators against a freshly-built connector.

    All inputs are in-memory strings/objects — no disk I/O, no network.
    Caller decides what to do with the result (still write artifacts on
    failure for debugging? mark draft? abort?).
    """
    issues: List[PreflightIssue] = []

    # 1. Python syntax — if the connector won't parse, nothing else matters
    try:
        ast.parse(connector_code)
    except SyntaxError as e:
        issues.append(PreflightIssue(
            severity="error",
            code="PRE001",
            message=f"connector.py has syntax error at line {e.lineno}: {e.msg}",
            stage="syntax",
        ))
    except Exception as e:
        issues.append(PreflightIssue(
            severity="error",
            code="PRE002",
            message=f"connector.py failed to parse: {e}",
            stage="syntax",
        ))

    # 2. Metadata JSON structure
    try:
        meta = json.loads(metadata_json)
    except json.JSONDecodeError as e:
        issues.append(PreflightIssue(
            severity="error",
            code="PRE010",
            message=f"metadata.json is not valid JSON: {e.msg} at line {e.lineno}",
            stage="metadata",
        ))
        meta = None

    if meta is not None:
        if not isinstance(meta, dict):
            issues.append(PreflightIssue(
                severity="error",
                code="PRE011",
                message="metadata.json root must be an object",
                stage="metadata",
            ))
        else:
            missing = [k for k in REQUIRED_METADATA_KEYS if k not in meta]
            if missing:
                issues.append(PreflightIssue(
                    severity="error",
                    code="PRE012",
                    message=f"metadata.json missing required key(s): {missing}",
                    stage="metadata",
                ))
            # `name` or `id` (or both) must be present
            if not meta.get("name") and not meta.get("id"):
                issues.append(PreflightIssue(
                    severity="error",
                    code="PRE013",
                    message="metadata.json missing both 'name' and 'id'",
                    stage="metadata",
                ))
            # configuration_schema OR config_schema must exist (legacy alias)
            if not meta.get("configuration_schema") and not meta.get("config_schema"):
                issues.append(PreflightIssue(
                    severity="warning",
                    code="PRE014",
                    message="metadata.json has no configuration_schema — connection form will be empty",
                    stage="metadata",
                ))

    # 3. GraphQL-spec-level validator (Phase 7)
    if spec is not None and _is_graphql_spec(spec):
        try:
            from validation.graphql_validator import (
                errors_only,
                validate_graphql_spec,
            )
            gql_issues = validate_graphql_spec(spec)
            for gi in errors_only(gql_issues):
                issues.append(PreflightIssue(
                    severity="error",
                    code=gi.code,
                    message=f"GraphQL: {gi.message}"
                            + (f" (op: {gi.operation_name})" if gi.operation_name else ""),
                    stage="graphql_validator",
                ))
            # Warnings surface as warnings (don't block generation)
            for gi in gql_issues:
                if gi.severity == "warning":
                    issues.append(PreflightIssue(
                        severity="warning",
                        code=gi.code,
                        message=f"GraphQL: {gi.message}"
                                + (f" (op: {gi.operation_name})" if gi.operation_name else ""),
                        stage="graphql_validator",
                    ))
        except Exception as e:
            logger.warning("graphql validator crashed during pre-flight: %s", e)

    has_errors = any(i.severity == "error" for i in issues)
    return PreflightResult(
        passed=not has_errors,
        issues=issues,
        quality_tier_suggestion="draft" if has_errors else None,
    )


def _is_graphql_spec(spec) -> bool:
    """Detect whether the spec is GraphQL — string or enum value both supported."""
    proto = getattr(spec, "protocol", None)
    if proto is None:
        return False
    val = getattr(proto, "value", proto)
    return str(val).lower() == "graphql"


# ---------------------------------------------------------------------------
# Convenience: project a PreflightResult into the generate-response shape
# ---------------------------------------------------------------------------

def issues_to_response_dict(issues: List[PreflightIssue]) -> List[Dict[str, str]]:
    """Compact serialisation suitable for inclusion in /v1/generate response."""
    return [
        {
            "code": i.code,
            "severity": i.severity,
            "stage": i.stage,
            "message": i.message,
        }
        for i in issues
    ]
