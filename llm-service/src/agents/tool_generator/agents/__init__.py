"""
Agent Swarm Package

Specialized agents for the Pure Agentic MCP Connector Transformation pipeline.

Agents:
- BaseAgent: Common functionality for all agents
- DocResearcherAgent: Fetches documentation using Context7 MCP
- ResearcherAgent: Analyzes API docs → MockProfile
- ArchitectAgent: Creates ConnectorSpec from API docs + MockProfile
- QAAgent: Validates generated connectors against mock servers
- AgentOrchestrator: Coordinates the agent pipeline

Usage:
    from agents import AgentOrchestrator
    
    orchestrator = AgentOrchestrator()
    result = await orchestrator.generate_connector(
        api_name="stripe",
        description="Payment processing API",
        docs_url="https://stripe.com/docs/api",
    )
"""

from .base import BaseAgent, AgentResult, AgentError
from .doc_researcher import DocResearcherAgent, DocumentationResult
from .researcher import ResearcherAgent
from .architect import ArchitectAgent
from .qa import QAAgent, QAFeedback, QAErrorCode
try:
    # These modules use package-relative imports and may not be importable in
    # certain test/dev sys.path setups. Keep `agents` import resilient.
    from .orchestrator import AgentOrchestrator, PipelineResult, PipelineStatus
except Exception:  # pragma: no cover
    AgentOrchestrator = None
    PipelineResult = None
    PipelineStatus = None

try:
    from .integration import register_agentic_routes, router as agentic_router
except Exception:  # pragma: no cover
    register_agentic_routes = None
    agentic_router = None

__all__ = [
    # Base
    "BaseAgent",
    "AgentResult",
    "AgentError",
    # Agents
    "DocResearcherAgent",
    "DocumentationResult",
    "ResearcherAgent",
    "ArchitectAgent",
    "QAAgent",
    "QAFeedback",
    "QAErrorCode",
    # Orchestrator
    "AgentOrchestrator",
    "PipelineResult",
    "PipelineStatus",
    # Integration
    "register_agentic_routes",
    "agentic_router",
]

