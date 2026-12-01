"""
QA Error Classifier

Classifies export smoke test failures into hard-fail vs soft-fail categories.

Hard-fail: Indicates the connector is broken (runtime errors, code bugs)
Soft-fail: Indicates likely naming mismatch or configuration issues (not connector bugs)

VERSION: 1.0.0
"""

import re
import logging
from typing import Dict, Any, Tuple, Optional
from dataclasses import dataclass
from enum import Enum

logger = logging.getLogger(__name__)


class FailureCategory(str, Enum):
    """Classification of test failures"""
    HARD_FAIL = "hard_fail"   # Connector is broken (runtime error, code bug)
    SOFT_FAIL = "soft_fail"   # Likely naming mismatch or config issue
    SUCCESS = "success"        # Test passed


@dataclass
class FailureClassification:
    """Result of failure classification"""
    category: FailureCategory
    confidence: float  # 0.0-1.0
    reason: str
    is_retryable: bool
    metadata: Dict[str, Any]


class QAErrorClassifier:
    """
    Classifies QA test failures to distinguish connector bugs from naming mismatches.
    
    This enables A-then-C-soft strategy: try discovered resources first, then
    category defaults as non-blocking warnings.
    """
    
    # Runtime error markers (hard-fail)
    RUNTIME_ERROR_MARKERS = [
        "Traceback",
        "Exception",
        "TypeError",
        "AttributeError",
        "KeyError",
        "IndexError",
        "ValueError",
        "NameError",
        "ImportError",
        "SyntaxError",
        "IndentationError",
        "ZeroDivisionError",
        "RecursionError",
        "MemoryError",
    ]
    
    # Soft-fail markers (naming/config issues)
    SOFT_FAIL_MARKERS = [
        "unknown module",
        "unknown object",
        "unknown resource",
        "not found",
        "invalid module",
        "invalid object",
        "invalid resource",
        "no such table",
        "table does not exist",
        "collection not found",
        "endpoint not found",
        "missing 'object' parameter",
        "missing 'table' parameter",
        "missing required param",
        "resource not found",
        "module not found",
    ]
    
    def classify(
        self,
        test_name: str,
        operation: str,
        status_code: Optional[int],
        error_message: str,
        response_body: Optional[str] = None,
        test_result: Optional[Dict[str, Any]] = None,
    ) -> FailureClassification:
        """
        Classify a test failure.
        
        Args:
            test_name: Name of the test
            operation: Operation that failed (e.g., "export", "import")
            status_code: HTTP status code (if applicable)
            error_message: Error message from the test
            response_body: Response body (if available)
            test_result: Full test result dict (optional)
        
        Returns:
            FailureClassification with category and metadata
        """
        metadata = {
            "test_name": test_name,
            "operation": operation,
            "status_code": status_code,
            "error_message": error_message,
        }
        
        error_text = (error_message or "").lower()
        body_text = (response_body or "").lower()
        combined_text = f"{error_text} {body_text}"
        
        # Rule 1: Check for runtime errors (hard-fail)
        for marker in self.RUNTIME_ERROR_MARKERS:
            if marker.lower() in combined_text:
                return FailureClassification(
                    category=FailureCategory.HARD_FAIL,
                    confidence=0.95,
                    reason=f"Runtime error detected: {marker}",
                    is_retryable=False,
                    metadata={**metadata, "marker": marker},
                )
        
        # Rule 2: HTTP 5xx errors (hard-fail)
        if status_code and status_code >= 500:
            return FailureClassification(
                category=FailureCategory.HARD_FAIL,
                confidence=0.90,
                reason=f"Server error: HTTP {status_code}",
                is_retryable=True,  # Might be transient
                metadata={**metadata, "http_status": status_code},
            )
        
        # Rule 3: Check for soft-fail markers (naming/config issues)
        for marker in self.SOFT_FAIL_MARKERS:
            if marker in combined_text:
                return FailureClassification(
                    category=FailureCategory.SOFT_FAIL,
                    confidence=0.85,
                    reason=f"Likely naming mismatch: {marker}",
                    is_retryable=True,
                    metadata={**metadata, "marker": marker},
                )
        
        # Rule 4: HTTP 404/400 (likely soft-fail unless proven otherwise)
        if status_code == 404:
            return FailureClassification(
                category=FailureCategory.SOFT_FAIL,
                confidence=0.80,
                reason="HTTP 404 - resource not found (likely naming issue)",
                is_retryable=True,
                metadata={**metadata, "http_status": 404},
            )
        
        if status_code == 400:
            # 400 could be either hard or soft, lean toward soft for now
            return FailureClassification(
                category=FailureCategory.SOFT_FAIL,
                confidence=0.70,
                reason="HTTP 400 - bad request (check parameters/naming)",
                is_retryable=True,
                metadata={**metadata, "http_status": 400},
            )
        
        # Rule 5: JSON-RPC error (check error code/message)
        if test_result and "error" in test_result:
            err = test_result["error"]
            if isinstance(err, dict):
                err_code = err.get("code", 0)
                err_msg = err.get("message", "")
                
                # JSON-RPC error codes
                # -32700: Parse error (hard-fail)
                # -32600: Invalid Request (could be soft)
                # -32601: Method not found (soft-fail)
                # -32602: Invalid params (soft-fail)
                # -32603: Internal error (hard-fail)
                
                if err_code in [-32700, -32603]:
                    return FailureClassification(
                        category=FailureCategory.HARD_FAIL,
                        confidence=0.90,
                        reason=f"JSON-RPC internal error: {err_code}",
                        is_retryable=False,
                        metadata={**metadata, "jsonrpc_error_code": err_code},
                    )
                
                if err_code in [-32601, -32602]:
                    return FailureClassification(
                        category=FailureCategory.SOFT_FAIL,
                        confidence=0.85,
                        reason=f"JSON-RPC method/param issue: {err_code}",
                        is_retryable=True,
                        metadata={**metadata, "jsonrpc_error_code": err_code},
                    )
        
        # Default: Unclear failure, lean toward hard-fail for safety
        return FailureClassification(
            category=FailureCategory.HARD_FAIL,
            confidence=0.60,
            reason="Unclear failure (defaulting to hard-fail for safety)",
            is_retryable=False,
            metadata=metadata,
        )

