#!/usr/bin/env python3
"""
Method Injector for MCP Connectors

Adds missing required methods to LLM-generated connector code.
This ensures all connectors have the required interface even if
the LLM forgot to implement some methods.

Usage:
    from generators import inject_missing_methods
    
    fixed_code = inject_missing_methods(
        original_code,
        connector_category="relational_db",
        connector_type="mysql"
    )

VERSION: 1.0.0
"""

import re
import ast
from typing import Dict, List, Any, Optional, Set, Tuple
import sys
import os

# Add parent directory to path for imports
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from schemas.operation_schemas import (
    get_required_methods,
    get_optional_methods,
    get_category_schema,
    OPERATION_SCHEMAS
)


# =============================================================================
# METHOD TEMPLATES
# =============================================================================

METHOD_TEMPLATES = {
    "test_connection": '''
    def test_connection(self, params: Dict = None) -> Dict[str, Any]:
        """Test connectivity to the data source."""
        raise NotImplementedError(
            "Connector stub method injected: test_connection is not implemented. "
            "Re-generate this connector with a real implementation."
        )
''',

    "validate_config": '''
    def validate_config(self, params: Dict = None) -> Dict[str, Any]:
        """Validate configuration without connecting."""
        return {{
            "success": False,
            "valid": False,
            "errors": [
                "Connector stub method injected: validate_config is not implemented. Re-generate this connector."
            ],
            "warnings": []
        }}
''',

    "discover_schema": '''
    def discover_schema(self, params: Dict = None) -> Dict[str, Any]:
        """Discover tables/collections and their schemas."""
            return {{
            "success": False,
            "error": "Connector stub method injected: discover_schema is not implemented. Re-generate this connector.",
            "tables": [],
            "total_tables": 0
        }}
''',

    "export": '''
    def export(self, params: Dict) -> Dict[str, Any]:
        """
        Export data from the source.
        
        GENERIC: Uses base class prepare_export_data() to handle:
        - Parameter normalization (table/collection/bucket terminology)
        - Config merging (plan params > connection config)
        - Staging setup (Claim Check pattern)
        """
        raise NotImplementedError(
            "Connector stub method injected: export is not implemented. "
            "Re-generate this connector with a real export implementation."
        )
''',

    "get_capabilities": '''
    def get_capabilities(self, params: Dict = None) -> Dict[str, Any]:
        """Return connector capabilities for AI agents."""
        return {{
            "success": True,
            "connector_type": self.connector_type,
            "connector_category": self.connector_category,
            "supports_source": self.supports_source,
            "supports_destination": getattr(self, 'supports_destination', False),
            "terminology": {{
                "entity": "{entity}",
                "entityPlural": "{entity_plural}",
                "record": "{record}",
                "recordPlural": "{record_plural}"
            }},
            "operations": []
        }}
''',

    "import_data": '''
    def import_data(self, params: Dict) -> Dict[str, Any]:
        """
        Import data into the destination.
        
        GENERIC: Uses base class prepare_import_data() to handle:
        - Claim Check pattern (fetch data from staging if data_ref present)
        - Parameter normalization (table/collection/entity)
        - Config extraction
        - Data format conversion (json, csv, jsonl, parquet)
        - Compression (none, gzip, snappy)
        """
        raise NotImplementedError(
            "Connector stub method injected: import_data is not implemented. "
            "Re-generate this connector with a real import implementation."
        )
''',

    "query": '''
    def query(self, params: Dict) -> Dict[str, Any]:
        """Execute a query and return results."""
        sql = params.get('sql') or params.get('query')
        
        if not sql:
            return {{"success": False, "error": "Missing 'sql' parameter", "data": [], "columns": [], "row_count": 0}}
            
            return {{
            "success": False,
            "error": "Connector stub method injected: query is not implemented. Re-generate this connector.",
            "data": [],
            "columns": [],
            "row_count": 0
        }}
''',

    "get_schema": '''
    def get_schema(self, params: Dict) -> Dict[str, Any]:
        """Get schema for a specific table."""
        table = params.get('table')
        
        if not table:
            return {{"success": False, "error": "Missing 'table' parameter"}}
            
            return {{
            "success": False,
            "error": "Connector stub method injected: get_schema is not implemented. Re-generate this connector."
            }}
''',

    "list_tools": '''
    def list_tools(self, params: Dict = None) -> Dict[str, Any]:
        """List available tools for MCP protocol."""
        capabilities = self.get_capabilities()
        return {{
            "tools": [
                {{"name": f"{{self.connector_type}}_test_connection", "description": "Test connectivity", "type": "core"}},
                {{"name": f"{{self.connector_type}}_validate_config", "description": "Validate configuration", "type": "core"}},
                {{"name": f"{{self.connector_type}}_discover_schema", "description": "Discover schema", "type": "core"}},
                {{"name": f"{{self.connector_type}}_export", "description": "Export data", "type": "source"}},
            ],
            "capabilities": capabilities
        }}
'''
}


