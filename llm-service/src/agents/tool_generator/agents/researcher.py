"""
Researcher Agent

Analyzes API documentation and produces a MockProfile for testing.

Responsibilities:
1. Fetch/parse API documentation from URL or text
2. Extract endpoint information
3. Infer authentication patterns
4. Generate MockProfile with realistic mock responses

The Researcher is the first agent in the pipeline and provides
the foundation for the Architect and QA agents.

VERSION: 1.0.0
"""

import os
import sys
import json
import re
import logging
import asyncio
from typing import Dict, Any, Optional, List
from datetime import datetime
from dataclasses import dataclass
from urllib.parse import urljoin

import requests

# Add parent directories
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from .base import BaseAgent, AgentResult, AgentError

from ._helpers import is_direct_spec_url
from schemas.mock import (
    MockProfile,
    MockEndpoint,
    MockResponse,
    ChaosConfig,
    AuthSimulation,
    HttpMethod,
    ResponseType,
)

logger = logging.getLogger(__name__)

# SSRF redirect budget for the user-supplied docs_url fetch — parity with the
# discoverer's ``_ssrf_guarded_get`` (initial request + up to 3 redirect hops,
# each re-validated against ``_is_public_host``).
_DOCS_FETCH_MAX_REDIRECTS = 3

_BASE_URL_BLACKLIST = {
    "http://localhost:9999",
    "http://localhost",
    "https://localhost",
    "http://127.0.0.1",
    "https://127.0.0.1",
    "https://api.example.com",
    "http://api.example.com",
}


def _normalize_api_base_url(candidate: str) -> str:
    """
    Normalize a URL-like string into a plausible *API base URL*.

    Generic rules:
    - Never return localhost/127.0.0.1/example.com placeholders
    - Prefer https
    - Convert common "developer portal" URL patterns into the real API host
      (e.g., developers.<domain>/docs/api/vN -> api.<domain>/vN)
    - Keep only scheme + host + optional /vN prefix
    """
    if not candidate:
        return ""

    c = str(candidate).strip()
    if c == "":
        return ""

    # Quick blacklist reject
    lc = c.lower().rstrip("/")
    if any(lc.startswith(b) for b in _BASE_URL_BLACKLIST):
        return ""

    from urllib.parse import urlparse

    try:
        parsed = urlparse(c)
    except Exception:
        return ""

    host = (parsed.hostname or "").strip().lower()
    path = (parsed.path or "").strip()
    if not host:
        return ""

    # Helper to pick version segment from common docs paths
    def _pick_version(p: str) -> str:
        m = re.search(r"(/v[0-9]+)", p)
        return m.group(1) if m else ""

    version = _pick_version(path)

    # Generic developer portal rewrites:
    #
    # - https://developers.<domain>/docs/api/v1  -> https://api.<domain>/v1
    # - https://docs.<domain>/api/v1            -> https://api.<domain>/v1
    # - https://developer.<domain>/api/v1       -> https://api.<domain>/v1
    #
    # Only rewrite when the path clearly indicates an API reference.
    if host.startswith("developers.") and ("/docs/api" in path or "/api" in path) and version:
        domain = host[len("developers."):]
        return f"https://api.{domain}{version}"
    if host.startswith("docs.") and "/api" in path and version:
        domain = host[len("docs."):]
        return f"https://api.{domain}{version}"
    if host.startswith("developer.") and "/api" in path and version:
        domain = host[len("developer."):]
        return f"https://api.{domain}{version}"

    # If this is a docs URL with a clear /api/vN structure and host already starts with api., keep it.
    if "/api" in path and host.startswith("api.") and version:
        return f"https://{host}{version}"

    # Default normalization: scheme + host + optional /vN
    scheme = (parsed.scheme or "https").lower()
    if scheme not in ("http", "https"):
        scheme = "https"
    # Prefer https in general
    scheme = "https" if scheme == "http" else scheme
    return f"{scheme}://{host}{version}"


