"""
Write Capability Detector Module

Determines if an API/SaaS connector supports destination (write) capabilities
using a deterministic, confidence-based approach.

This module analyzes API documentation and endpoints to infer whether a connector
can be used as a data destination (i.e., supports writing/importing data).

VERSION: 1.0.0
"""

import re
import logging
from typing import Dict, Any, List, Optional
from dataclasses import dataclass, field

from .endpoint_classifier import EndpointClassifier, ApiEndpoint

logger = logging.getLogger(__name__)


@dataclass
class WriteCapabilityReport:
    """
    Result of write capability detection.
    
    Attributes:
        supports_destination: Whether connector supports destination writes
        confidence: Confidence score (0.0 - 1.0)
        threshold: Threshold used for decision (default 0.7)
        decision: Human-readable decision reason
        evidence: List of evidence items
        write_endpoints: List of detected data write endpoints
        reason: Override reason if policy applied
        policy_override: Policy override details if applied
        original_detector_result: Original detector result before policy (if overridden)
    """
    supports_destination: bool
    confidence: float
    threshold: float = 0.7
    decision: str = ""
    evidence: List[str] = field(default_factory=list)
    write_endpoints: List[str] = field(default_factory=list)
    reason: str = ""
    policy_override: Optional[Dict[str, Any]] = None
    original_detector_result: Optional['WriteCapabilityReport'] = None
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for metadata storage"""
        result = {
            "version": "1.0.0",
            "supports_destination": self.supports_destination,
            "confidence": self.confidence,
            "threshold": self.threshold,
            "decision": self.decision,
            "evidence": self.evidence,
            "write_endpoints": self.write_endpoints,
        }
        
        if self.reason:
            result["reason"] = self.reason
        
        if self.policy_override:
            result["policy_override"] = self.policy_override
        
        if self.original_detector_result:
            result["original_detector_result"] = {
                "confidence": self.original_detector_result.confidence,
                "decision": self.original_detector_result.decision,
            }
        
        return result


class WriteCapabilityDetector:
    """
    Detects write capabilities for API/SaaS connectors using deterministic rules.
    
    Confidence formula:
    - Base: +0.5 if ≥2 data write endpoints (else fail-fast)
    - Bulk support: +0.2 if bulk keywords found
    - Data resources: +0.1 if data resource nouns found
    - Extra endpoints: +0.1 per additional write endpoint (capped at +0.3)
    - Read-only penalty: -0.3 if read-only indicators dominate
    
    Threshold: 0.7 (configurable via policy)
    """
    
    # Bulk operation keywords
    BULK_KEYWORDS = {
        "bulk", "batch", "mass", "import", "migrate", "sync", "replicate",
        "multi", "multiple", "many", "all",
    }
    
    # Read-only indicators (penalty if dominant)
    READ_ONLY_INDICATORS = {
        "read-only", "readonly", "read only", "view-only", "viewonly",
        "cannot create", "cannot update", "cannot delete", "cannot modify",
        "does not support write", "does not support import",
        "export only", "read access only",
    }
    
    def __init__(self, default_threshold: float = 0.7):
        """
        Initialize detector.
        
        Args:
            default_threshold: Default confidence threshold for destination support
        """
        self.default_threshold = default_threshold
        self.classifier = EndpointClassifier()
    
    def detect_write_capability(
        self,
        connector_name: str,
        endpoints: List[ApiEndpoint],
        documentation: str = "",
        resources: List[Dict[str, Any]] = None,
        is_graphql: Optional[bool] = None,
    ) -> WriteCapabilityReport:
        """
        Detect write capability for a connector.

        Args:
            connector_name: Name of the connector
            endpoints: List of API endpoints
            documentation: Full API documentation text
            resources: List of API resources (optional)

        Returns:
            WriteCapabilityReport with decision and evidence
        """
        logger.info(f"Detecting write capability for {connector_name}")

        evidence = []
        confidence = 0.0

        # Step 1: Filter to data write endpoints
        write_endpoints = self.classifier.get_data_write_endpoints(endpoints)
        write_endpoint_paths = [f"{ep.method} {ep.path}" for ep in write_endpoints]

        # Step 1b: For GraphQL connectors, REST verbs aren't the write signal —
        # mutations are. Detect GraphQL mutation names in the docs and treat
        # each as a virtual write endpoint. Without this any GraphQL connector
        # (Shopify Admin, GitHub v4, Linear, Hasura, Apollo-fronted backends)
        # gets supports_destination=False even when it clearly supports writes.
        # If is_graphql is True (caller-detected) but no mutation names surfaced
        # in the docs (common when the docs page is a high-level landing page),
        # we still emit two placeholder mutations so the FAIL-FAST gate clears —
        # GraphQL APIs that don't support mutations are vanishingly rare and the
        # downstream architect's introspection step is the authoritative check.
        graphql_mutations = _detect_graphql_mutations(documentation or "")
        if not graphql_mutations and is_graphql is None:
            is_graphql = _looks_like_graphql(connector_name, documentation or "")
        if not graphql_mutations and is_graphql:
            graphql_mutations = ["__graphql_mutation_default_create", "__graphql_mutation_default_update"]
        if graphql_mutations:
            virtual_eps = [f"MUTATION {m}" for m in graphql_mutations[:50]]
            # Avoid double-counting if the caller already passed mutations as endpoints.
            existing = set(write_endpoint_paths)
            for ve in virtual_eps:
                if ve not in existing:
                    write_endpoint_paths.append(ve)
            evidence.append(
                f"Found {len(graphql_mutations)} GraphQL mutation(s) in docs "
                f"(treated as write endpoints)"
            )

        evidence.append(f"Analyzed {len(endpoints)} total endpoints")
        evidence.append(f"Found {len(write_endpoints)} data write endpoints")

        # Effective write-endpoint count combines REST endpoints + GraphQL mutations.
        effective_write_count = len(write_endpoints) + len(graphql_mutations)

        # FAIL-FAST: Require at least 2 data write endpoints (REST + GraphQL combined)
        if effective_write_count < 2:
            logger.info(
                f"{connector_name}: FAIL-FAST - only {effective_write_count} write endpoints (need ≥2)"
            )
            return WriteCapabilityReport(
                supports_destination=False,
                confidence=0.0,
                threshold=self.default_threshold,
                decision="insufficient_write_endpoints",
                evidence=evidence + [
                    f"FAIL-FAST: Only {effective_write_count} data write endpoints (need ≥2)"
                ],
                write_endpoints=write_endpoint_paths,
            )

        # Base confidence: +0.5 for having ≥2 write endpoints
        confidence += 0.5
        evidence.append(f"Base confidence +0.5 (≥2 write endpoints)")
        
        # Step 2: Check for bulk operation support (+0.2)
        doc_lower = documentation.lower()
        has_bulk = any(keyword in doc_lower for keyword in self.BULK_KEYWORDS)
        
        if has_bulk:
            confidence += 0.2
            evidence.append(f"Bulk operation support detected +0.2")
        
        # Step 3: Check for data resource nouns (+0.1)
        has_data_resources = any(
            noun in doc_lower 
            for noun in self.classifier.DATA_RESOURCE_NOUNS
        )
        
        if has_data_resources:
            confidence += 0.1
            evidence.append(f"Data resource nouns detected +0.1")
        
        # Step 4: Extra write endpoints bonus (+0.1 each, capped at +0.3)
        extra_endpoints = effective_write_count - 2
        if extra_endpoints > 0:
            bonus = min(extra_endpoints * 0.1, 0.3)
            confidence += bonus
            evidence.append(f"Extra write endpoints +{bonus:.1f} ({extra_endpoints} endpoints)")
        
        # Step 5: Read-only penalty (-0.3)
        read_only_count = sum(
            1 for indicator in self.READ_ONLY_INDICATORS
            if indicator in doc_lower
        )
        
        if read_only_count >= 2:
            confidence -= 0.3
            evidence.append(f"Read-only indicators found -{0.3} ({read_only_count} indicators)")
        
        # Clamp confidence to [0.0, 1.0]
        confidence = max(0.0, min(1.0, confidence))
        # Stabilize confidence for determinism + test reliability
        confidence = round(confidence, 2)
        
        # Make decision based on threshold
        supports_destination = confidence >= self.default_threshold
        decision = "pass" if supports_destination else "fail"
        
        evidence.append(f"Final confidence: {confidence:.2f} (threshold: {self.default_threshold})")
        evidence.append(f"Decision: {decision}")
        
        logger.info(
            f"{connector_name}: confidence={confidence:.2f}, "
            f"threshold={self.default_threshold}, decision={decision}",
            extra={
                "connector": connector_name,
                "category": "api_saas",
                "confidence": confidence,
                "threshold": self.default_threshold,
                "decision": decision,
                "write_endpoints_count": len(write_endpoints),
                "detector_version": "1.0.0",
            }
        )
        
        return WriteCapabilityReport(
            supports_destination=supports_destination,
            confidence=confidence,
            threshold=self.default_threshold,
            decision=decision,
            evidence=evidence,
            write_endpoints=write_endpoint_paths,
        )


# ---------------------------------------------------------------------------
# GraphQL mutation detection
# ---------------------------------------------------------------------------

# Conventional mutation-name suffixes used by Shopify Admin, GitHub v4,
# Linear, Hasura-generated schemas, and most Apollo-fronted backends.
# Names are matched as whole words after camel/PascalCase split.
_GRAPHQL_MUTATION_VERB_SUFFIXES = (
    "create", "update", "delete", "remove", "insert", "add", "save",
    "upsert", "destroy", "patch", "set", "unset", "publish", "unpublish",
    "archive", "unarchive", "duplicate", "clone", "merge", "split",
    "activate", "deactivate", "enable", "disable",
    "send", "import", "export",
)

# `type Mutation { ... }` SDL fragment — when present, capture every field
# declared inside as a mutation name.
_GRAPHQL_MUTATION_TYPE_RE = re.compile(
    r"\btype\s+Mutation\s*\{([^}]+)\}", re.DOTALL | re.IGNORECASE,
)
_GRAPHQL_MUTATION_FIELD_RE = re.compile(
    r"(?:^|\n)\s*([A-Za-z_][A-Za-z0-9_]*)\s*(?:\([^)]*\))?\s*:", re.MULTILINE,
)

# `mutation { fooBar(...) }` operation blocks — capture top-level field names.
_GRAPHQL_MUTATION_BLOCK_RE = re.compile(
    r"\bmutation\b[^{}]*\{([^{}]+)\}", re.IGNORECASE,
)
_GRAPHQL_MUTATION_CALL_RE = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(", re.MULTILINE,
)

# Bare mutation names that appear in prose, e.g. "Call productCreate to ..."
# These need the verb suffix to be a "Mutation-shaped" identifier.
_GRAPHQL_MUTATION_NAME_RE = re.compile(
    r"\b([a-z][a-zA-Z0-9]*(?:" + "|".join(
        v.capitalize() for v in _GRAPHQL_MUTATION_VERB_SUFFIXES
    ) + r"))\b"
)


def _looks_like_graphql(connector_name: str, documentation: str) -> bool:
    """Heuristic: is this connector a GraphQL API?

    A 'yes' here lets the write detector pass FAIL-FAST when the docs are too
    sparse to name specific mutations. False positives are cheap (the architect
    will still need a query/mutation registry to actually wire writes); false
    negatives silently flip supports_destination off.
    """
    name = (connector_name or "").lower()
    if "graphql" in name or name.endswith("-gql") or "-gql-" in name:
        return True
    doc = (documentation or "").lower()
    # Require multiple strong signals to call it GraphQL purely from docs.
    score = 0
    for marker in (
        "graphql endpoint", "graphql api", "graphql schema",
        "type query", "type mutation", "type subscription",
        "/graphql", "application/graphql",
        "query {", "mutation {", "subscription {",
        "schema {", "introspection",
    ):
        if marker in doc:
            score += 1
            if score >= 2:
                return True
    return False


def _detect_graphql_mutations(documentation: str) -> List[str]:
    """Return a de-duplicated list of GraphQL mutation names found in docs.

    Strategy (in order):
      1. Parse `type Mutation { ... }` SDL fragments — authoritative.
      2. Parse `mutation { ... }` operation block fields — authoritative.
      3. Scan prose for camelCase identifiers ending in a write verb suffix
         (e.g. productCreate, orderUpdate, customerDelete). Lower-confidence
         but catches docs that describe mutations without showing SDL.
    """
    if not documentation or "mutation" not in documentation.lower():
        # Cheap fast-exit: no mutation token anywhere → not a GraphQL doc.
        return []

    seen: Dict[str, None] = {}

    # 1. SDL blocks: `type Mutation { fooCreate(...): Foo, ... }`
    for body_match in _GRAPHQL_MUTATION_TYPE_RE.finditer(documentation):
        body = body_match.group(1)
        for fname_match in _GRAPHQL_MUTATION_FIELD_RE.finditer(body):
            name = fname_match.group(1).strip()
            if name and name.lower() not in {"mutation", "query", "subscription"}:
                seen.setdefault(name, None)

    # 2. Operation blocks: `mutation { fooBar(...) { ... } }`
    for body_match in _GRAPHQL_MUTATION_BLOCK_RE.finditer(documentation):
        body = body_match.group(1)
        for call_match in _GRAPHQL_MUTATION_CALL_RE.finditer(body):
            name = call_match.group(1).strip()
            if name:
                seen.setdefault(name, None)

    # 3. Prose mention of `xxxCreate / xxxUpdate / ...` identifiers.
    for name_match in _GRAPHQL_MUTATION_NAME_RE.finditer(documentation):
        name = name_match.group(1).strip()
        # Skip obvious false positives — common English compound words.
        low = name.lower()
        if low in {"create", "update", "delete", "remove", "insert", "save"}:
            continue
        seen.setdefault(name, None)

    return list(seen.keys())

