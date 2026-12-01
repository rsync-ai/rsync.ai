"""
Mock Server (Digital Twin)

FastAPI-based mock server that simulates external APIs for connector testing.
Accepts a MockProfile and dynamically registers routes.

Usage:
    from mock_server import MockServer
    from schemas import MockProfile
    
    profile = MockProfile(name="test-api", endpoints=[...])
    server = MockServer(profile)
    
    # Run in a background thread for testing
    server.start()
    try:
        ...  # test your connector against server.base_url
    finally:
        server.stop()

VERSION: 1.0.0
"""

import os
import sys
import asyncio
import logging
import json
import time
import random
from typing import Dict, Any, Optional, List, Callable
from dataclasses import dataclass, field
from datetime import datetime
import threading
import socket

from fastapi import FastAPI, Request, Response, HTTPException
from fastapi.responses import JSONResponse
import uvicorn

# Import schemas
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from schemas.mock import (
    MockProfile,
    MockEndpoint,
    MockResponse,
    ChaosConfig,
    HttpMethod,
    ErrorType,
)


logger = logging.getLogger(__name__)


@dataclass
class RequestLog:
    """Log entry for a mock server request"""
    timestamp: str
    method: str
    path: str
    headers: Dict[str, str]
    query_params: Dict[str, str]
    body: Optional[Any]
    response_status: int
    response_time_ms: float
    chaos_injected: Optional[str] = None


