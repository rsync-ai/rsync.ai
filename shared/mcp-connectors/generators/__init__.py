"""
MCP Connector Generators

Tools for generating and fixing connector code:
1. method_injector - Add missing methods to LLM-generated connectors
2. test_generator - Auto-generate test files for connectors
"""

from .method_injector import (
    inject_missing_methods,
    get_missing_methods,
    generate_method_stub,
    MethodInjector,
)

__all__ = [
    'inject_missing_methods',
    'get_missing_methods',
    'generate_method_stub',
    'MethodInjector',
]