def _extract_base_url_from_text(api_name: str, documentation: str) -> str:
    """
    Deterministically extract a plausible API base URL from documentation text.

    We use this as a fallback when the LLM doesn't reliably provide base_url.
    This prevents production connectors from defaulting to the mock server URL
    (localhost:9999), which causes runtime failures ("HTTP 0").
    """
    if not documentation:
        return ""

    api = (api_name or "").strip().lower()

    # Find all URLs
    urls = re.findall(r"https?://[a-zA-Z0-9.-]+(?:/[a-zA-Z0-9._~:/?#\\[\\]@!$&'()*+,;=%-]*)?", documentation)
    if not urls:
        return ""

    def score(u: str) -> int:
        s = u.lower().rstrip("/")
        if any(s.startswith(b) for b in _BASE_URL_BLACKLIST):
            return -10_000
        pts = 0
        # Prefer "api." subdomain and the api_name in hostname
        if "://api." in s:
            pts += 50
        if api and api in s:
            pts += 40
        # Prefer HTTPS
        if s.startswith("https://"):
            pts += 10
        # Prefer versioned API paths
        if "/v1" in s or "/v2" in s or "/v3" in s:
            pts += 8
        # Penalize documentation / developer portal URLs
        if "developers" in s or "docs" in s or "developer" in s:
            pts -= 15
        return pts

    best = max(urls, key=score)
    if score(best) <= 0:
        return ""

    normalized = _normalize_api_base_url(best)
    return normalized


# =============================================================================
# PROMPTS
# =============================================================================

RESEARCH_SYSTEM_PROMPT = """You are an expert API documentation analyst. Your task is to analyze API documentation and extract structured information about endpoints, authentication, and data models.

CRITICAL: You MUST output ONLY valid JSON with NO explanations, NO markdown, NO code fences.

Required JSON structure:
{
    "api_name": "string - normalized API name (lowercase, no spaces)",
    "display_name": "string - human readable name",
    "description": "string - brief description",
    "base_url": "string - base API URL",
    "auth": {
        "type": "bearer|api_key|basic|oauth2|none",
        "header_name": "string - auth header name (default: Authorization)",
        "token_prefix": "string - prefix like 'Bearer ' or empty"
    },
    "endpoints": [
        {
            "path": "string - endpoint path with {param} placeholders",
            "methods": ["GET", "POST", "PUT", "DELETE"],
            "description": "string - what this endpoint does",
            "response_example": { ... SMALL example, 3-5 key fields only ... },
            "pagination": "cursor|offset|page|none"
        }
    ],
    "objects": [
        {
            "name": "string - object/resource name (e.g., 'contacts')",
            "id_field": "string - ID field name",
            "fields": [
                {"name": "field_name", "type": "string|number|boolean|object|array"}
            ]
        }
    ]
}

Guidelines:
- Extract the most important endpoints (UP TO 25). Prioritize core list/read/
  create/update/delete operations; for large APIs skip niche/admin endpoints.
- Keep each "response_example" MINIMAL — 3-5 representative fields only. Do NOT
  reproduce full payloads: verbose examples blow the output token budget and
  truncate the JSON (large APIs like Jira fail this way).
- Use {param} syntax for path parameters
- For pagination, look for patterns like 'after', 'cursor', 'offset', 'page'
- Be precise about authentication requirements
- Keep the WHOLE response compact AND complete: a valid, fully-closed JSON object
  with fewer well-formed endpoints beats a longer list that gets cut off.

DO NOT wrap your output in markdown code fences. Output raw JSON only starting with {."""

RESEARCH_USER_PROMPT_TEMPLATE = """Analyze the following API documentation and extract endpoint information.

API Name: {api_name}
Description: {description}

Documentation:
{documentation}

{additional_context}

Output ONLY the JSON object. Do NOT include any markdown formatting, code blocks, or explanations. Start your response with the opening brace."""


# =============================================================================
# RESEARCHER AGENT
# =============================================================================

@dataclass
class ResearchResult:
    """Structured research output before conversion to MockProfile"""
    api_name: str
    display_name: str
    description: str
    base_url: str
    auth: Dict[str, Any]
    endpoints: List[Dict[str, Any]]
    objects: List[Dict[str, Any]]


