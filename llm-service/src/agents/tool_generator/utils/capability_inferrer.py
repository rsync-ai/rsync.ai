"""
Capability Inferrer Module

Automatically infers connector capabilities (Source/Destination/CDC) using a layered approach:
1. Connector-specific overrides (highest priority)
2. Documentation analysis (Context7 or LLM fallback)
3. Operation-based inference
4. Category defaults (fallback)

VERSION: 1.0.0
"""

import os
import re
import yaml
import logging
from typing import Dict, Any, List, Optional
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# Path to capability rules YAML
CAPABILITY_RULES_PATH = os.path.join(
    os.path.dirname(os.path.dirname(__file__)),
    "config",
    "capability_rules.yaml"
)


@dataclass
class InferredCapabilities:
    """Result of capability inference"""
    supports_source: bool = True
    supports_destination: bool = False
    supports_cdc: bool = False
    confidence: float = 0.5  # 0-1
    evidence: List[str] = field(default_factory=list)  # Reasoning
    source: str = "category_default"  # "override", "documentation", "operations", "category_default"
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "supports_source": self.supports_source,
            "supports_destination": self.supports_destination,
            "supports_cdc": self.supports_cdc,
            "confidence": self.confidence,
            "evidence": self.evidence,
            "source": self.source,
        }


# Cache for capability rules
_capability_rules_cache: Optional[Dict[str, Any]] = None


def load_capability_rules() -> Dict[str, Any]:
    """Load capability rules from YAML file"""
    global _capability_rules_cache
    
    if _capability_rules_cache is not None:
        return _capability_rules_cache
    
    try:
        with open(CAPABILITY_RULES_PATH, 'r') as f:
            _capability_rules_cache = yaml.safe_load(f) or {}
            logger.debug(f"Loaded capability rules from {CAPABILITY_RULES_PATH}")
            return _capability_rules_cache
    except Exception as e:
        logger.warning(f"Failed to load capability rules: {e}")
        return {}


def infer_capabilities(
    connector_name: str,
    category: str,
    operations: List[str] = None,
    documentation: str = None,
    doc_source: str = "unknown",  # "context7", "llm_knowledge", "none"
    capability_signals: Dict[str, Any] = None,
) -> InferredCapabilities:
    """
    Infer connector capabilities using a layered approach.
    
    Args:
        connector_name: Name of the connector (e.g., "mysql", "debezium", "hubspot")
        category: Connector category (e.g., "relational_db", "api_saas")
        operations: List of operation names the connector supports
        documentation: Raw documentation text (optional)
        doc_source: Source of documentation ("context7", "llm_knowledge", "none")
        capability_signals: Pre-extracted capability signals from documentation
        
    Returns:
        InferredCapabilities with supports_source, supports_destination, supports_cdc
    """
    rules = load_capability_rules()
    evidence = []
    
    # Normalize connector name
    connector_name_lower = connector_name.lower().replace("-", "_").replace(" ", "_")
    category_lower = category.lower().replace("-", "_")
    
    # ==========================================================================
    # 1. Check connector-specific overrides (highest priority)
    # ==========================================================================
    connector_overrides = rules.get("connector_overrides", {})
    if connector_name_lower in connector_overrides:
        override = connector_overrides[connector_name_lower]
        evidence.append(f"Using connector override for '{connector_name_lower}'")
        if override.get("reason"):
            evidence.append(f"Reason: {override['reason']}")
        
        logger.info(f"Capability inference using override for {connector_name_lower}")
        
        return InferredCapabilities(
            supports_source=override.get("supports_source", True),
            supports_destination=override.get("supports_destination", False),
            supports_cdc=override.get("supports_cdc", False),
            confidence=1.0,
            evidence=evidence,
            source="override",
        )
    
    # ==========================================================================
    # 2. Analyze documentation (if available)
    # ==========================================================================
    doc_confidence = {
        "context7": 0.9,
        "official_docs": 0.85,
        "web": 0.8,
        "openapi": 0.95,
        "openapi_spec": 0.95,
        "llm_knowledge": 0.7,
        "none": 0.0,
        "unknown": 0.5,
    }.get(doc_source, 0.5)
    
    doc_capabilities = None
    if capability_signals or documentation:
        doc_capabilities = _analyze_documentation(
            documentation=documentation,
            capability_signals=capability_signals,
            rules=rules,
        )
        
        if doc_capabilities:
            evidence.append(f"Documentation analysis (source: {doc_source})")
            evidence.extend(doc_capabilities.get("evidence", []))
    
    # ==========================================================================
    # 3. Analyze operations
    # ==========================================================================
    op_capabilities = None
    if operations:
        op_capabilities = _analyze_operations(operations, rules)
        if op_capabilities:
            evidence.append(f"Operation analysis: {len(operations)} operations")
            evidence.extend(op_capabilities.get("evidence", []))
    
    # ==========================================================================
    # 4. Apply category defaults (fallback)
    # ==========================================================================
    category_defaults = rules.get("category_defaults", {}).get(category_lower, {})
    
    # Merge results with priority: override > documentation > operations > category
    result = InferredCapabilities()
    
    # Start with category defaults
    result.supports_source = category_defaults.get("supports_source", True)
    result.supports_destination = category_defaults.get("supports_destination", False)
    result.supports_cdc = category_defaults.get("supports_cdc", False)
    result.source = "category_default"
    result.confidence = 0.5
    
    if category_defaults:
        evidence.append(f"Category defaults for '{category_lower}': source={result.supports_source}, dest={result.supports_destination}, cdc={result.supports_cdc}")
    
    # Override with operation-based inference (higher confidence)
    if op_capabilities:
        if op_capabilities.get("has_source"):
            result.supports_source = True
        if op_capabilities.get("has_destination"):
            result.supports_destination = True
        if op_capabilities.get("has_cdc"):
            result.supports_cdc = True
        result.source = "operations"
        result.confidence = 0.6
    
    # Override with documentation-based inference (higher confidence if from Context7)
    if doc_capabilities and doc_confidence > 0.5:
        # Only override if we have strong signals
        if doc_capabilities.get("source_count", 0) >= 2:
            result.supports_source = True
        if doc_capabilities.get("destination_count", 0) >= 2:
            result.supports_destination = True
        if doc_capabilities.get("cdc_count", 0) >= 1:
            result.supports_cdc = True
        result.source = "documentation"
        result.confidence = doc_confidence
    
    result.evidence = evidence

    # ==========================================================================
    # 5. CDC exposure policy (Debezium-backed, fail-closed)
    # ==========================================================================
    # Hard rule: CDC is ONLY advertised for Debezium-supported databases.
    # This prevents false positives from docs (e.g., "streaming" downloads, S3 replication)
    # and keeps UI/planner consistent with our production CDC implementation.
    cdc_policy = rules.get("cdc_policy", {}) if isinstance(rules, dict) else {}
    debezium_supported = set(
        (cdc_policy.get("debezium_supported_databases") or [])
        if isinstance(cdc_policy, dict)
        else []
    )

    db_categories = {"relational_db", "document_db", "wide_column_db"}
    allowed_cdc = bool(
        debezium_supported
        and category_lower in db_categories
        and connector_name_lower in debezium_supported
    )

    if result.supports_cdc != allowed_cdc:
        if allowed_cdc:
            evidence.append(
                f"CDC enabled by policy: '{connector_name_lower}' is in debezium_supported_databases"
            )
        else:
            evidence.append(
                "CDC disabled by policy: only Debezium-supported databases advertise CDC"
            )
        result.supports_cdc = allowed_cdc
        # Keep the original inference source/confidence; we are applying policy.
    
    logger.info(
        f"Capability inference for {connector_name}: "
        f"source={result.supports_source}, dest={result.supports_destination}, cdc={result.supports_cdc} "
        f"(confidence={result.confidence}, source={result.source})"
    )
    
    return result


