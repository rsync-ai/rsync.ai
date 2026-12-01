"""
Write Policy Loader Module

Manages policy overrides for write capability detection, enforcing explicit
precedence rules: deny > allow > threshold_override > detector_score.

This module also validates policy freshness and warns about expired overrides.

VERSION: 1.0.0
"""

import os
import yaml
import logging
from typing import Dict, Any, List, Optional
from datetime import datetime
from dataclasses import dataclass

from .write_detector import WriteCapabilityReport

logger = logging.getLogger(__name__)


@dataclass
class PolicyOverride:
    """Represents a single policy override entry"""
    connector: str
    override_type: str  # "deny", "allow", "threshold_override"
    reason: str = ""
    reviewed_by: str = ""
    reviewed_at: str = ""
    expires_at: Optional[str] = None
    last_validated_at: Optional[str] = None
    validation_method: Optional[str] = None
    threshold: Optional[float] = None  # For threshold_override only


class WritePolicyLoader:
    """
    Loads and applies write policy overrides from capability_rules.yaml.
    
    Precedence order (highest to lowest):
    1. explicit_deny - Always blocks destination capability
    2. explicit_allow - Always permits destination capability
    3. threshold_override - Uses detector confidence but with custom threshold
    4. detector_score - Standard detection logic (no override)
    """
    
    def __init__(self, rules_path: str = None):
        """
        Initialize policy loader.
        
        Args:
            rules_path: Path to capability_rules.yaml (optional)
        """
        if rules_path is None:
            rules_path = os.path.join(
                os.path.dirname(os.path.dirname(__file__)),
                "config",
                "capability_rules.yaml"
            )
        
        self.rules_path = rules_path
        self._policy_cache: Optional[Dict[str, Any]] = None
        self._load_policy()
    
    def _load_policy(self) -> None:
        """Load write policy from YAML file"""
        try:
            with open(self.rules_path, 'r') as f:
                rules = yaml.safe_load(f) or {}
                self._policy_cache = rules.get("write_policy", {})
                logger.debug(f"Loaded write policy from {self.rules_path}")
        except Exception as e:
            logger.warning(f"Failed to load write policy: {e}")
            self._policy_cache = {}

    def apply_overrides(
        self,
        connector_name: str,
        detector_result: WriteCapabilityReport,
    ) -> WriteCapabilityReport:
        """
        Apply policy overrides with explicit precedence.
        
        Precedence:
        1. Explicit deny → supports_destination=False
        2. Explicit allow → supports_destination=True
        3. Threshold override → use custom threshold
        4. Detector score → use detector result as-is
        
        Args:
            connector_name: Normalized connector name
            detector_result: Result from WriteCapabilityDetector
            
        Returns:
            WriteCapabilityReport (potentially overridden)
        """
        # Normalize connector name
        connector_lower = connector_name.lower().replace("-", "_").replace(" ", "_")
        
        # Get override lists
        api_saas_overrides = self._policy_cache.get("api_saas_destination_overrides", {})
        
        # Precedence 1: Explicit deny
        deny_override = self._find_override(connector_lower, api_saas_overrides.get("deny", []))
        if deny_override:
            logger.info(
                f"Policy DENY override for {connector_name}: {deny_override.reason}",
                extra={
                    "connector": connector_name,
                    "override_type": "deny",
                    "detector_decision": detector_result.supports_destination,
                    "final_decision": False,
                    "reviewed_by": deny_override.reviewed_by,
                }
            )
            
            return WriteCapabilityReport(
                supports_destination=False,
                confidence=0.0,
                threshold=detector_result.threshold,
                decision="explicit_policy_deny",
                evidence=[
                    f"Policy override: DENY",
                    f"Reason: {deny_override.reason}",
                    f"Reviewed by: {deny_override.reviewed_by} on {deny_override.reviewed_at}",
                ],
                write_endpoints=detector_result.write_endpoints,
                reason="explicit_policy_deny",
                policy_override=self._override_to_dict(deny_override),
                original_detector_result=detector_result,
            )
        
        # Precedence 2: Explicit allow
        allow_override = self._find_override(connector_lower, api_saas_overrides.get("allow", []))
        if allow_override:
            logger.info(
                f"Policy ALLOW override for {connector_name}: {allow_override.reason}",
                extra={
                    "connector": connector_name,
                    "override_type": "allow",
                    "detector_decision": detector_result.supports_destination,
                    "final_decision": True,
                    "reviewed_by": allow_override.reviewed_by,
                }
            )
            
            return WriteCapabilityReport(
                supports_destination=True,
                confidence=1.0,
                threshold=detector_result.threshold,
                decision="explicit_policy_allow",
                evidence=[
                    f"Policy override: ALLOW",
                    f"Reason: {allow_override.reason}",
                    f"Reviewed by: {allow_override.reviewed_by} on {allow_override.reviewed_at}",
                ],
                write_endpoints=detector_result.write_endpoints,
                reason="explicit_policy_allow",
                policy_override=self._override_to_dict(allow_override),
                original_detector_result=detector_result,
            )
        
        # Precedence 3: Threshold override
        threshold_override = self._find_override(
            connector_lower, 
            api_saas_overrides.get("threshold_override", [])
        )
        if threshold_override and threshold_override.threshold is not None:
            logger.info(
                f"Policy THRESHOLD override for {connector_name}: "
                f"threshold={threshold_override.threshold} (reason: {threshold_override.reason})",
                extra={
                    "connector": connector_name,
                    "override_type": "threshold",
                    "detector_decision": detector_result.supports_destination,
                    "detector_confidence": detector_result.confidence,
                    "custom_threshold": threshold_override.threshold,
                    "final_decision": detector_result.confidence >= threshold_override.threshold,
                    "reviewed_by": threshold_override.reviewed_by,
                }
            )
            
            # Use custom threshold instead of default
            custom_threshold = threshold_override.threshold
            supports_dest = detector_result.confidence >= custom_threshold
            
            return WriteCapabilityReport(
                supports_destination=supports_dest,
                confidence=detector_result.confidence,
                threshold=custom_threshold,
                decision=f"threshold_override_{custom_threshold}",
                evidence=detector_result.evidence + [
                    f"Policy override: CUSTOM THRESHOLD = {custom_threshold}",
                    f"Reason: {threshold_override.reason}",
                    f"Result: {'PASS' if supports_dest else 'FAIL'} (confidence={detector_result.confidence:.2f})",
                ],
                write_endpoints=detector_result.write_endpoints,
                reason=f"threshold_override_{custom_threshold}",
                policy_override=self._override_to_dict(threshold_override),
                original_detector_result=detector_result,
            )
        
        # Precedence 4: No override, use detector result
        logger.debug(f"No policy override for {connector_name}, using detector result")
        return detector_result
    
    def _find_override(
        self,
        connector_name: str,
        override_list: List[Dict[str, Any]],
    ) -> Optional[PolicyOverride]:
        """Find override for connector in list"""
        for entry in override_list:
            if entry.get("connector", "").lower().replace("-", "_") == connector_name:
                return PolicyOverride(
                    connector=entry["connector"],
                    override_type=entry.get("type", "unknown"),
                    reason=entry.get("reason", ""),
                    reviewed_by=entry.get("reviewed_by", ""),
                    reviewed_at=entry.get("reviewed_at", ""),
                    expires_at=entry.get("expires_at"),
                    last_validated_at=entry.get("last_validated_at"),
                    validation_method=entry.get("validation_method"),
                    threshold=entry.get("threshold"),
                )
        return None
    
    def _override_to_dict(self, override: PolicyOverride) -> Dict[str, Any]:
        """Convert PolicyOverride to dict"""
        return {
            "connector": override.connector,
            "override_type": override.override_type,
            "reason": override.reason,
            "reviewed_by": override.reviewed_by,
            "reviewed_at": override.reviewed_at,
            "expires_at": override.expires_at,
            "last_validated_at": override.last_validated_at,
            "validation_method": override.validation_method,
            "threshold": override.threshold,
        }
    
    def validate_policy_freshness(self) -> List[Dict[str, Any]]:
        """
        Check for expired policy overrides and return warnings.
        
        Returns:
            List of warning dictionaries for expired overrides
        """
        warnings = []
        now = datetime.now()
        
        api_saas_overrides = self._policy_cache.get("api_saas_destination_overrides", {})
        
        # Check all override types
        for override_type in ["deny", "allow", "threshold_override"]:
            override_list = api_saas_overrides.get(override_type, [])
            
            for entry in override_list:
                expires_at_str = entry.get("expires_at")
                if not expires_at_str:
                    continue
                
                try:
                    expires_at = datetime.fromisoformat(expires_at_str)
                    
                    if expires_at < now:
                        warning = {
                            "connector": entry.get("connector"),
                            "override_type": override_type,
                            "expires_at": expires_at_str,
                            "reviewed_by": entry.get("reviewed_by"),
                            "reason": entry.get("reason"),
                            "message": f"Policy override for {entry.get('connector')} expired on {expires_at_str}",
                        }
                        warnings.append(warning)
                        
                        logger.warning(
                            f"Expired policy override: {entry.get('connector')} "
                            f"({override_type}) expired on {expires_at_str}",
                            extra={
                                "connector": entry.get("connector"),
                                "override_type": override_type,
                                "expires_at": expires_at_str,
                                "reviewed_by": entry.get("reviewed_by"),
                                "alert": "policy_override_expired",
                            }
                        )
                
                except ValueError as e:
                    logger.error(f"Invalid expires_at date format: {expires_at_str} ({e})")
        
        return warnings
    
    def log_expired_overrides(self) -> None:
        """Log warnings for expired overrides (called at startup)"""
        warnings = self.validate_policy_freshness()
        
        if warnings:
            logger.warning(f"Found {len(warnings)} expired policy overrides:")
            for w in warnings:
                logger.warning(
                    f"  - {w['connector']} ({w['override_type']}): "
                    f"expired {w['expires_at']}, reviewed by {w['reviewed_by']}"
                )
            logger.warning(
                "ACTION REQUIRED: Review and update expired overrides in capability_rules.yaml"
            )
        else:
            logger.info("All policy overrides are current (none expired)")