class ResearcherAgent(BaseAgent):
    """
    Researcher Agent - Analyzes API docs and produces MockProfile.
    
    This is the first step in the connector generation pipeline.
    It produces a MockProfile that can be used by:
    - The QA Agent for testing
    - The Architect Agent for understanding API structure
    """
    
    def __init__(self):
        super().__init__("Researcher")
        self._http_client = requests.Session()
        self._http_client.headers.update({
            'User-Agent': 'MCP-Connector-Researcher/1.0'
        })
    
    async def execute(
        self,
        api_name: str,
        description: str = "",
        docs_url: str = None,
        docs_text: str = None,
        additional_context: str = "",
    ) -> AgentResult[MockProfile]:
        """
        Research an API and produce a MockProfile.
        
        Args:
            api_name: Name of the API (e.g., "stripe", "hubspot")
            description: Brief description of the API
            docs_url: URL to fetch documentation from
            docs_text: Pre-fetched documentation text
            additional_context: Any additional context for the LLM
        
        Returns:
            AgentResult containing MockProfile
        """
        start_time = datetime.now()
        self.log_step("API Research", "started")
        
        try:
            # Step 1: Gather documentation
            documentation = await self._gather_documentation(
                api_name, docs_url, docs_text
            )
            
            if not documentation:
                raise AgentError(
                    "Could not gather API documentation",
                    self.name,
                    {"api_name": api_name}
                )
            
            self.log(f"Gathered {len(documentation)} chars of documentation")
            
            # Step 2: Analyze with LLM
            research_result = await self._analyze_documentation(
                api_name, description, documentation, additional_context
            )
            
            self.log(f"Extracted {len(research_result.endpoints)} endpoints")
            
            # Step 3: Convert to MockProfile
            mock_profile = self._create_mock_profile(research_result)
            
            self.log_step("API Research", "completed")
            
            execution_time = (datetime.now() - start_time).total_seconds() * 1000
            
            return AgentResult(
                success=True,
                agent_name=self.name,
                output=mock_profile,
                metadata={
                    "api_name": api_name,
                    "endpoints_count": len(mock_profile.endpoints),
                    "documentation_length": len(documentation),
                    "research_base_url": research_result.base_url,  # Preserve real API base_url
                },
                execution_time_ms=execution_time,
                llm_tokens_used=self._total_tokens,
            )
            
        except Exception as e:
            self.log_step("API Research", "failed")
            self.log(f"Research failed: {e}", "error")
            
            execution_time = (datetime.now() - start_time).total_seconds() * 1000
            
            return AgentResult(
                success=False,
                agent_name=self.name,
                error=str(e),
                execution_time_ms=execution_time,
            )
    
    # =========================================================================
    # DOCUMENTATION GATHERING
    # =========================================================================
    
    async def _gather_documentation(
        self,
        api_name: str,
        docs_url: str = None,
        docs_text: str = None,
    ) -> str:
        """Gather API documentation from various sources"""
        
        documentation_parts = []

        # 1. Use provided text
        if docs_text:
            documentation_parts.append(docs_text)

        # 2. Fetch from URL.
        # Skip when caller already provided docs_text AND the URL is a direct
        # OpenAPI/Swagger spec — the orchestrator's augmentation step has
        # already turned the spec into a model-friendly summary; appending the
        # raw JSON here makes smaller models (qwen2.5:7b, mistral:7b) echo the
        # spec verbatim instead of producing the expected ResearchResult JSON.
        is_direct_spec = is_direct_spec_url(docs_url)

        if docs_url and not (docs_text and is_direct_spec):
            fetched = self._fetch_documentation(docs_url)
            if fetched:
                documentation_parts.append(fetched)
        
        # 3. Query LLM for built-in knowledge if no docs provided
        if not documentation_parts:
            self.log("No documentation provided, using LLM knowledge")
            llm_docs = await self._get_llm_knowledge(api_name)
            if llm_docs:
                documentation_parts.append(llm_docs)
        
        return "\n\n---\n\n".join(documentation_parts)
    
    def _fetch_documentation(self, url: str) -> Optional[str]:
        """Fetch documentation from a user-supplied URL — SSRF-guarded.

        ``url`` is the user's ``docs_url``, fetched server-side, so an attacker
        could aim it at an internal / cloud-metadata address (169.254.169.254,
        localhost, RFC1918) — or a public URL that 30x-redirects to one. Mirror
        the discoverer's spec-resolution gate (``_ssrf_guarded_get``): reject
        non-public hosts and re-validate EVERY redirect hop with
        ``_is_public_host``. ``requests`` follows redirects by default, which
        would skip the per-hop check, so redirect-follow is turned OFF and hops
        are walked manually within a bounded budget.
        """
        # Local import keeps this heavy module out of researcher's import graph
        # and mirrors the orchestrator's ``from .discoverer import ...`` pattern.
        from .discoverer import _is_public_host

        try:
            self.log(f"Fetching documentation from: {url}")
            current = url
            response = None
            for _ in range(_DOCS_FETCH_MAX_REDIRECTS + 1):
                if not _is_public_host(current):
                    self.log(
                        f"SSRF guard blocked non-public host for docs fetch: {current}",
                        "warning",
                    )
                    return None
                response = self._http_client.get(
                    current, timeout=30, allow_redirects=False
                )
                status = getattr(response, "status_code", None)
                if status is not None and 300 <= status < 400:
                    location = (response.headers or {}).get("location")
                    if not location:
                        break
                    current = urljoin(current, location)
                    continue
                break
            else:
                self.log(
                    f"SSRF guard: redirect budget exhausted for {url}", "warning"
                )
                return None
            if response is None:
                return None
            response.raise_for_status()

            content = response.text
            
            # Basic HTML cleaning if needed
            if '<html' in content.lower():
                content = self._clean_html(content)
            
            # Truncate if too long
            if len(content) > 50000:
                content = content[:50000] + "\n... [truncated]"
            
            self.log(f"Fetched {len(content)} chars from URL")
            return content
            
        except Exception as e:
            self.log(f"Failed to fetch docs from URL: {e}", "warning")
            return None
    
    def _clean_html(self, html: str) -> str:
        """Basic HTML to text conversion"""
        # Remove script and style
        html = re.sub(r'<script[^>]*>.*?</script>', '', html, flags=re.DOTALL | re.IGNORECASE)
        html = re.sub(r'<style[^>]*>.*?</style>', '', html, flags=re.DOTALL | re.IGNORECASE)
        
        # Remove HTML tags
        html = re.sub(r'<[^>]+>', ' ', html)
        
        # Clean whitespace
        html = re.sub(r'\s+', ' ', html)
        
        return html.strip()
    
    async def _get_llm_knowledge(self, api_name: str) -> Optional[str]:
        """Get API documentation from LLM's built-in knowledge"""
        try:
            response = await self.call_llm_async(
                system_prompt="""You are a technical documentation expert. 
Provide comprehensive API documentation for the requested API.
Include: base URL, authentication, common endpoints, request/response examples.""",
                user_prompt=f"""Provide detailed API documentation for: {api_name}

Include:
1. Official base URL
2. Authentication method
3. Main endpoints with HTTP methods
4. Example request/response payloads
5. Pagination patterns if applicable

Format as technical documentation.""",
                temperature=0.2,
            )
            return response
        except Exception as e:
            self.log(f"Failed to get LLM knowledge: {e}", "warning")
            return None
    
    # =========================================================================
    # DOCUMENTATION ANALYSIS
    # =========================================================================
    
    async def _analyze_documentation(
        self,
        api_name: str,
        description: str,
        documentation: str,
        additional_context: str,
    ) -> ResearchResult:
        """Analyze documentation with LLM and extract structured info"""
        
        # Keep the rendered prompt under BaseAgent.MAX_USER_PROMPT_CHARS (20k by
        # default). The template wrapper + description + additional_context can
        # add ~2-3k chars on top of the documentation; reserve a safety margin
        # so big doc payloads (Shopify Admin: 20k+ from Context7) don't hit the
        # hard cap and fail the whole research stage.
        max_doc_chars = max(1000, BaseAgent.MAX_USER_PROMPT_CHARS - 3000)
        user_prompt = RESEARCH_USER_PROMPT_TEMPLATE.format(
            api_name=api_name,
            description=description,
            documentation=documentation[:max_doc_chars],
            additional_context=additional_context or "No additional context provided.",
        )
        
        # Add timeout for LLM call. The Researcher feeds a multi-thousand-char
        # documentation slice into the model. Default tuned for the qwen2.5:7b
        # default (~50 tok/s on Apple Silicon → ~40s for a 2k-token JSON
        # output). The cap is operator-tunable so production deploys backed by
        # a fast hosted LLM can keep it tighter, or a heavier local model
        # (e.g. qwen2.5:32b) can extend it.
        researcher_timeout = float(os.getenv("RSYNC_RESEARCHER_LLM_TIMEOUT_S", "120") or "120")
        try:
            response = await asyncio.wait_for(
                self.call_llm_async(
                    system_prompt=RESEARCH_SYSTEM_PROMPT,
                    user_prompt=user_prompt,
                    temperature=0.1,
                ),
                timeout=researcher_timeout
            )
        except asyncio.TimeoutError:
            raise AgentError(
                f"LLM call timed out after {researcher_timeout:.0f}s",
                self.name,
                {"api_name": api_name, "stage": "documentation_analysis"}
            )
        
        # Parse response with enhanced error context
        try:
            data = self.parse_json_response(response)
        except AgentError as e:
            # Re-raise with more context for UI debugging
            e.details["api_name"] = api_name
            e.details["llm_provider"] = self._llm_provider
            e.details["model"] = self._ollama_model if self._llm_provider == "ollama" else self.DEFAULT_MODEL
            raise
        
        # Validate and create result
        rr = ResearchResult(
            api_name=data.get("api_name", api_name.lower().replace(" ", "_")),
            display_name=data.get("display_name", api_name),
            description=data.get("description", description),
            base_url=data.get("base_url", "") or "",
            auth=data.get("auth", {"type": "bearer"}),
            endpoints=data.get("endpoints", []),
            objects=data.get("objects", []),
        )

        # Normalize LLM-provided base_url first (handles developer-portal URLs and prefers API host).
        rr.base_url = _normalize_api_base_url(rr.base_url)

        # Deterministic base_url fallback (prevents mock/localhost URLs from leaking into spec)
        base_candidate = (rr.base_url or "").strip().lower().rstrip("/")
        if base_candidate == "" or any(base_candidate.startswith(b) for b in _BASE_URL_BLACKLIST):
            extracted = _extract_base_url_from_text(api_name=api_name, documentation=documentation)
            if extracted:
                rr.base_url = _normalize_api_base_url(extracted)
        return rr
    
    # =========================================================================
    # MOCK PROFILE CREATION
    # =========================================================================
    
    def _create_mock_profile(self, research: ResearchResult) -> MockProfile:
        """Convert research result to MockProfile"""
        
        # Create mock endpoints
        mock_endpoints: List[MockEndpoint] = []

        # Action-suffix normalization for mock profiles:
        # Some docs represent collection reads as "/resource/getAll" or "/resource/search".
        # Our generator normalizes these to "/resource", so the mock server must respond
        # on both paths to avoid false negatives in validation.
        action_suffixes = {
            "getall",
            "list",
            "search",
            "query",
            "getsummary",
            "summary",
            "add",
            "create",
            "update",
            "delete",
            "remove",
            "upsert",
        }
        action_prefix_re = re.compile(r"^(get|list|search|query|create|add|update|delete|remove|upsert)[a-z0-9_]*$")

        def _is_action_segment(seg: str) -> bool:
            s = (seg or "").strip().lower()
            if not s:
                return False
            if s in action_suffixes:
                return True
            return bool(action_prefix_re.match(s))

        def _strip_action_suffix(path: str) -> str:
            p = (path or "").strip()
            if not p:
                return p
            if not p.startswith("/"):
                p = "/" + p
            segs = [s for s in p.split("/") if s]
            if len(segs) < 2:
                return p
            last = (segs[-1] or "").strip().lower()
            prev = (segs[-2] or "").strip().lower()
            if _is_action_segment(last):
                # Avoid collapsing global endpoints like "/v1/search" -> "/v1"
                if not re.match(r"^v\\d+$", prev) and prev not in {"api", "rest"}:
                    return "/" + "/".join(segs[:-1])
            return p

        def _key(ep: MockEndpoint) -> tuple:
            methods = tuple(sorted([m.value for m in (ep.methods or [])]))
            return (str(ep.path or ""), methods)

        seen = set()
        
        for endpoint in research.endpoints:
            mock_endpoint = self._create_mock_endpoint(endpoint, research.objects)
            mock_endpoints.append(mock_endpoint)
            seen.add(_key(mock_endpoint))

            # Add alias endpoint without action suffix when applicable
            alias_path = _strip_action_suffix(str(mock_endpoint.path or ""))
            if alias_path and alias_path != mock_endpoint.path:
                alias_ep = MockEndpoint(
                    path=alias_path,
                    methods=mock_endpoint.methods,
                    description=(mock_endpoint.description or "") + " (alias)",
                    response=mock_endpoint.response,
                )
                if _key(alias_ep) not in seen:
                    mock_endpoints.append(alias_ep)
                    seen.add(_key(alias_ep))

        # Always include a root "/" endpoint for test_connection fallbacks.
        root = MockEndpoint(
            path="/",
            methods=[HttpMethod.GET],
            description="Root (mock-friendly connection test)",
            response=MockResponse(status_code=200, response_type=ResponseType.STATIC, body={"status": "ok"}),
        )
        if _key(root) not in seen:
            mock_endpoints.append(root)
            seen.add(_key(root))
        
        # Create auth simulation
        auth_sim = None
        if research.auth and research.auth.get("type") != "none":
            auth_sim = AuthSimulation(
                type=research.auth.get("type", "bearer"),
                valid_tokens=["test-api-key-123", "mock-token"],
                auth_header=research.auth.get("header_name", "Authorization"),
                token_prefix=research.auth.get("token_prefix", "Bearer "),
            )
        
        # Create profile
        return MockProfile(
            name=f"{research.api_name}-mock",
            description=f"Mock server for {research.display_name} API",
            base_url=f"http://localhost:9999",  # Will be assigned by manager
            endpoints=mock_endpoints,
            auth=auth_sim,
            chaos_config=ChaosConfig(
                enabled=True,
                latency_range_ms=(50, 200),
                error_rate=0.05,
            ),
        )
    
    def _create_mock_endpoint(
        self,
        endpoint: Dict[str, Any],
        objects: List[Dict[str, Any]]
    ) -> MockEndpoint:
        """Create a mock endpoint from research data"""
        
        path = endpoint.get("path", "/")
        methods = [HttpMethod(m) for m in endpoint.get("methods", ["GET"])]
        description = endpoint.get("description", "")
        response_example = endpoint.get("response_example", {})
        
        # Infer response type
        response_type = ResponseType.STATIC
        if "{" in str(response_example):
            response_type = ResponseType.TEMPLATE
        
        # Create mock response
        mock_response = MockResponse(
            status_code=200,
            response_type=response_type,
            body=response_example or self._generate_sample_response(path, objects),
        )
        
        return MockEndpoint(
            path=path,
            methods=methods,
            description=description,
            response=mock_response,
        )
    
    def _generate_sample_response(
        self,
        path: str,
        objects: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """Generate a sample response based on path and known objects"""
        
        # Try to match path to an object
        for obj in objects:
            obj_name = obj.get("name", "").lower()
            if obj_name in path.lower():
                # Generate list response for collection endpoints
                if path.endswith(f"/{obj_name}") or path.endswith(f"/{obj_name}s"):
                    return {
                        "results": [
                            self._generate_object_sample(obj),
                            self._generate_object_sample(obj),
                        ],
                        "paging": {"next": None}
                    }
                # Generate single object for ID endpoints
                elif "{id}" in path or "{" in path:
                    return self._generate_object_sample(obj)
        
        # Default response
        return {"status": "ok", "data": {}}
    
    def _generate_object_sample(self, obj: Dict[str, Any]) -> Dict[str, Any]:
        """Generate a sample object based on field definitions"""
        sample = {}
        
        # Add ID field
        id_field = obj.get("id_field", "id")
        sample[id_field] = "{{id}}"
        
        # Add other fields
        for field in obj.get("fields", []):
            name = field.get("name")
            field_type = field.get("type", "string")
            
            if name == id_field:
                continue
            
            # Generate sample value based on type
            if field_type == "string":
                sample[name] = f"sample_{name}"
            elif field_type == "number":
                sample[name] = 123
            elif field_type == "boolean":
                sample[name] = True
            elif field_type == "object":
                sample[name] = {}
            elif field_type == "array":
                sample[name] = []
            else:
                sample[name] = f"sample_{name}"
        
        # Add timestamp
        sample["created_at"] = "{{timestamp}}"
        
        return sample
    
