"""
Field Templates and Category-Specific Enums

This module provides:
1. Category-scoped format/compression sets
2. Reusable field templates for common connector configs
3. Helper functions to build config fields with appropriate enums

Version: 1.0.0
"""

from typing import Dict, List, Any

# Import schemas in a way that works both:
# - when running as a package (inside Docker: `python -m src.agents.tool_generator.service`)
# - when running locally via sys.path hacks in some modules/tests
try:
    # Docker/package mode
    from src.agents.tool_generator.schemas.spec import ConfigField, ParameterType
except Exception:
    # Local/dev mode (tool_generator dir on sys.path)
    from schemas.spec import ConfigField, ParameterType

# =============================================================================
# CATEGORY-SPECIFIC FORMAT & COMPRESSION SETS
# =============================================================================
# These define what formats/compressions are sensible for each connector category.
# The UI will only show options from these sets based on the connector's category.

CATEGORY_FORMAT_SETS = {
    "cloud_storage": {
        "formats": ["csv", "tsv", "json", "jsonl", "parquet", "avro", "orc", "arrow", "xlsx"],
        "compressions": ["none", "gzip", "bzip2", "snappy", "lz4", "zstd"],
    },
    "data_warehouse": {
        "formats": ["csv", "json", "jsonl", "parquet", "avro", "orc", "arrow"],
        "compressions": ["none", "gzip", "snappy", "zstd"],
    },
    "relational_db": {
        "formats": ["csv", "json"],
        "compressions": ["none", "gzip"],
    },
    "document_db": {
        "formats": ["json"],
        "compressions": ["none", "gzip"],
    },
    "api_saas": {
        "formats": ["json"],
        "compressions": ["none"],
    },
    "streaming": {
        "formats": ["json", "avro"],
        "compressions": ["none", "gzip", "snappy", "lz4"],
    },
    "wide_column_db": {
        "formats": ["json", "csv"],
        "compressions": ["none", "gzip"],
    },
}

# =============================================================================
# FORMAT-TO-DEPENDENCY MAPPING
# =============================================================================
# Automatically inject Python dependencies based on advertised formats

FORMAT_DEPENDENCIES = {
    "parquet": "pyarrow>=14.0.0",
    "arrow": "pyarrow>=14.0.0",
    "orc": "pyarrow>=14.0.0",
    "avro": "fastavro>=1.8.0",
    "xlsx": "openpyxl>=3.1.0",
}

COMPRESSION_DEPENDENCIES = {
    "snappy": "python-snappy>=0.6.0",
    "lz4": "lz4>=4.3.0",
    "zstd": "zstandard>=0.21.0",
}

# =============================================================================
# COMMON ENUM CONSTANTS
# =============================================================================

AWS_REGIONS = [
    "us-east-1", "us-east-2", "us-west-1", "us-west-2",
    "eu-west-1", "eu-west-2", "eu-west-3", "eu-central-1",
    "ap-south-1", "ap-southeast-1", "ap-southeast-2", "ap-northeast-1",
]

GCP_REGIONS = [
    "us-central1", "us-east1", "us-west1", "us-west2",
    "europe-west1", "europe-west2", "europe-west3", "europe-west4",
    "asia-east1", "asia-southeast1", "asia-northeast1",
]

AZURE_REGIONS = [
    "eastus", "eastus2", "westus", "westus2", "centralus",
    "northeurope", "westeurope", "uksouth", "ukwest",
    "southeastasia", "australiaeast",
]

S3_STORAGE_CLASSES = [
    "STANDARD",
    "REDUCED_REDUNDANCY",
    "STANDARD_IA",
    "ONEZONE_IA",
    "INTELLIGENT_TIERING",
    "GLACIER",
    "DEEP_ARCHIVE",
]

ENCRYPTION_TYPES = [
    "none",
    "AES256",
    "aws:kms",
]

SSL_MODES = [
    "disable",
    "allow",
    "prefer",
    "require",
    "verify-ca",
    "verify-full",
]

CHARSETS = [
    "utf8",
    "utf8mb4",
    "latin1",
    "ascii",
]

AUTH_METHODS = [
    "password",
    "md5",
    "scram-sha-256",
    "cert",
    "trust",
]

# =============================================================================
# HELPER FUNCTIONS
# =============================================================================

def get_formats_for_category(category: str) -> List[str]:
    """
    Get supported formats for a connector category.
    
    Args:
        category: Connector category (e.g., "cloud_storage", "data_warehouse")
    
    Returns:
        List of format strings (e.g., ["csv", "json", "parquet"])
    """
    return CATEGORY_FORMAT_SETS.get(category, {}).get("formats", ["json"])


