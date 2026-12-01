# rsync.ai Connector Architecture Standard (v2.2)

All generated MCP connectors MUST adhere to this architecture to ensure compatibility with the Agentic Data Pipeline.

## 1. Class Inheritance
*   **Base Class**: All connectors must inherit from `BaseMCPConnector`.
*   **Import**: `from base_connector import BaseMCPConnector`
*   **Initialization**: `super().__init__()` must be called first in `__init__`.

## 2. Configuration Precedence
Connectors must respect the following precedence for parameters (handled by base class helpers):
1.  **Connection Config** (Database credentials, Host, S3 Bucket, Output Format) - *Highest Priority*
2.  **Execution Plan Parameters** (Time range, Filter conditions)
3.  **Defaults**

**CRITICAL**: Do NOT manually implement this logic. Use the provided helpers.

## 3. Statelessness & Credentials
**CRITICAL**: Connectors MUST be stateless.
*   **DO NOT** load credentials (API keys, passwords) from environment variables in `__init__`.
*   **DO NOT** store connection objects or credentials in `self`.
*   **ALWAYS** extract credentials from the `config` dictionary passed to each method (or via `prepare_export_data`/`prepare_import_data`).

### Incorrect (Stateful):
```python
def __init__(self):
    self.api_key = os.getenv('API_KEY') # WRONG!

def export(self, params):
    # Uses stale/env api_key
    headers = {"Authorization": self.api_key} 
```

### Correct (Stateless):
```python
def __init__(self):
    super().__init__()
    # Only set metadata here
    self.connector_type = "hubspot"

def export(self, params):
    # Extract latest config
    prepared = self.prepare_export_data(params)
    config = prepared['config']
    api_key = config.get('api_key') # CORRECT!
```

## 4. Required Methods & Helpers

### Destination Connectors (Import)
If `supports_destination = True`, implement `import_data`:

```python
def import_data(self, params: Dict) -> Dict[str, Any]:
    """Import data using generic base class helpers."""
    # 1. Prepare (Validation, Config Merging, Claim Check, Format Conversion)
    prepared = self.prepare_import_data(params)
    if not prepared.get('success', True):
        return {"success": False, "error": prepared.get('error')}
    
    # 2. Extract prepared values
    # For Database: use prepared['data'] (List[Dict])
    # For Storage: use prepared['data_bytes'] (bytes), prepared['key'], prepared['bucket']
    
    # 3. Execute Write
    # ... implementation ...
    
    return {"success": True, "rows_inserted": ...}
```

### Source Connectors (Export)
If `supports_source = True`, implement `export`:

```python
def export(self, params: Dict) -> Dict[str, Any]:
    """Export data using generic base class helpers."""
    # 1. Prepare (Validation, Config Merging, Entity Resolution)
    prepared = self.prepare_export_data(params)
    
    # 2. Extract prepared values
    config = prepared['config']
    table = prepared['table'] # or bucket/collection
    
    # 3. Execute Read
    # ... implementation ...
    
    # 4. Finalize (Staging Upload/Claim Check)
    return self.finalize_export_result(data, prepared, columns)
```

## 4. Key Generation (Cloud Storage)
For S3/GCS/MinIO, use the base class to generate keys.
**DO NOT** manually concatenate prefixes.

```python
key = self.generate_destination_key(params, config, file_format, compression)
```

## 5. Method Capabilities
Implement `get_capabilities` returning a list of operations with `method` keys matching your class method names (e.g., `stripe_list_customers`).

## 6. Error Handling
*   Wrap all external API calls in `try/except`.
*   Return `{"success": False, "error": str(e)}`.
*   Use `self.log()` for tracing.

## 7. Performance & Optimization Guidelines

You MUST implement these optimization strategies based on the connector category:

### Relational DB (MySQL, PostgreSQL, etc.)
*   **DRIVER**: Use native Python drivers (`mysql-connector-python`, `psycopg2`, `pyodbc`). **DO NOT** use `requests` or generic HTTP calls unless it is explicitly a REST-based database service.
*   **Use INFORMATION_SCHEMA** for all metadata queries.
*   **Batch Queries**: Fetch all table metadata in ONE query, fetch all columns in ONE query.
*   **Estimated Counts**: Use `TABLE_ROWS` or system stats (e.g., `n_live_tup` in Postgres) instead of `COUNT(*)`.
*   **Anti-Patterns**:
    *   `COUNT(*)` per table (too slow).
    *   Looping `DESCRIBE` commands.
    *   Using `requests.get()` for standard DB protocols.

### Document DB (MongoDB, etc.)
*   **DRIVER**: Use `pymongo`. **DO NOT** use `requests`.
*   **Estimated Counts**: Use `estimated_document_count()` instead of `count_documents()`.
*   **Minimal Sampling**: Sample only 10-20 documents for schema inference.
*   **Collection Limit**: Cap discovery to first 100 collections.
*   **Anti-Patterns**:
    *   Scanning all documents for schema.
    *   `count()` on large collections without index.

### Cloud Storage (S3, GCS)
*   **DRIVER**: Use `boto3` or `google-cloud-storage`.
*   **Limits**: Max 10 buckets, max 50 files per bucket for discovery.
*   **Smart Inference**: Infer schema from the FIRST structured file (JSON/CSV/Parquet) only.
*   **Anti-Patterns**:
    *   Downloading full files for schema check (use Range headers).
    *   Listing millions of objects.

### Data Warehouse (Snowflake, BigQuery)
*   **System Catalog**: Always query `INFORMATION_SCHEMA` or system tables.
*   **Caching**: Use result caching features if available.
*   **Anti-Patterns**:
    *   `SELECT *` full table scans.
    *   `SHOW TABLES` loops.

### API / SaaS (Salesforce, HubSpot)
*   **DRIVER**: Use `requests` or specific SDKs if required.
*   **Metadata Endpoints**: Use dedicated `describe` or `metadata` endpoints.
*   **Caching**: Cache schema responses (TTL 1 hour).
*   **Anti-Patterns**:
    *   Individual API calls per object ID.
    *   Ignoring rate limits.