def _analyze_documentation(
    documentation: str = None,
    capability_signals: Dict[str, Any] = None,
    rules: Dict[str, Any] = None,
) -> Optional[Dict[str, Any]]:
    """Analyze documentation for capability signals"""
    if not documentation and not capability_signals:
        return None
    
    # Use pre-extracted signals if available
    if capability_signals:
        return {
            "source_count": capability_signals.get("source_count", 0),
            "destination_count": capability_signals.get("destination_count", 0),
            "cdc_count": capability_signals.get("cdc_count", 0),
            "has_source": capability_signals.get("source_count", 0) > 0,
            "has_destination": capability_signals.get("destination_count", 0) > 0,
            "has_cdc": capability_signals.get("cdc_count", 0) > 0,
            "evidence": [
                f"Source indicators: {capability_signals.get('source_indicators', [])}",
                f"Destination indicators: {capability_signals.get('destination_indicators', [])}",
                f"CDC indicators: {capability_signals.get('cdc_indicators', [])}",
            ]
        }
    
    # Extract from raw documentation
    if not documentation:
        return None
    
    doc_lower = documentation.lower()
    inference_rules = rules.get("capability_inference", {})
    
    source_indicators = inference_rules.get("source_indicators", [])
    dest_indicators = inference_rules.get("destination_indicators", [])
    cdc_indicators = inference_rules.get("cdc_indicators", [])
    
    source_matches = [ind for ind in source_indicators if ind in doc_lower]
    dest_matches = [ind for ind in dest_indicators if ind in doc_lower]
    cdc_matches = [ind for ind in cdc_indicators if ind in doc_lower]
    
    return {
        "source_count": len(source_matches),
        "destination_count": len(dest_matches),
        "cdc_count": len(cdc_matches),
        "has_source": len(source_matches) > 0,
        "has_destination": len(dest_matches) > 0,
        "has_cdc": len(cdc_matches) > 0,
        "evidence": [
            f"Source keywords found: {source_matches[:5]}",
            f"Destination keywords found: {dest_matches[:5]}",
            f"CDC keywords found: {cdc_matches[:5]}",
        ]
    }


def _analyze_operations(
    operations: List[str],
    rules: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Analyze operations for capability signals"""
    if not operations:
        return None
    
    inference_rules = rules.get("capability_inference", {})
    
    source_ops = set(inference_rules.get("source_operations", []))
    dest_ops = set(inference_rules.get("destination_operations", []))
    cdc_ops = set(inference_rules.get("cdc_operations", []))
    
    # Normalize operation names
    ops_normalized = {op.lower().replace("-", "_") for op in operations}
    
    source_matches = ops_normalized & source_ops
    dest_matches = ops_normalized & dest_ops
    cdc_matches = ops_normalized & cdc_ops
    
    return {
        "has_source": len(source_matches) > 0,
        "has_destination": len(dest_matches) > 0,
        "has_cdc": len(cdc_matches) > 0,
        "source_ops": list(source_matches),
        "dest_ops": list(dest_matches),
        "cdc_ops": list(cdc_matches),
        "evidence": [
            f"Source operations: {list(source_matches)}",
            f"Destination operations: {list(dest_matches)}",
            f"CDC operations: {list(cdc_matches)}",
        ]
    }