class MockServer:
    """
    FastAPI-based mock server that simulates external APIs.
    
    Features:
    - Dynamic route registration from MockProfile
    - Chaos mode (random errors, latency)
    - Request validation
    - Request logging for debugging
    """
    
    def __init__(self, profile: MockProfile):
        """
        Initialize mock server with a profile.
        
        Args:
            profile: MockProfile defining endpoints and behavior
        """
        self.profile = profile
        self.app = FastAPI(
            title=f"Mock Server: {profile.name}",
            description=profile.description,
            version="1.0.0",
        )
        
        # Request log
        self.request_log: List[RequestLog] = []
        self.max_log_size = 1000
        
        # Rate limiting state
        self._request_counts: Dict[str, List[float]] = {}
        
        # Server state
        self._server: Optional[uvicorn.Server] = None
        self._thread: Optional[threading.Thread] = None
        self._port: int = profile.get_port()
        
        # Setup middleware and routes
        self._setup_middleware()
        self._register_routes()
        
        logger.info(f"MockServer initialized: {profile.name} on port {self._port}")
    
    def _setup_middleware(self):
        """Setup FastAPI middleware"""
        # No CORS needed — internal Docker-network service only
        
        # Request logging middleware
        @self.app.middleware("http")
        async def log_requests(request: Request, call_next):
            start_time = time.time()
            
            # Read body if present
            body = None
            if request.method in ["POST", "PUT", "PATCH"]:
                try:
                    body = await request.json()
                except:
                    body = None
            
            # Process request
            response = await call_next(request)
            
            # Calculate response time
            response_time_ms = (time.time() - start_time) * 1000
            
            # Log request
            if self.profile.log_requests:
                log_entry = RequestLog(
                    timestamp=datetime.now().isoformat(),
                    method=request.method,
                    path=str(request.url.path),
                    headers=dict(request.headers),
                    query_params=dict(request.query_params),
                    body=body,
                    response_status=response.status_code,
                    response_time_ms=response_time_ms,
                )
                self._add_log(log_entry)
            
            return response
    
    def _add_log(self, entry: RequestLog):
        """Add entry to request log (with size limit)"""
        self.request_log.append(entry)
        if len(self.request_log) > self.max_log_size:
            self.request_log = self.request_log[-self.max_log_size:]
    
    def _register_routes(self):
        """Register routes from profile endpoints"""
        
        # Health check endpoint (always available)
        @self.app.get("/_health")
        async def health():
            return {
                "status": "healthy",
                "mock_server": self.profile.name,
                "chaos_enabled": self.profile.chaos_config.enabled,
                "endpoints_count": len(self.profile.endpoints),
            }
        
        # Request log endpoint
        @self.app.get("/_logs")
        async def get_logs():
            return {"logs": [vars(log) for log in self.request_log[-100:]]}
        
        # Clear logs endpoint
        @self.app.delete("/_logs")
        async def clear_logs():
            self.request_log = []
            return {"status": "cleared"}
        
        # Register profile endpoints
        for endpoint in self.profile.endpoints:
            self._register_endpoint(endpoint)
        
        # Catch-all for unmatched routes
        @self.app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
        async def catch_all(request: Request, path: str):
            req_path = f"/{path}"
            method = HttpMethod(request.method.upper())
            query = dict(request.query_params)
            headers = dict(request.headers)

            # Read body once (cached by Starlette) for matcher body_contains support.
            try:
                body = await request.json()
            except Exception:
                body = None

            # Two-pass dispatch so conditional fixtures (e.g. pagination page 2,
            # incremental requests) take priority over their default fallback.
            # Pass 1: endpoints with a matcher whose path/method/query/header/body
            #         conditions are ALL satisfied — most specific, first wins.
            # Pass 2: endpoints without a matcher — current path+method behaviour.
            matched_params: Dict[str, str] = {}
            chosen: Optional[MockEndpoint] = None
            for endpoint in self.profile.endpoints:
                if endpoint.matcher is None:
                    continue
                matches, params = endpoint.matches_path(req_path)
                if not (matches and method in endpoint.methods):
                    continue
                if endpoint.matcher.matches(req_path, request.method, headers, query, body):
                    chosen = endpoint
                    matched_params = params
                    break

            if chosen is None:
                for endpoint in self.profile.endpoints:
                    if endpoint.matcher is not None:
                        continue
                    matches, params = endpoint.matches_path(req_path)
                    if matches and method in endpoint.methods:
                        chosen = endpoint
                        matched_params = params
                        break

            if chosen is not None:
                return await self._handle_endpoint(request, chosen, matched_params)

            # Return default 404
            return JSONResponse(
                status_code=self.profile.default_response.status_code,
                content=self.profile.default_response.body,
            )
    
    def _register_endpoint(self, endpoint: MockEndpoint):
        """Register a single endpoint"""
        path = endpoint.path
        methods = [m.value for m in endpoint.methods]
        
        # Create handler for this endpoint
        async def handler(request: Request, **path_params):
            return await self._handle_endpoint(request, endpoint, path_params)
        
        # Register route
        # Note: We use the catch-all pattern for flexible matching
        logger.debug(f"Registered endpoint: {methods} {path}")
    
    async def _handle_endpoint(
        self, 
        request: Request, 
        endpoint: MockEndpoint,
        path_params: Dict[str, str]
    ) -> Response:
        """Handle a request to a mock endpoint"""
        
        # 1. Check authentication if configured
        if self.profile.auth:
            is_valid, error_response = self.profile.auth.validate_request(
                dict(request.headers)
            )
            if not is_valid and error_response:
                return JSONResponse(
                    status_code=error_response.status_code,
                    content=error_response.body,
                    headers=error_response.headers,
                )
        
        # 2. Check rate limiting
        if self.profile.chaos_config.rate_limit_enabled:
            is_limited, limit_response = self._check_rate_limit(str(request.client.host))
            if is_limited:
                return limit_response
        
        # 3. Apply chaos if enabled
        chaos_result = await self._apply_chaos(endpoint)
        if chaos_result:
            return chaos_result
        
        # 4. Get request data for template rendering
        request_data = {
            **path_params,
            "method": request.method,
            "path": str(request.url.path),
            "query": dict(request.query_params),
        }
        
        try:
            body = await request.json()
            request_data["body"] = body
        except Exception:
            # Non-JSON bodies are expected; ignore.
            request_data["body"] = None
        
        # 5. Build response
        response = endpoint.response
        
        # Apply response delay
        if response.delay_ms > 0:
            await asyncio.sleep(response.delay_ms / 1000)
        
        # Render response body
        response_body = response.render_body(request_data)
        
        # Add global headers
        headers = {**self.profile.global_response_headers, **response.headers}
        
        return JSONResponse(
            status_code=response.status_code,
            content=response_body,
            headers=headers,
        )
    
    async def _apply_chaos(self, endpoint: MockEndpoint) -> Optional[Response]:
        """Apply chaos injection if configured"""
        chaos = self.profile.chaos_config
        
        if not chaos.enabled:
            return None
        
        # Random latency
        latency_ms = chaos.get_random_latency_ms()
        if latency_ms > 0:
            await asyncio.sleep(latency_ms / 1000)
        
        # Random error injection
        if chaos.should_inject_error():
            error_type = chaos.get_random_error()
            return self._generate_chaos_error(error_type)
        
        # Malformed response
        if chaos.should_malform_response():
            return Response(
                content="{ invalid json: [",
                status_code=200,
                media_type="application/json",
            )
        
        return None
    
    def _generate_chaos_error(self, error_type: ErrorType) -> Response:
        """Generate error response for chaos testing"""
        error_responses = {
            ErrorType.TIMEOUT: (504, {"error": "Gateway Timeout", "message": "Request timed out"}),
            ErrorType.CONNECTION_REFUSED: (503, {"error": "Service Unavailable", "message": "Connection refused"}),
            ErrorType.RATE_LIMITED: (429, {"error": "Too Many Requests", "message": "Rate limit exceeded"}),
            ErrorType.AUTH_FAILED: (401, {"error": "Unauthorized", "message": "Authentication failed"}),
            ErrorType.NOT_FOUND: (404, {"error": "Not Found", "message": "Resource not found"}),
            ErrorType.SERVER_ERROR: (500, {"error": "Internal Server Error", "message": "Something went wrong"}),
            ErrorType.MALFORMED_JSON: (200, "{ invalid json"),
        }
        
        status, body = error_responses.get(error_type, (500, {"error": "Unknown error"}))
        
        if isinstance(body, str):
            return Response(content=body, status_code=status, media_type="application/json")
        
        return JSONResponse(status_code=status, content=body)
    
    def _check_rate_limit(self, client_id: str) -> tuple:
        """Check if client has exceeded rate limit"""
        chaos = self.profile.chaos_config
        now = time.time()
        window = chaos.rate_limit_window_seconds
        
        # Get request times for this client
        if client_id not in self._request_counts:
            self._request_counts[client_id] = []
        
        # Clean old requests
        self._request_counts[client_id] = [
            t for t in self._request_counts[client_id]
            if t > now - window
        ]
        
        # Check limit
        if len(self._request_counts[client_id]) >= chaos.rate_limit_requests:
            return True, JSONResponse(
                status_code=429,
                content={
                    "error": "Too Many Requests",
                    "message": f"Rate limit exceeded. Max {chaos.rate_limit_requests} requests per {window}s",
                    "retry_after": window,
                },
                headers={"Retry-After": str(window)},
            )
        
        # Record this request
        self._request_counts[client_id].append(now)
        return False, None
    
    @property
    def base_url(self) -> str:
        """Get the base URL of the running server"""
        return f"http://localhost:{self._port}"
    
    def start(self, port: int = None):
        """Start the mock server in a background thread"""
        if self._thread and self._thread.is_alive():
            logger.warning("Server already running")
            return
        
        port = port or self._port
        self._port = port
        
        # Find available port if default is taken
        while not self._is_port_available(self._port):
            self._port += 1
            if self._port > port + 100:
                raise RuntimeError("Could not find available port")
        
        config = uvicorn.Config(
            self.app,
            host="0.0.0.0",
            port=self._port,
            log_level="warning",
        )
        self._server = uvicorn.Server(config)
        
        # Run in thread
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()

        # Wait for startup — poll uvicorn's readiness flag *and* probe the port
        # rather than sleeping a fixed interval. A blind sleep races on a loaded
        # CI runner where uvicorn needs >0.5s to bind, yielding intermittent
        # ConnectionRefused on the first request.
        deadline = time.time() + 10.0
        while time.time() < deadline:
            if getattr(self._server, "started", False) and self._port_accepts_connections():
                logger.info(f"✅ Mock server started: {self.base_url}")
                return
            time.sleep(0.02)
        raise RuntimeError(
            f"Mock server '{self.profile.name}' failed to become ready on "
            f"{self.base_url} within 10s"
        )
    
    def stop(self):
        """Stop the mock server"""
        if self._server:
            self._server.should_exit = True
            if self._thread:
                self._thread.join(timeout=5)
            logger.info(f"Mock server stopped: {self.profile.name}")
    
    def _is_port_available(self, port: int) -> bool:
        """Check if a port is available"""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("localhost", port))
                return True
            except OSError:
                return False

    def _port_accepts_connections(self) -> bool:
        """True once the server is actually accepting TCP connections on its port."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.1)
            return s.connect_ex(("localhost", self._port)) == 0

    def get_logs(self) -> List[RequestLog]:
        """Get request logs"""
        return self.request_log.copy()
    
    def clear_logs(self):
        """Clear request logs"""
        self.request_log = []


class MockServerManager:
    """
    Manages multiple mock servers for testing.
    
    Useful when testing connectors that interact with multiple APIs.
    """
    
    def __init__(self):
        self.servers: Dict[str, MockServer] = {}
        self._next_port = 9900
    
    def add_server(self, profile: MockProfile) -> MockServer:
        """Add and start a mock server"""
        if profile.name in self.servers:
            raise ValueError(f"Server '{profile.name}' already exists")
        
        # Assign port if not specified
        if profile.get_port() == 80:
            from urllib.parse import urlparse, urlunparse
            parsed = urlparse(profile.base_url)
            profile.base_url = urlunparse((
                parsed.scheme,
                f"{parsed.hostname}:{self._next_port}",
                parsed.path,
                parsed.params,
                parsed.query,
                parsed.fragment,
            ))
            self._next_port += 1
        
        server = MockServer(profile)
        server.start()
        self.servers[profile.name] = server
        
        return server

    def stop_server(self, name: str):
        """Stop a specific server"""
        if name in self.servers:
            self.servers[name].stop()
            del self.servers[name]
    
    def stop_all(self):
        """Stop all servers"""
        for name in list(self.servers.keys()):
            self.stop_server(name)
    
    def __enter__(self):
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop_all()


# =============================================================================
# STANDALONE FUNCTIONS
# =============================================================================

_server_manager: Optional[MockServerManager] = None


def get_server_manager() -> MockServerManager:
    """Get the global server manager instance"""
    global _server_manager
    if _server_manager is None:
        _server_manager = MockServerManager()
    return _server_manager


def start_mock_server(profile: MockProfile) -> MockServer:
    """Start a mock server from a profile"""
    manager = get_server_manager()
    return manager.add_server(profile)


def stop_mock_server(name: str):
    """Stop a mock server by name"""
    manager = get_server_manager()
    manager.stop_server(name)


# =============================================================================
# CLI ENTRY POINT
# =============================================================================

def main():
    """CLI entry point for running mock server standalone"""
    import argparse
    
    parser = argparse.ArgumentParser(description="Run a mock API server")
    parser.add_argument("profile", help="Path to MockProfile JSON file")
    parser.add_argument("--port", type=int, default=9999, help="Port to run on")
    parser.add_argument("--log-level", default="info", help="Log level")
    
    args = parser.parse_args()
    
    # Load profile
    with open(args.profile) as f:
        profile_data = json.load(f)
    
    profile = MockProfile(**profile_data)
    
    # Override port if specified
    if args.port != 9999:
        from urllib.parse import urlparse, urlunparse
        parsed = urlparse(profile.base_url)
        profile.base_url = urlunparse((
            parsed.scheme,
            f"{parsed.hostname}:{args.port}",
            parsed.path,
            parsed.params,
            parsed.query,
            parsed.fragment,
        ))
    
    # Configure logging
    logging.basicConfig(level=getattr(logging, args.log_level.upper()))
    logger = logging.getLogger("mock_server")
    
    # Run server
    server = MockServer(profile)
    logger.info("Starting mock server: %s", profile.name)
    logger.info("Base URL: %s", server.base_url)
    logger.info("Endpoints: %d", len(profile.endpoints))
    logger.info("Chaos mode: %s", "enabled" if profile.chaos_config.enabled else "disabled")
    logger.info("Press Ctrl+C to stop")
    
    try:
        uvicorn.run(server.app, host="0.0.0.0", port=server._port, log_level=args.log_level)
    except KeyboardInterrupt:
        logger.info("Stopping server...")


if __name__ == "__main__":
    main()

