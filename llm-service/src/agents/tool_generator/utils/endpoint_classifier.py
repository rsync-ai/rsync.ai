"""
Endpoint Classifier Module

Determines whether an API endpoint represents:
1. Data write operations (bulk import, record creation)
2. Operational endpoints (auth, webhooks, account management)
3. Read-only endpoints

This classifier is used by WriteCapabilityDetector to accurately identify
destination capabilities for API/SaaS connectors.

VERSION: 1.0.0
"""

import re
import logging
from typing import Any, List, Optional, Set
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class ApiEndpoint:
    """Represents a single API endpoint"""
    path: str
    method: str
    description: str = ""
    
    def __str__(self) -> str:
        return f"{self.method} {self.path}"


class EndpointClassifier:
    """
    Classifies API endpoints as data write, operational, or read-only.
    
    Classification rules (applied in order):
    1. Check for bulk file import patterns → data write (HIGHEST PRIORITY)
    2. Check for operational patterns → operational (NOT data write)
    3. Check for data write patterns → data write
    4. Default to read-only if no match
    """
    
    # Bulk file import patterns (EXCEPTION: these ARE data writes)
    BULK_FILE_IMPORT_PATTERNS = {
        "bulk.*upload",
        "bulk.*import",
        "import.*csv",
        "import.*json",
        "import.*file",
        "batch.*upload",
        "batch.*import",
        "data.*import",
        "records.*import",
        "users.*import",
        "contacts.*import",
        "/import/",
        "/bulk/",
    }
    
    # Operational patterns (NOT data writes)
    OPERATIONAL_PATTERNS = {
        # Authentication & authorization
        "auth": ["login", "logout", "signin", "signout", "token", "refresh", "oauth", "authorize"],
        
        # Account & user management
        "account": ["account", "profile", "settings", "preferences", "user/me", "whoami"],
        
        # Sessions & state
        "sessions": ["session", "logout", "signin"],
        
        # Webhooks & notifications
        "webhooks": ["webhook", "notification", "subscribe", "unsubscribe"],
        
        # Subscriptions & billing
        "subscriptions": ["subscription", "billing", "invoice", "payment", "plan"],
        
        # Metadata & system
        # NOTE: avoid overly-generic substrings (e.g. "info" matches "information")
        "meta": ["metadata", "schema", "ping", "health", "status", "version"],
        
        # File operations (generic file upload/download, NOT bulk data import)
        "file_ops": ["upload", "download", "attachment", "file", "document"],
    }
    
    # Data write indicators (these ARE data writes)
    DATA_WRITE_INDICATORS = {
        # CRUD operations on data resources
        "create", "insert", "add", "post", "put", "update", "upsert", "delete", "remove",
        
        # Bulk operations
        "batch", "bulk", "mass",
        
        # Data-specific verbs
        "sync", "migrate", "replicate",
    }
    
    # Data resource nouns (entities that represent business data)
    DATA_RESOURCE_NOUNS = {
        "user", "customer", "contact", "lead", "account", "company", "organization",
        "ticket", "issue", "task", "project", "record", "item", "product", "order",
        "deal", "opportunity", "campaign", "email", "message", "note", "comment",
        "invoice", "payment", "transaction", "event", "log", "report", "document",
        "file", "folder", "asset", "media", "image", "video", "attachment",
    }
    
    # Read-only indicators
    READ_ONLY_INDICATORS = {
        "get", "list", "search", "find", "query", "read", "retrieve", "fetch", "export",
    }
    
    def __init__(self):
        # Pre-compile regex patterns for efficiency
        self._bulk_import_regex = [
            re.compile(pattern, re.IGNORECASE) 
            for pattern in self.BULK_FILE_IMPORT_PATTERNS
        ]
    
    def is_data_write_endpoint(self, endpoint: ApiEndpoint) -> bool:
        """
        Determine if an endpoint represents a data write operation.
        
        Priority order:
        1. Bulk file import patterns → TRUE (exception to file ops rule)
        2. Operational patterns → FALSE
        3. Data write patterns → TRUE
        4. Default → FALSE
        
        Args:
            endpoint: The API endpoint to classify
            
        Returns:
            True if endpoint is a data write operation
        """
        path_lower = endpoint.path.lower()
        method_upper = endpoint.method.upper()
        desc_lower = endpoint.description.lower()
        
        # PRIORITY 1: Check for bulk file import (EXCEPTION)
        if self._matches_bulk_import(endpoint):
            logger.debug(f"{endpoint} classified as bulk file import (data write)")
            return True
        
        # PRIORITY 2: Check for operational patterns (NOT data writes)
        if self._matches_operational(endpoint):
            logger.debug(f"{endpoint} classified as operational (not data write)")
            return False
        
        # PRIORITY 3: Check for standard data write patterns
        
        # HTTP method check (POST/PUT/PATCH/DELETE are potential writes)
        if method_upper not in {"POST", "PUT", "PATCH", "DELETE"}:
            logger.debug(f"{endpoint} classified as read-only (GET method)")
            return False
        
        # Check for data write verbs in path or description
        combined_text = f"{path_lower} {desc_lower}"
        has_write_verb = any(
            verb in combined_text 
            for verb in self.DATA_WRITE_INDICATORS
        )
        
        # Check for data resource nouns
        has_data_noun = any(
            noun in combined_text 
            for noun in self.DATA_RESOURCE_NOUNS
        )
        
        # Endpoint is a data write if:
        # - Write method (POST/PUT/PATCH/DELETE) AND
        # - Has write verb OR has data resource noun
        is_write = has_write_verb or has_data_noun
        
        logger.debug(
            f"{endpoint} classified as {'data write' if is_write else 'non-data write'} "
            f"(write_verb={has_write_verb}, data_noun={has_data_noun})"
        )
        
        return is_write
    
    def _matches_bulk_import(self, endpoint: ApiEndpoint) -> bool:
        """Check if endpoint matches bulk file import patterns"""
        combined = f"{endpoint.path} {endpoint.description}".lower()
        
        for pattern in self._bulk_import_regex:
            if pattern.search(combined):
                return True
        
        return False
    
    def _matches_operational(self, endpoint: ApiEndpoint) -> bool:
        """Check if endpoint matches operational patterns"""
        combined = f"{endpoint.path} {endpoint.description}".lower()
        
        for category, patterns in self.OPERATIONAL_PATTERNS.items():
            for pattern in patterns:
                if pattern in combined:
                    logger.debug(f"{endpoint} matched operational pattern: {category}/{pattern}")
                    return True
        
        return False

    def get_data_write_endpoints(
        self, 
        endpoints: List[ApiEndpoint]
    ) -> List[ApiEndpoint]:
        """
        Filter to only data write endpoints.
        
        Args:
            endpoints: List of API endpoints
            
        Returns:
            List of endpoints classified as data writes
        """
        return [ep for ep in endpoints if self.is_data_write_endpoint(ep)]