def get_compressions_for_category(category: str) -> List[str]:
    """
    Get supported compressions for a connector category.
    
    Args:
        category: Connector category
    
    Returns:
        List of compression strings (e.g., ["none", "gzip", "snappy"])
    """
    return CATEGORY_FORMAT_SETS.get(category, {}).get("compressions", ["none"])


def get_dependencies_for_formats(formats: List[str]) -> List[str]:
    """
    Get Python dependencies needed for the given formats.
    
    Args:
        formats: List of format names
    
    Returns:
        List of pip package specifiers
    """
    deps = set()
    for fmt in formats:
        if fmt in FORMAT_DEPENDENCIES:
            deps.add(FORMAT_DEPENDENCIES[fmt])
    return sorted(list(deps))


def get_dependencies_for_compressions(compressions: List[str]) -> List[str]:
    """
    Get Python dependencies needed for the given compressions.
    
    Args:
        compressions: List of compression names
    
    Returns:
        List of pip package specifiers
    """
    deps = set()
    for comp in compressions:
        if comp in COMPRESSION_DEPENDENCIES:
            deps.add(COMPRESSION_DEPENDENCIES[comp])
    return sorted(list(deps))


def create_file_format_field(category: str, required: bool = False, default: str = "json") -> ConfigField:
    """
    Create a file_format config field with category-appropriate enum values.
    
    Args:
        category: Connector category
        required: Whether the field is required
        default: Default format value
    
    Returns:
        ConfigField with enum_values populated
    """
    formats = get_formats_for_category(category)
    
    return ConfigField(
        name="file_format",
        type=ParameterType.STRING,
        required=required,
        secret=False,
        description="Output file format",
        default=default,
        enum_values=formats,
        ui_widget="select",
        ui_order=10,
    )


def create_compression_field(category: str, required: bool = False, default: str = "none") -> ConfigField:
    """
    Create a compression config field with category-appropriate enum values.
    
    Args:
        category: Connector category
        required: Whether the field is required
        default: Default compression value
    
    Returns:
        ConfigField with enum_values populated
    """
    compressions = get_compressions_for_category(category)
    
    return ConfigField(
        name="compression",
        type=ParameterType.STRING,
        required=required,
        secret=False,
        description="Compression type",
        default=default,
        enum_values=compressions,
        ui_widget="select",
        ui_order=11,
    )


def create_message_format_field(required: bool = False, default: str = "json") -> ConfigField:
    """
    Create a message_format field for streaming connectors.
    
    Args:
        required: Whether the field is required
        default: Default message format
    
    Returns:
        ConfigField for message format
    """
    return ConfigField(
        name="message_format",
        type=ParameterType.STRING,
        required=required,
        secret=False,
        description="Message serialization format",
        default=default,
        enum_values=["json", "avro"],
        ui_widget="select",
        ui_order=10,
    )


def should_expose_format_fields(category: str) -> bool:
    """
    Determine whether file_format and compression fields should be exposed in UI.
    
    Only expose for categories where file-based storage makes sense.
    
    Args:
        category: Connector category
    
    Returns:
        True if format/compression fields should be in config_schema
    """
    # Only cloud_storage and data_warehouse have file-based output
    return category in ["cloud_storage", "data_warehouse"]


def should_expose_message_format(category: str) -> bool:
    """
    Determine whether message_format field should be exposed in UI.
    
    Only expose for streaming connectors.
    
    Args:
        category: Connector category
    
    Returns:
        True if message_format should be in config_schema
    """
    return category == "streaming"


# =============================================================================
# REGION FIELD TEMPLATES
# =============================================================================

def create_aws_region_field(required: bool = False, default: str = "us-east-1") -> ConfigField:
    """Create an AWS region field with enum values."""
    return ConfigField(
        name="region",
        type=ParameterType.STRING,
        required=required,
        secret=False,
        description="AWS region",
        default=default,
        # Allow ambient AWS configuration to satisfy required region.
        # Prefer AWS_REGION (most common); users can still override in the UI.
        env_var="AWS_REGION",
        enum_values=AWS_REGIONS,
        ui_widget="select",
        ui_order=5,
    )


# =============================================================================
# STORAGE-SPECIFIC FIELD TEMPLATES
# =============================================================================


# =============================================================================
# DATABASE-SPECIFIC FIELD TEMPLATES
# =============================================================================
