import os
import shutil
import subprocess
import asyncio

import pytest

from agents.tool_generator.agents.qa import QAAgent
from agents.tool_generator.schemas.spec import (
    ConnectorSpec,
    ConnectorCategory,
    AuthConfig,
    AuthType,
    ConfigField,
    ResourceConfig,
    create_api_operations,
)


@pytest.fixture
def api_spec():
    return ConnectorSpec(
        name="qa_proto",
        display_name="QA Proto",
        version="1.0.0",
        description="qa proto",
        category=ConnectorCategory.API_SAAS,
        supports_source=True,
        supports_destination=False,
        supports_cdc=False,
        base_url="http://example.invalid",
        auth=AuthConfig(type=AuthType.BEARER, env_var="MCP_API_KEY"),
        config_fields=[ConfigField(name="api_key", required=False, secret=True, env_var="MCP_API_KEY")],
        operations=create_api_operations(),
        resources=[ResourceConfig(name="items", endpoint="/items")],
    )


def test_stdio_mcp_protocol_tools_list(api_spec, tmp_path):
    qa = QAAgent()
    # Provide a minimal connector implementation (avoid requiring jinja2 in the test environment)
    code = '''\
import sys
import os
import json
import logging

from base_connector import BaseMCPConnector

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class QAProtoMCPServer(BaseMCPConnector):
    def __init__(self):
        super().__init__()
        self.connector_type = "qa_proto"
        self.connector_category = "api_saas"
        self.supports_source = True
        self.supports_destination = False
        self.supports_cdc = False

    def validate_config(self, params=None):
        return {"success": True, "valid": True, "errors": [], "warnings": []}

    def test_connection(self, params=None):
        return {"success": True, "message": "ok"}

    def discover_schema(self, params=None):
        return {"success": True, "tables": [], "total_tables": 0}

    def export(self, params):
        return {"success": True, "data": [], "columns": [], "row_count": 0, "has_more": False}


if __name__ == "__main__":
    QAProtoMCPServer().run()
'''
    asyncio.run(qa._setup_test_environment(api_spec, code))
    res = asyncio.run(qa._test_stdio_mcp_protocol(api_spec))
    assert res["passed"] is True
    assert res.get("tools_found", 0) > 0

    # Cleanup temp dir created by QAAgent
    asyncio.run(qa._cleanup())


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        # daemon check
        subprocess.run(["docker", "info"], capture_output=True, timeout=3)
        return True
    except Exception:
        return False


def test_docker_mcp_protocol_network_only_smoke(api_spec):
    if not _docker_available():
        pytest.skip("Docker not available")

    # Ensure we don't expose host ports in tests; QA docker protocol uses internal network.
    os.environ.setdefault("DOCKER_NETWORK", "rsync-ai-mcp")

    qa = QAAgent()
    # Re-use the minimal connector code from the stdio test
    code = '''\
import sys
import os
import logging
from typing import Dict, Any, Optional

from base_connector import BaseMCPConnector

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class QAProtoMCPServer(BaseMCPConnector):
    def __init__(self):
        super().__init__()
        self.connector_type = "qa_proto"
        self.connector_category = "api_saas"
        self.supports_source = True
        self.supports_destination = False
        self.supports_cdc = False

    def validate_config(self, params=None):
        return {"success": True, "valid": True, "errors": [], "warnings": []}

    def test_connection(self, params=None):
        return {"success": True, "message": "ok"}

    def discover_schema(self, params=None):
        return {"success": True, "tables": [], "total_tables": 0}

    def export(self, params):
        return {"success": True, "data": [], "columns": [], "row_count": 0, "has_more": False}


def create_http_app():
    from fastapi import FastAPI
    from pydantic import BaseModel
    app = FastAPI()
    server = QAProtoMCPServer()

    class MCPRequest(BaseModel):
        jsonrpc: str = "2.0"
        id: Optional[int] = None
        method: str
        params: Optional[dict] = None

    @app.get("/health")
    async def health():
        return {"status": "healthy"}

    @app.post("/mcp")
    async def mcp(req: dict):
        return server.handle_request(req)

    return app


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("MCP_PORT", os.getenv("PORT", "8000")))
    uvicorn.run(create_http_app(), host="0.0.0.0", port=port)
'''
    asyncio.run(qa._setup_test_environment(api_spec, code))
    # If QA couldn't generate a Dockerfile (e.g. jinja2 missing), skip.
    if not (qa._connector_dir / "Dockerfile").exists():
        pytest.skip("Dockerfile not generated in this environment")
    res = asyncio.run(qa._test_docker_mcp_protocol(api_spec))
    assert res["passed"] is True
    asyncio.run(qa._cleanup())


