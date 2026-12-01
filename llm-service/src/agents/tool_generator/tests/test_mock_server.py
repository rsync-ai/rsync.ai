"""
Tests for the Mock Server (Digital Twin)

Validates:
1. Server starts and stops correctly
2. Routes are registered from MockProfile
3. Chaos injection works
4. Authentication simulation works
"""

import os
import json
import asyncio
import pytest
import requests
import time

from agents.tool_generator.schemas.mock import (
    MockProfile,
    MockEndpoint,
    MockResponse,
    ChaosConfig,
    AuthSimulation,
    HttpMethod,
    ResponseType,
    ErrorType,
)
from agents.tool_generator.mock_server.server import (
    MockServer,
    MockServerManager,
    start_mock_server,
    stop_mock_server,
)


# =============================================================================
# FIXTURES
# =============================================================================

@pytest.fixture
def simple_profile():
    """Simple mock profile for testing"""
    return MockProfile(
        name="test-api",
        description="Test API mock server",
        base_url="http://localhost:9950",
        endpoints=[
            MockEndpoint(
                path="/health",
                methods=[HttpMethod.GET],
                response=MockResponse(status_code=200, body={"status": "ok"}),
            ),
            MockEndpoint(
                path="/users",
                methods=[HttpMethod.GET],
                response=MockResponse(
                    status_code=200,
                    body={"users": [{"id": 1, "name": "Test User"}]}
                ),
            ),
            MockEndpoint(
                path="/users/{id}",
                methods=[HttpMethod.GET],
                response=MockResponse(
                    status_code=200,
                    response_type=ResponseType.TEMPLATE,
                    body={"id": "{{id}}", "name": "User {{id}}"}
                ),
            ),
        ],
        chaos_config=ChaosConfig(enabled=False),  # Disable for predictable tests
    )


@pytest.fixture
def auth_profile():
    """Profile with authentication"""
    return MockProfile(
        name="auth-api",
        base_url="http://localhost:9951",
        endpoints=[
            MockEndpoint(
                path="/protected",
                methods=[HttpMethod.GET],
                response=MockResponse(status_code=200, body={"data": "secret"}),
            ),
        ],
        auth=AuthSimulation(
            type="bearer",
            valid_tokens=["valid-token-123"],
        ),
        chaos_config=ChaosConfig(enabled=False),
    )


@pytest.fixture
def chaos_profile():
    """Profile with chaos enabled"""
    return MockProfile(
        name="chaos-api",
        base_url="http://localhost:9952",
        endpoints=[
            MockEndpoint(
                path="/data",
                methods=[HttpMethod.GET],
                response=MockResponse(status_code=200, body={"data": "test"}),
            ),
        ],
        chaos_config=ChaosConfig(
            enabled=True,
            error_rate=1.0,  # 100% error rate for testing
            error_types=[ErrorType.SERVER_ERROR],
            latency_enabled=False,
        ),
    )


# =============================================================================
# BASIC SERVER TESTS
# =============================================================================

class TestMockServerBasic:
    """Basic mock server tests"""
    
    def test_server_creation(self, simple_profile):
        """Test server can be created"""
        server = MockServer(simple_profile)
        assert server.profile.name == "test-api"
        assert server._port == 9950
    
    def test_server_start_stop(self, simple_profile):
        """Test server starts and stops"""
        server = MockServer(simple_profile)
        server.start()
        
        try:
            # Give server time to start
            time.sleep(0.5)
            
            # Check health endpoint
            response = requests.get(f"{server.base_url}/_health")
            assert response.status_code == 200
            
            data = response.json()
            assert data["status"] == "healthy"
            assert data["mock_server"] == "test-api"
        finally:
            server.stop()
    
    def test_endpoint_routing(self, simple_profile):
        """Test endpoints are routed correctly"""
        server = MockServer(simple_profile)
        server.start()
        
        try:
            time.sleep(0.5)
            
            # Test /health
            response = requests.get(f"{server.base_url}/health")
            assert response.status_code == 200
            assert response.json() == {"status": "ok"}
            
            # Test /users
            response = requests.get(f"{server.base_url}/users")
            assert response.status_code == 200
            assert "users" in response.json()
        finally:
            server.stop()
    
    def test_path_parameters(self, simple_profile):
        """Test path parameter extraction"""
        server = MockServer(simple_profile)
        server.start()
        
        try:
            time.sleep(0.5)
            
            # Test /users/{id}
            response = requests.get(f"{server.base_url}/users/123")
            assert response.status_code == 200
            
            data = response.json()
            assert data["id"] == "123"
        finally:
            server.stop()
    
    def test_unmatched_route_404(self, simple_profile):
        """Test unmatched routes return 404"""
        server = MockServer(simple_profile)
        server.start()
        
        try:
            time.sleep(0.5)
            
            response = requests.get(f"{server.base_url}/nonexistent")
            assert response.status_code == 404
        finally:
            server.stop()