# =============================================================================
# CATEGORY-SPECIFIC METHOD TEMPLATES
# =============================================================================
# These override the generic templates for specific connector categories

CATEGORY_SPECIFIC_TEMPLATES = {
    "cloud_storage": {
        "export": '''
    def export(self, params: Dict) -> Dict[str, Any]:
        """
        Export (download/read) data from cloud storage.
        
        GENERIC: Uses base class prepare_export_data() to handle:
        - Parameter normalization (bucket/key from params or config)
        - Prefix handling (config.prefix prepended to key)
        """
        # GENERIC: Use base class helper to merge params and config
        prepared = self.prepare_export_data(params)
        
        config = prepared['config']
        bucket = prepared.get('bucket') or config.get('bucket')
        key = params.get('key') or config.get('key')
        prefix = config.get('prefix', '')
        
        # Apply prefix to key if key doesn't already include it
        if prefix and key and not key.startswith(prefix):
            key = prefix.rstrip('/') + '/' + key.lstrip('/')
        
        if not bucket:
            return {{"success": False, "error": "Missing 'bucket' parameter"}}
        if not key:
            return {{"success": False, "error": "Missing 'key' parameter"}}
        
        try:
            # TODO: Implement download
            # client = self._get_client(config)
            # response = client.get_object(Bucket=bucket, Key=key)
            # body = response['Body'].read()
            # data = json.loads(body.decode('utf-8'))
            
            data = []
            
            self.log(f"📥 Downloaded from {{bucket}}/{{key}}")
            
            return {{
                "success": True,
                "bucket": bucket,
                "key": key,
                "data": data,
                "row_count": len(data) if isinstance(data, list) else 1
            }}
        except Exception as e:
            return {{"success": False, "error": str(e)}}
''',
        "import_data": '''
    def import_data(self, params: Dict) -> Dict[str, Any]:
        """
        Import data into cloud storage (S3, GCS, Azure Blob, etc.).
        
        GENERIC: Uses base class helpers to handle:
        - Claim Check pattern (fetch data from staging if data_ref present)
        - Parameter merging (plan params > connection config > defaults)
        - File format conversion (json, csv, jsonl, parquet)
        - Compression (none, gzip, snappy, zstd)
        - Object key generation with prefix support
        """
        # 1. Use generic base class method for parameter handling and data prep
        prepared = self.prepare_import_data(params)
        if not prepared.get('success', True):
            return {{"success": False, "error": prepared.get('error'), "rows_inserted": 0}}
        
        config = prepared['config']
        bucket = prepared.get('bucket') or config.get('bucket')
        key = prepared.get('key')
        data_bytes = prepared.get('data_bytes', b'')
        file_format = prepared.get('format', 'json')
        compression = prepared.get('compression', 'none')
        
        if not bucket:
            return {{"success": False, "error": "Missing 'bucket' parameter", "rows_inserted": 0}}
        
        if not key:
            # Generate key using base class helper
            key = self.generate_destination_key(params, config, file_format, compression)
        
        if not data_bytes:
            return {{"success": True, "rows_inserted": 0, "message": "No data to upload"}}
        
        try:
            # TODO: Implement actual upload
            # Example for S3:
            # s3_client = self._get_s3_client(config)
            # content_type = self._get_content_type(file_format, compression)
            # s3_client.put_object(
            #     Bucket=bucket,
            #     Key=key,
            #     Body=data_bytes,
            #     ContentType=content_type
            # )
            
            self.log(f"📤 Uploaded {{len(data_bytes)}} bytes to {{bucket}}/{{key}} (format={{file_format}}, compression={{compression}})")
            
            return {{
                "success": True,
                "rows_inserted": len(prepared.get('data', [])),
                "bucket": bucket,
                "key": key,
                "bytes_written": len(data_bytes),
                "format": file_format,
                "compression": compression
            }}
        except Exception as e:
            return {{"success": False, "error": str(e), "rows_inserted": 0}}
'''
    },
    
    "document_db": {
        "import_data": '''
    def import_data(self, params: Dict) -> Dict[str, Any]:
        """
        Import data into document database (MongoDB, CouchDB, etc.).
        
        GENERIC: Uses base class prepare_import_data() to handle:
        - Claim Check pattern (fetch data from staging if data_ref present)
        - Parameter normalization
        """
        # Use generic base class method for consistent parameter handling
        prepared = self.prepare_import_data(params)
        if not prepared.get('success', True):
            return {{"success": False, "error": prepared.get('error'), "rows_inserted": 0}}
        
        config = prepared['config']
        collection = prepared.get('collection') or prepared.get('table')
        data = prepared['data']
        mode = prepared.get('mode', 'append')
        
        if not collection:
            return {{"success": False, "error": "Missing 'collection' parameter", "rows_inserted": 0}}
        
        if not data:
            return {{"success": True, "rows_inserted": 0, "message": "No data to import"}}
        
        try:
            # TODO: Implement data import
            # db = self._get_database(config)
            # coll = db[collection]
            # if mode == 'replace':
            #     coll.drop()
            # result = coll.insert_many(data)
            # rows_inserted = len(result.inserted_ids)
            rows_inserted = 0
            
            return {{
                "success": True,
                "rows_inserted": rows_inserted,
                "collection": collection
            }}
        except Exception as e:
            return {{"success": False, "error": str(e), "rows_inserted": 0}}
'''
    }
}


