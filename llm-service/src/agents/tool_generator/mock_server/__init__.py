"""
Mock Server Package (Digital Twin)

Provides a FastAPI-based mock server for testing generated connectors
without hitting live external APIs.

Features:
- Dynamic route registration from MockProfile
- Chaos mode for robustness testing
- Request/response validation
- Authentication simulation
"""

from .server import (
    MockServer,
    MockServerManager,
    start_mock_server,
    stop_mock_server,
)

__all__ = [
    "MockServer",
    "MockServerManager",
    "start_mock_server",
    "stop_mock_server",
]