# =============================================================================
# AUTHENTICATION TESTS
# =============================================================================

class TestMockServerAuth:
    """Authentication simulation tests"""
    
    def test_auth_required(self, auth_profile):
        """Test authentication is required"""
        server = MockServer(auth_profile)
        server.start()
        
        try:
            time.sleep(0.5)
            
            # Request without auth should fail
            response = requests.get(f"{server.base_url}/protected")
            assert response.status_code == 401
        finally:
            server.stop()
    
    def test_valid_auth_succeeds(self, auth_profile):
        """Test valid authentication succeeds"""
        server = MockServer(auth_profile)
        server.start()
        
        try:
            time.sleep(0.5)
            
            # Request with valid token
            response = requests.get(
                f"{server.base_url}/protected",
                headers={"Authorization": "Bearer valid-token-123"}
            )
            assert response.status_code == 200
            assert response.json()["data"] == "secret"
        finally:
            server.stop()
    
    def test_invalid_auth_fails(self, auth_profile):
        """Test invalid authentication fails"""
        server = MockServer(auth_profile)
        server.start()
        
        try:
            time.sleep(0.5)
            
            # Request with invalid token
            response = requests.get(
                f"{server.base_url}/protected",
                headers={"Authorization": "Bearer invalid-token"}
            )
            assert response.status_code == 401
        finally:
            server.stop()


# =============================================================================
# CHAOS TESTS
# =============================================================================

class TestMockServerChaos:
    """Chaos injection tests"""
    
    def test_chaos_error_injection(self, chaos_profile):
        """Test chaos error injection"""
        server = MockServer(chaos_profile)
        server.start()
        
        try:
            time.sleep(0.5)
            
            # With 100% error rate, should get errors
            response = requests.get(f"{server.base_url}/data")
            assert response.status_code >= 500
        finally:
            server.stop()
    
    def test_chaos_disabled(self, simple_profile):
        """Test chaos disabled returns normal responses"""
        server = MockServer(simple_profile)
        server.start()
        
        try:
            time.sleep(0.5)
            
            # Multiple requests should all succeed
            for _ in range(5):
                response = requests.get(f"{server.base_url}/health")
                assert response.status_code == 200
        finally:
            server.stop()


# =============================================================================
# SERVER MANAGER TESTS
# =============================================================================

class TestMockServerManager:
    """Server manager tests"""
    
    def test_manager_add_server(self, simple_profile):
        """Test adding server via manager"""
        manager = MockServerManager()
        
        try:
            server = manager.add_server(simple_profile)
            assert server is not None
            assert "test-api" in manager.servers
            
            # Wait for server to start
            time.sleep(0.5)
            
            # Should be accessible
            response = requests.get(f"{server.base_url}/_health")
            assert response.status_code == 200
        finally:
            manager.stop_all()
    
    def test_manager_stop_all(self, simple_profile, auth_profile):
        """Test stopping all servers"""
        manager = MockServerManager()
        
        try:
            manager.add_server(simple_profile)
            # Note: auth_profile may conflict with port, manager should handle
            
            assert len(manager.servers) >= 1
            
            manager.stop_all()
            
            assert len(manager.servers) == 0
        finally:
            manager.stop_all()  # Cleanup in case of failure


# =============================================================================
# REQUEST LOGGING TESTS
# =============================================================================

class TestMockServerLogging:
    """Request logging tests"""
    
    def test_request_logging(self, simple_profile):
        """Test requests are logged"""
        server = MockServer(simple_profile)
        server.start()
        
        try:
            time.sleep(0.5)
            
            # Make some requests
            requests.get(f"{server.base_url}/health")
            requests.get(f"{server.base_url}/users")
            
            # Check logs
            logs = server.get_logs()
            assert len(logs) >= 2
            
            # Verify log structure
            log = logs[0]
            assert hasattr(log, 'method')
            assert hasattr(log, 'path')
            assert hasattr(log, 'response_status')
        finally:
            server.stop()
    
    def test_clear_logs(self, simple_profile):
        """Test clearing logs"""
        server = MockServer(simple_profile)
        server.start()
        
        try:
            time.sleep(0.5)
            
            # Make request
            requests.get(f"{server.base_url}/health")
            
            assert len(server.get_logs()) >= 1
            
            # Clear logs
            server.clear_logs()
            
            assert len(server.get_logs()) == 0
        finally:
            server.stop()


# =============================================================================
# RUN TESTS
# =============================================================================

if __name__ == "__main__":
    pytest.main([__file__, "-v"])