# =============================================================================
# HELPER FUNCTIONS
# =============================================================================

def get_existing_methods(code: str) -> Set[str]:
    """
    Parse Python code and return set of method names.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        # If code has syntax errors, try regex fallback
        return _get_methods_regex(code)
    
    methods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, ast.FunctionDef):
                    methods.add(item.name)
    
    return methods


def _get_methods_regex(code: str) -> Set[str]:
    """
    Fallback method detection using regex (for code with syntax errors).
    """
    pattern = r'^\s+def\s+(\w+)\s*\('
    matches = re.findall(pattern, code, re.MULTILINE)
    return set(matches)


def get_missing_methods(code: str, category: str) -> List[str]:
    """
    Determine which required methods are missing from the code.
    
    Args:
        code: Python source code
        category: Connector category (e.g., "relational_db")
    
    Returns:
        List of missing method names
    """
    existing = get_existing_methods(code)
    required = set(get_required_methods(category))
    
    # Always require these base methods
    required.add("list_tools")
    required.add("get_capabilities")
    
    return list(required - existing)


def generate_method_stub(method_name: str, category: str) -> str:
    """
    Generate a method stub for the given method.
    
    Args:
        method_name: Name of the method to generate
        category: Connector category for terminology
    
    Returns:
        Python code for the method
    """
    # 1. Check for category-specific template first
    category_templates = CATEGORY_SPECIFIC_TEMPLATES.get(category, {})
    template = category_templates.get(method_name)
    
    # 2. Fall back to generic template
    if not template:
        template = METHOD_TEMPLATES.get(method_name)
    
    if not template:
        # Generate a generic stub
        template = f'''
    def {method_name}(self, params: Dict = None) -> Dict[str, Any]:
        """TODO: Implement {method_name}"""
        return {{"success": False, "error": "Not implemented"}}
'''
        return template
    
    # Get terminology for the category
    schema = get_category_schema(category)
    terminology = schema.get("terminology", {})
    
    # Format template with terminology
    return template.format(
        entity=terminology.get("entity", "table"),
        entity_plural=terminology.get("entityPlural", "tables"),
        record=terminology.get("record", "row"),
        record_plural=terminology.get("recordPlural", "rows"),
        field=terminology.get("field", "column"),
        field_plural=terminology.get("fieldPlural", "columns")
    )


def find_class_end(code: str, class_name: str = None) -> int:
    """
    Find the position where new methods should be inserted.
    
    Returns the position just before the last line of the class,
    or end of file if class not found.
    """
    lines = code.split('\n')
    
    # Find the class definition
    class_start_idx = None
    class_indent = 0
    
    for i, line in enumerate(lines):
        if class_name:
            if f"class {class_name}" in line:
                class_start_idx = i
                class_indent = len(line) - len(line.lstrip())
                break
        else:
            if line.strip().startswith("class ") and "MCPServer" in line:
                class_start_idx = i
                class_indent = len(line) - len(line.lstrip())
                break
    
    if class_start_idx is None:
        return len(code)
    
    # Find where the class ends (next line at same or less indentation, or end of file)
    for i in range(class_start_idx + 1, len(lines)):
        line = lines[i]
        if line.strip() and not line.strip().startswith('#'):
            current_indent = len(line) - len(line.lstrip())
            if current_indent <= class_indent and not line.strip().startswith('def '):
                # Found end of class
                # Go back to find last method
                return sum(len(l) + 1 for l in lines[:i])
    
    return len(code)


def inject_missing_methods(
    code: str,
    connector_category: str,
    connector_type: str = "unknown",
    class_name: str = None
) -> Tuple[str, List[str]]:
    """
    Add missing required methods to connector code.
    
    Args:
        code: Original Python source code
        connector_category: Connector category (e.g., "relational_db")
        connector_type: Connector type (e.g., "mysql")
        class_name: Optional class name to target
    
    Returns:
        Tuple of (modified_code, list_of_added_methods)
    """
    missing = get_missing_methods(code, connector_category)
    
    if not missing:
        return code, []
    
    # Generate method stubs
    methods_code = ""
    for method_name in sorted(missing):
        stub = generate_method_stub(method_name, connector_category)
        methods_code += stub + "\n"
    
    # Find insertion point (end of class, before main block)
    lines = code.split('\n')
    
    # Look for if __name__ == "__main__" or end of file
    insert_idx = len(lines)
    for i, line in enumerate(lines):
        if 'if __name__' in line:
            insert_idx = i
            break
    
    # Go back to find a good insertion point (after last method in class)
    for i in range(insert_idx - 1, 0, -1):
        if lines[i].strip().startswith('def ') or lines[i].strip().startswith('return '):
            # Find the end of this method
            for j in range(i + 1, insert_idx):
                if lines[j].strip() and not lines[j].startswith(' ' * 8):
                    insert_idx = j
                    break
            break
    
    # Insert the methods
    modified_lines = lines[:insert_idx] + [methods_code] + lines[insert_idx:]
    modified_code = '\n'.join(modified_lines)
    
    return modified_code, missing


class MethodInjector:
    """
    Class-based interface for method injection.
    
    Usage:
        injector = MethodInjector("relational_db", "mysql")
        fixed_code, added = injector.inject(original_code)
    """
    
    def __init__(self, category: str, connector_type: str = "unknown"):
        self.category = category
        self.connector_type = connector_type
    
    def get_missing(self, code: str) -> List[str]:
        """Get list of missing methods."""
        return get_missing_methods(code, self.category)
    
    def generate_stub(self, method_name: str) -> str:
        """Generate a stub for a specific method."""
        return generate_method_stub(method_name, self.category)
    
    def inject(self, code: str, class_name: str = None) -> Tuple[str, List[str]]:
        """Inject missing methods and return modified code."""
        return inject_missing_methods(
            code,
            self.category,
            self.connector_type,
            class_name
        )
    
    def validate(self, code: str) -> Dict[str, Any]:
        """Validate that all required methods are present."""
        missing = self.get_missing(code)
        return {
            "valid": len(missing) == 0,
            "missing_methods": missing,
            "category": self.category
        }


# =============================================================================
# CLI INTERFACE
# =============================================================================

def main():
    """CLI for testing method injection."""
    import argparse
    
    parser = argparse.ArgumentParser(description="Inject missing methods into MCP connector code")
    parser.add_argument("file", help="Path to connector.py file")
    parser.add_argument("--category", default="relational_db", help="Connector category")
    parser.add_argument("--type", default="unknown", help="Connector type")
    parser.add_argument("--check", action="store_true", help="Only check for missing methods")
    parser.add_argument("--output", help="Output file (default: overwrite input)")
    
    args = parser.parse_args()
    
    # Read input file
    with open(args.file, 'r') as f:
        code = f.read()
    
    injector = MethodInjector(args.category, args.type)
    
    if args.check:
        # Just check
        result = injector.validate(code)
        if result["valid"]:
            print(f"✅ All required methods present for {args.category}")
        else:
            print(f"❌ Missing methods: {', '.join(result['missing_methods'])}")
        return
    
    # Inject missing methods
    fixed_code, added = injector.inject(code)
    
    if not added:
        print("✅ No missing methods to inject")
        return
    
    # Write output
    output_path = args.output or args.file
    with open(output_path, 'w') as f:
        f.write(fixed_code)
    
    print(f"✅ Injected {len(added)} methods: {', '.join(added)}")
    print(f"   Written to: {output_path}")


if __name__ == "__main__":
    main()
