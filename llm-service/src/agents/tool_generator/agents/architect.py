"""
Architect Agent

Creates ConnectorSpec from API documentation and MockProfile.

Responsibilities:
1. Analyze API structure from research results
2. Map to appropriate connector category
3. Define operations, auth, and config fields
4. Apply externalized policy from capability_rules.yaml
5. Generate a complete, valid ConnectorSpec

The Architect is the second agent in the pipeline and uses
input from the Researcher to create the connector blueprint.

VERSION: 1.0.0
"""

import os
import sys
import json
import re
import logging
from typing import Dict, Any, Optional, List, Tuple
from datetime import datetime
from dataclasses import dataclass

# NOTE: This module is executed both in Docker (package mode: `python -m src.agents.tool_generator.service`)
# and occasionally in local dev via sys.path hacks. Importing schemas via different module paths will
# create duplicate classes (e.g. two different ConfigField types), which breaks Pydantic validation.
# Always prefer package imports first, then fall back to legacy imports.

from .base import BaseAgent, AgentResult, AgentError, load_capability_rules, get_category_config

try:
    # Docker/package mode
    from src.agents.tool_generator.schemas.spec import (
        ConnectorSpec,
        ConnectorCategory,
        AuthConfig,
        AuthType,
        OperationConfig,
        OperationType,
        ParameterDefinition,
        ParameterType,
        ResourceConfig,
        ConfigField,
        create_core_operations,
        create_database_operations,
        create_api_operations,
        create_storage_operations,
        get_default_config_fields,
        merge_config_fields,
    )
    from src.agents.tool_generator.schemas.mock import MockProfile
except Exception:
    # Local/dev mode (tool_generator dir on sys.path)
    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
    from schemas.spec import (
        ConnectorSpec,
        ConnectorCategory,
        AuthConfig,
        AuthType,
        OperationConfig,
        OperationType,
        ParameterDefinition,
        ParameterType,
        ResourceConfig,
        ConfigField,
        create_core_operations,
        create_database_operations,
        create_api_operations,
        create_storage_operations,
        get_default_config_fields,
        merge_config_fields,
    )
    from schemas.mock import MockProfile

# Import capability inference
try:
    from utils.capability_inferrer import infer_capabilities, InferredCapabilities
except ImportError:
    # Fallback for when running from different directory
    from ..utils.capability_inferrer import infer_capabilities, InferredCapabilities

# Import auth inference
try:
    from utils.auth_inferrer import infer_auth_type, InferredAuth
except ImportError:
    # Fallback for when running from different directory
    from ..utils.auth_inferrer import infer_auth_type, InferredAuth

# Import dependency inference/normalization (safe requirements.txt generation)
try:
    from utils.dependency_inferrer import (
        infer_python_dependencies_from_documentation,
        normalize_python_dependencies,
    )
except ImportError:
    from ..utils.dependency_inferrer import (
        infer_python_dependencies_from_documentation,
        normalize_python_dependencies,
    )

# Import write capability detection (for API/SaaS)
try:
    from utils.write_detector import WriteCapabilityDetector
    from utils.policy_loader import WritePolicyLoader
    from utils.endpoint_classifier import ApiEndpoint
except ImportError:
    # Fallback for when running from different directory
    from ..utils.write_detector import WriteCapabilityDetector
    from ..utils.policy_loader import WritePolicyLoader
    from ..utils.endpoint_classifier import ApiEndpoint

# Import resource synthesis (for API/SaaS resource curation)
try:
    from utils.resource_synthesizer import ResourceSynthesizer, SynthesisResult
    from utils.actions_synthesizer import ActionsToolSynthesizer, ActionsSynthesisResult
    from utils.authoritative_scorer import AuthoritativeScorer
except ImportError:
    # Fallback for when running from different directory
    from ..utils.resource_synthesizer import ResourceSynthesizer, SynthesisResult
    from ..utils.actions_synthesizer import ActionsToolSynthesizer, ActionsSynthesisResult
    from ..utils.authoritative_scorer import AuthoritativeScorer

# Import field templates
try:
    from field_templates import (
        get_formats_for_category,
        get_compressions_for_category,
        get_dependencies_for_formats,
        get_dependencies_for_compressions,
        should_expose_format_fields,
        should_expose_message_format,
        create_file_format_field,
        create_compression_field,
        create_message_format_field,
        create_aws_region_field,
    )
except ImportError:
    from ..field_templates import (
        get_formats_for_category,
        get_compressions_for_category,
        get_dependencies_for_formats,
        get_dependencies_for_compressions,
        should_expose_format_fields,
        should_expose_message_format,
        create_file_format_field,
        create_compression_field,
        create_message_format_field,
        create_aws_region_field,
    )

logger = logging.getLogger(__name__)


# =============================================================================
# PROMPTS
# =============================================================================

ARCHITECT_SYSTEM_PROMPT = """You are an expert software architect specializing in data integration connectors. Your task is to design a complete connector specification based on API documentation and research.

You must output valid JSON that follows this exact structure:
{
    "name": "string - connector identifier (lowercase, underscores allowed, e.g., 'hubspot_crm')",
    "display_name": "string - Human readable name (e.g., 'HubSpot CRM')",
    "description": "string - Brief description of what this connector does",
    
    "category": "ENUM: relational_db | document_db | cloud_storage | api_saas | streaming | data_warehouse | wide_column_db",
    
    "auth": {
        "type": "ENUM: none | api_key | bearer | basic | oauth2 | custom_header",
        "header_name": "string - Header name (default: 'Authorization')",
        "header_prefix": "string - Prefix like 'Bearer ' or '' for api_key",
        "env_var": "string - Environment variable name (e.g., 'HUBSPOT_API_KEY')",
        "oauth_provider": "string or null - OAuth provider name if the API supports OAuth2 (even when a token/PAT is the primary method)",
        "oauth_scopes": ["array of scope strings or null"],
        "authorize_url": "string or null - OAuth2 authorization endpoint from the docs (e.g. 'https://gitlab.com/oauth/authorize'); null if the API has no OAuth",
        "token_url": "string or null - OAuth2 token endpoint from the docs (e.g. 'https://gitlab.com/oauth/token'); null if the API has no OAuth"
    },
    
    "base_url": "string - Base API URL (required for api_saas)",
    
    "config_fields": [
        {
            "name": "string - field name (snake_case)",
            "type": "ENUM: string | integer | boolean | float",
            "required": true/false,
            "secret": true/false,
            "description": "string - Field description",
            "env_var": "string or null - Env var to read from"
        }
    ],
    
    "resources": [
        {
            "name": "string - resource name (e.g., 'contacts')",
            "endpoint": "string - API path (e.g., '/crm/v3/objects/contacts')",
            "id_field": "string - ID field name (default: 'id')",
            "supports_list": true/false,
            "supports_get": true/false,
            "supports_create": true/false,
            "pagination_type": "offset | cursor | page | link"
        }
    ],
    
    "custom_operations": [
        {
            "name": "string - operation name (snake_case)",
            "type": "ENUM: core | source | destination",
            "description": "string",
            "parameters": [
                {"name": "param_name", "type": "string", "required": true/false}
            ]
        }
    ],
    
    "python_dependencies": ["list of pip packages needed"],
    "supports_source": true/false,
    "supports_destination": true/false,
    "supports_cdc": true/false,
    "max_batch_size": 10000
}

Guidelines:
- Choose the MOST SPECIFIC category that fits
- For API_SAAS connectors, base_url is REQUIRED
- For databases, include typical config fields (host, port, database, user, password)
- Make auth.env_var follow the pattern: CONNECTOR_NAME_API_KEY or CONNECTOR_NAME_USER, etc.
- Include all resources discovered in the research
- custom_operations are ONLY for API-specific operations not covered by standard patterns
- All names must be snake_case
"""

ARCHITECT_USER_PROMPT_TEMPLATE = """Design a connector specification for the following API:

API Name: {api_name}
Description: {description}

Research Summary:
- Base URL: {base_url}
- Auth Type: {auth_type}
- Endpoints discovered: {endpoints_count}
- Objects/Resources: {objects}

Mock Profile Details:
{mock_profile_summary}

Category Guidance from Policy:
{category_guidance}

{additional_context}

Create the complete connector specification JSON. Focus on:
1. Correct category classification
2. Proper authentication setup
3. All discovered resources
4. Appropriate configuration fields

Output ONLY the JSON, no explanations."""


# =============================================================================
# ARCHITECT AGENT
# =============================================================================

@dataclass
class ArchitectOutput:
    """Intermediate output from LLM before full validation"""
    raw_spec: Dict[str, Any]
    category: str
    auth_type: str
    resource_count: int


class ArchitectAgent(BaseAgent):
    """
    Architect Agent - Creates ConnectorSpec from API docs and MockProfile.
    
    Uses:
    - Research results from ResearcherAgent (MockProfile)
    - Externalized policy from capability_rules.yaml
    - LLM for complex decision making
    
    Produces:
    - Fully validated ConnectorSpec ready for code generation
    """
    
    def __init__(self):
        super().__init__("Architect")
        self._capability_rules = load_capability_rules()
    
    async def execute(
        self,
        api_name: str,
        description: str = "",
        mock_profile: MockProfile = None,
        research_data: Dict[str, Any] = None,
        category_override: ConnectorCategory = None,
        qa_feedback: Optional[Dict[str, Any]] = None,
        developer_mode: bool = False,
    ) -> AgentResult[ConnectorSpec]:
        """
        Design a connector specification.
        
        Args:
            api_name: Name of the API
            description: Brief description
            mock_profile: MockProfile from ResearcherAgent
            research_data: Additional research data
            category_override: Force a specific category (Developer Mode)
            developer_mode: Enable developer mode for custom overrides
        
        Returns:
            AgentResult containing ConnectorSpec
        """
        start_time = datetime.now()
        self.log_step("Connector Architecture Design", "started")
        
        try:
            # Step 1: Analyze inputs and determine category
            category = await self._determine_category(
                api_name, description, mock_profile, research_data, category_override
            )
            self.log(f"Determined category: {category.value}")
            
            # Step 2: Get category-specific guidance
            category_guidance = self._get_category_guidance(category)
            
            # Step 3: Design spec with LLM
            # If this is a retry (post-QA), provide QA feedback so the LLM can correct mistakes.
            retry_context = ""
            if qa_feedback:
                try:
                    retry_context = self._build_retry_context(qa_feedback)
                except Exception as e:
                    logger.warning(f"Failed to build retry context: {e}")
                    retry_context = "\n\nPrevious QA feedback: (unavailable)\n"

            architect_output = await self._design_spec(
                api_name, description, mock_profile, research_data,
                category, category_guidance, developer_mode,
                additional_context=retry_context,
            )

            # Persist the stable API name into the raw spec so downstream inference
            # (auth env vars, capability gating, etc) can rely on a deterministic
            # identifier instead of an LLM-provided display name.
            if architect_output and architect_output.raw_spec is not None:
                safe_api_name = api_name.lower().replace(" ", "_").replace("-", "_")
                architect_output.raw_spec["_api_name"] = safe_api_name
            
            # Step 4: Extract documentation, capability signals, and auth signals for inference
            documentation = None
            doc_source = "unknown"
            capability_signals = None
            auth_signals = None
            
            if research_data:
                documentation = research_data.get("documentation", "")
                doc_source = research_data.get("source", "unknown")
                capability_signals = research_data.get("capability_signals", None)
                auth_signals = research_data.get("auth_signals", None)
            
            # Step 5: Build and validate ConnectorSpec with capability and auth inference
            spec = self._build_connector_spec(
                architect_output=architect_output,
                category=category,
                mock_profile=mock_profile,
                developer_mode=developer_mode,
                documentation=documentation,
                doc_source=doc_source,
                capability_signals=capability_signals,
                auth_signals=auth_signals,
                research_data=research_data,
            )
            
            self.log_step("Connector Architecture Design", "completed")
            
            execution_time = (datetime.now() - start_time).total_seconds() * 1000
            
            return AgentResult(
                success=True,
                agent_name=self.name,
                output=spec,
                metadata={
                    "category": category.value,
                    "operations_count": len(spec.operations),
                    "resources_count": len(spec.resources),
                    "config_fields_count": len(spec.config_fields),
                },
                execution_time_ms=execution_time,
                llm_tokens_used=self._total_tokens,
            )
            
        except Exception as e:
            self.log_step("Connector Architecture Design", "failed")
            self.log(f"Architecture failed: {e}", "error")
            
            execution_time = (datetime.now() - start_time).total_seconds() * 1000
            
            return AgentResult(
                success=False,
                agent_name=self.name,
                error=str(e),
                execution_time_ms=execution_time,
            )
    
    # =========================================================================
    # CATEGORY DETERMINATION
    # =========================================================================
    
    async def _determine_category(
        self,
        api_name: str,
        description: str,
        mock_profile: MockProfile = None,
        research_data: Dict[str, Any] = None,
        category_override: ConnectorCategory = None,
    ) -> ConnectorCategory:
        """Determine the appropriate connector category"""
        
        # Developer mode override
        if category_override:
            self.log(f"Using category override: {category_override.value}")
            return category_override
        
        # Keywords-based detection
        name_lower = api_name.lower()
        desc_lower = description.lower()
        
        # Database patterns
        if any(db in name_lower for db in ['mysql', 'postgres', 'oracle', 'sqlserver', 'mariadb']):
            return ConnectorCategory.RELATIONAL_DB
        if any(db in name_lower for db in ['mongo', 'couch', 'firebase']):
            return ConnectorCategory.DOCUMENT_DB
        if any(db in name_lower for db in ['cassandra', 'hbase', 'scylla']):
            return ConnectorCategory.WIDE_COLUMN_DB
        if any(db in name_lower for db in ['snowflake', 'bigquery', 'redshift', 'databricks']):
            return ConnectorCategory.DATA_WAREHOUSE
        
        # Storage patterns
        if any(s in name_lower for s in ['s3', 'gcs', 'azure blob', 'minio', 'storage']):
            return ConnectorCategory.CLOUD_STORAGE
        
        # Streaming patterns
        if any(s in name_lower for s in ['kafka', 'kinesis', 'pubsub', 'eventbridge']):
            return ConnectorCategory.STREAMING
        
        # Default to API/SaaS for anything with http endpoints
        if mock_profile and mock_profile.endpoints:
            return ConnectorCategory.API_SAAS
        
        # LLM fallback for ambiguous cases
        return await self._classify_with_llm(api_name, description, mock_profile)
    
    async def _classify_with_llm(
        self,
        api_name: str,
        description: str,
        mock_profile: MockProfile = None,
    ) -> ConnectorCategory:
        """Use LLM to classify ambiguous connectors"""
        
        safe_api_name = self._sanitize_llm_text(api_name, max_chars=200, field="api_name")
        safe_description = self._sanitize_llm_text(description, max_chars=2000, field="description")

        endpoints_info = ""
        if mock_profile:
            endpoints_info = f"Endpoints: {[e.path for e in mock_profile.endpoints[:5]]}"
        endpoints_info = self._sanitize_llm_text(endpoints_info, max_chars=500, field="endpoints_info")
        
        response = await self.call_llm_async(
            system_prompt="""Classify this API into exactly one category. 
Respond with ONLY the category name, nothing else.
Categories: relational_db, document_db, cloud_storage, api_saas, streaming, data_warehouse, wide_column_db""",
            user_prompt=f"""API: {safe_api_name}
Description: {safe_description}
{endpoints_info}

Category:""",
            temperature=0.0,
        )
        
        category_str = response.strip().lower()
        
        # Map to enum
        category_map = {
            'relational_db': ConnectorCategory.RELATIONAL_DB,
            'document_db': ConnectorCategory.DOCUMENT_DB,
            'cloud_storage': ConnectorCategory.CLOUD_STORAGE,
            'api_saas': ConnectorCategory.API_SAAS,
            'streaming': ConnectorCategory.STREAMING,
            'data_warehouse': ConnectorCategory.DATA_WAREHOUSE,
            'wide_column_db': ConnectorCategory.WIDE_COLUMN_DB,
        }
        
        return category_map.get(category_str, ConnectorCategory.API_SAAS)
    
    # =========================================================================
    # CATEGORY GUIDANCE
    # =========================================================================
    
    def _get_category_guidance(self, category: ConnectorCategory) -> str:
        """Get guidance for the category from capability_rules.yaml"""
        
        config = get_category_config(category.value)
        
        if not config:
            return f"No specific guidance for {category.value}. Use standard patterns."
        
        guidance_parts = [f"Category: {category.value}"]
        
        if 'source_operations' in config:
            guidance_parts.append(f"Source operations: {config['source_operations']}")
        
        if 'destination_operations' in config:
            guidance_parts.append(f"Destination operations: {config['destination_operations']}")
        
        if 'terminology' in config:
            guidance_parts.append(f"Terminology: {config['terminology']}")
        
        if 'auth_patterns' in config:
            guidance_parts.append(f"Common auth patterns: {config['auth_patterns']}")
        
        return "\n".join(guidance_parts)
    
    # =========================================================================
    # SPEC DESIGN
    # =========================================================================
    
    async def _design_spec(
        self,
        api_name: str,
        description: str,
        mock_profile: MockProfile = None,
        research_data: Dict[str, Any] = None,
        category: ConnectorCategory = None,
        category_guidance: str = "",
        developer_mode: bool = False,
        additional_context: str = "",
    ) -> ArchitectOutput:
        """Design the connector spec using LLM"""
        
        # Prepare mock profile summary
        mock_summary = "No mock profile available"
        base_url = ""
        auth_type = "bearer"
        endpoints_count = 0
        objects = []
        
        if mock_profile:
            mock_summary = f"""
Mock Server Name: {mock_profile.name}
Base URL: {mock_profile.base_url}
Auth Configured: {mock_profile.auth is not None}
Endpoints: {len(mock_profile.endpoints)}
Endpoint Paths: {[e.path for e in mock_profile.endpoints[:10]]}
"""
            auth_type = mock_profile.auth.type if mock_profile.auth else "bearer"
            endpoints_count = len(mock_profile.endpoints)
        
        # CRITICAL: Use real API base_url in the prompt (not the mock server URL).
        # Otherwise the LLM will faithfully copy localhost:9999 into the spec and the connector will
        # try to call the mock server in production, causing "HTTP 0" connection failures.
        if research_data:
            base_url = ((research_data.get("metadata") or {}).get("research_base_url") or "").strip()
        if not base_url and mock_profile:
            # Fallback only when we truly cannot infer a real base URL.
            base_url = (mock_profile.base_url or "").strip()

        if research_data:
            objects = research_data.get('objects', [])
        
        user_prompt = ARCHITECT_USER_PROMPT_TEMPLATE.format(
            api_name=api_name,
            description=description,
            base_url=base_url,
            auth_type=auth_type,
            endpoints_count=endpoints_count,
            objects=json.dumps(objects[:5]) if objects else "None discovered",
            mock_profile_summary=mock_summary,
            category_guidance=category_guidance,
            additional_context=((f"Developer Mode: {developer_mode}" if developer_mode else "") + (additional_context or "")),
        )
        
        response = await self.call_llm_async(
            system_prompt=ARCHITECT_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.1,
        )
        
        raw_spec = self.parse_json_response(response)
        
        return ArchitectOutput(
            raw_spec=raw_spec,
            category=raw_spec.get('category', category.value if category else 'api_saas'),
            auth_type=raw_spec.get('auth', {}).get('type', 'bearer'),
            resource_count=len(raw_spec.get('resources', [])),
        )
    
    # =========================================================================
    # SPEC BUILDING
    # =========================================================================
    
    def _build_connector_spec(
        self,
        architect_output: ArchitectOutput,
        category: ConnectorCategory,
        mock_profile: MockProfile = None,
        developer_mode: bool = False,
        documentation: str = None,
        doc_source: str = "unknown",
        capability_signals: Dict[str, Any] = None,
        auth_signals: Dict[str, Any] = None,
        research_data: Dict[str, Any] = None,
    ) -> ConnectorSpec:
        """Build and validate the ConnectorSpec from LLM output"""
        
        raw = architect_output.raw_spec
        connector_name = raw.get('_api_name') or raw.get('name', 'connector')
        
        # ==========================================================================
        # Build AuthConfig using documentation-driven inference
        # ==========================================================================
        # This uses the auth inferrer module which analyzes:
        # 1. Connector-specific overrides (highest priority)
        # 2. Documentation signals (requires ≥2 keyword matches)
        # 3. Category defaults (fallback)
        
        # Get auth signals - check parameter first, then research_data
        if auth_signals is None and research_data:
            auth_signals = research_data.get('auth_signals')
        
        # Infer auth type from documentation
        inferred_auth = infer_auth_type(
            connector_name=connector_name,
            category=category.value,
            documentation=documentation,
            doc_source=doc_source,
            auth_signals=auth_signals,
        )
        
        logger.info(
            f"Auth inference result for {connector_name}: "
            f"type={inferred_auth.auth_type}, source={inferred_auth.source}, "
            f"confidence={inferred_auth.confidence:.2f}"
        )
        
        # Build AuthConfig from inferred auth
        auth_type = AuthType(inferred_auth.auth_type)
        auth_kwargs = {
            'type': auth_type,
            'header_name': inferred_auth.header_name,
            'header_prefix': inferred_auth.header_prefix,
            'env_var': inferred_auth.env_var or f"{connector_name.upper()}_API_KEY",
        }
        
        # For BASIC auth, add username/password env vars
        if auth_type == AuthType.BASIC:
            auth_kwargs['username_env'] = inferred_auth.username_env
            auth_kwargs['password_env'] = inferred_auth.password_env
        
        # OAuth metadata can be present even when the PRIMARY auth type is bearer/api_key.
        # This allows the UI to show "OAuth (optional)" based on Context7 docs, without
        # forcing OAuth-only config fields (client_id/client_secret) for connectors that
        # still commonly support PAT/API keys.
        if inferred_auth.oauth_provider:
            auth_kwargs['oauth_provider'] = inferred_auth.oauth_provider
        if inferred_auth.oauth_scopes:
            auth_kwargs['oauth_scopes'] = inferred_auth.oauth_scopes

        # ----------------------------------------------------------------------
        # Overlay auth details extracted directly from the API documentation.
        # infer_auth_type() above is regex/heuristic: it identifies the auth *type*
        # but cannot capture OAuth2 endpoint URLs/scopes or non-default header names.
        # The architect LLM read the full docs and emits those in raw["auth"]; the
        # regex pass over the docs (auth_signals) is the deterministic fallback.
        # Routing them here is what makes a generated OAuth connector usable: without
        # authorize_url/token_url the providers.json entry is hollow and the
        # "Connect with <provider>" flow can never start (see session_fast_path
        # _upsert_oauth_provider_safe).
        # ----------------------------------------------------------------------
        llm_auth = raw.get('auth') if isinstance(raw.get('auth'), dict) else {}
        sig = auth_signals or {}

        def _doc_url(*candidates):
            for cand in candidates:
                if isinstance(cand, str) and cand.strip().lower().startswith(("http://", "https://")):
                    # Strip any example query/fragment so the registry stores the bare
                    # endpoint (the platform appends client_id/redirect_uri/scope itself).
                    return cand.strip().split("?", 1)[0].split("#", 1)[0]
            return None

        doc_authorize_url = _doc_url(llm_auth.get('authorize_url'), sig.get('authorize_url'))
        if doc_authorize_url:
            auth_kwargs['authorize_url'] = doc_authorize_url
        doc_token_url = _doc_url(llm_auth.get('token_url'), sig.get('token_url'))
        if doc_token_url:
            auth_kwargs['token_url'] = doc_token_url

        # Scopes: keep the regex-inferred value if present, else take the LLM's list.
        if not auth_kwargs.get('oauth_scopes'):
            for cand in (llm_auth.get('oauth_scopes'), sig.get('oauth_scopes')):
                if isinstance(cand, list) and cand:
                    auth_kwargs['oauth_scopes'] = [str(s) for s in cand if s]
                    break

        # Non-OAuth: honor a custom header name straight from the docs (e.g. GitLab's
        # "PRIVATE-TOKEN", "X-API-Key") when the heuristic only had the default.
        llm_header_name = (llm_auth.get('header_name') or "").strip()
        if (
            llm_header_name
            and llm_header_name.lower() != "authorization"
            and auth_kwargs.get('header_name', 'Authorization') == 'Authorization'
        ):
            auth_kwargs['header_name'] = llm_header_name
            if isinstance(llm_auth.get('header_prefix'), str):
                auth_kwargs['header_prefix'] = llm_auth['header_prefix']

        # If the docs declared OAuth endpoints but the heuristic chose a token-based
        # PRIMARY auth (PAT/api_key — common for GitLab/GitHub), still record the
        # provider so OAuth can be offered as an option. session_fast_path
        # _upsert_oauth_provider_safe keys off oauth_provider + these URLs.
        if (auth_kwargs.get('authorize_url') or auth_kwargs.get('token_url')) and not auth_kwargs.get('oauth_provider'):
            auth_kwargs['oauth_provider'] = connector_name
        
        auth_config = AuthConfig(**auth_kwargs)
        
        # Build config fields - start with category/auth defaults
        default_fields = get_default_config_fields(category, auth_type)

        # Some APIs (e.g., Segment) use HTTP Basic with an empty password where the
        # "username" is effectively an API key (write key) and password is blank.
        # When the auth rules explicitly set an empty password_env, treat the password
        # field as optional in the generated connector config schema.
        if (
            category == ConnectorCategory.API_SAAS
            and auth_type == AuthType.BASIC
            and isinstance(inferred_auth.password_env, str)
            and inferred_auth.password_env.strip() == ""
        ):
            for f in default_fields:
                if getattr(f, "name", "") == "password":
                    f.required = False
                    if not getattr(f, "description", ""):
                        f.description = "Password (optional)"
                    break
        
        # Parse custom fields from LLM
        custom_fields = []
        name_lc = (connector_name or "").strip().lower()

        def _is_disallowed_config_field(field_name: str) -> bool:
            """
            Filter out config fields that should never be exposed to end-users.

            Rationale:
            - The Digital Twin/mock server is an internal QA mechanism. Users should not be asked
              for mock server settings like `mock_base_url`.
            - Some upstream docs/LLM outputs will hallucinate "username/password" for AWS services;
              we prefer AWS IAM credentials or the ambient boto3 credential chain.
            """
            fn = (field_name or "").strip().lower()
            if not fn:
                return True
            # Internal-only QA/mock fields
            if fn in {"mock_server_name", "mock_base_url"} or fn.startswith("mock_"):
                return True
            # AWS Lambda is not authenticated via username/password
            if name_lc in {"aws_lambda", "aws-lambda"} and fn in {"username", "password"}:
                return True
            return False

        for cf in raw.get('config_fields', []) or []:
            if not isinstance(cf, dict):
                continue
            fname = cf.get("name")
            if _is_disallowed_config_field(str(fname or "")):
                continue
            custom_fields.append(
                ConfigField(
                    name=fname,
                    type=ParameterType(cf.get('type', 'string')),
                    required=cf.get('required', True),
                    secret=cf.get('secret', False),
                    description=cf.get('description', ''),
                    env_var=cf.get('env_var'),
                )
            )
        
        # Add category-specific format/compression fields
        category_value = category.value
        
        # For cloud_storage and data_warehouse: add file_format and compression
        if should_expose_format_fields(category_value):
            custom_fields.append(create_file_format_field(category_value, required=False, default="json"))
            custom_fields.append(create_compression_field(category_value, required=False, default="none"))
        
        # For streaming: add message_format
        if should_expose_message_format(category_value):
            custom_fields.append(create_message_format_field(required=False, default="json"))

        # For S3-like cloud storage connectors: expose AWS region as a dropdown (enum) in UI.
        # Frontend renders selects only when JSON schema contains `enum`.
        if category_value == "cloud_storage":
            is_s3_like = ("s3" in name_lc) or ("minio" in name_lc)
            if is_s3_like:
                custom_fields.append(create_aws_region_field(required=True, default="us-east-1"))

        # AWS Lambda: use AWS IAM credentials (boto3 credential chain) instead of username/password.
        # Even though the connector is classified as api_saas, its auth model is AWS-style.
        if category_value == "api_saas" and name_lc in {"aws_lambda", "aws-lambda"}:
            # Region as a dropdown
            custom_fields.append(create_aws_region_field(required=True, default="us-east-1"))
            # Optional explicit credentials (leave blank to use IAM role / env / shared credentials)
            custom_fields.extend(
                [
                    ConfigField(
                        name="aws_access_key_id",
                        type=ParameterType.STRING,
                        required=False,
                        secret=True,
                        description="AWS Access Key ID (optional; leave blank to use IAM role/ambient creds)",
                        env_var="AWS_ACCESS_KEY_ID",
                    ),
                    ConfigField(
                        name="aws_secret_access_key",
                        type=ParameterType.STRING,
                        required=False,
                        secret=True,
                        description="AWS Secret Access Key (optional; leave blank to use IAM role/ambient creds)",
                        env_var="AWS_SECRET_ACCESS_KEY",
                    ),
                    ConfigField(
                        name="aws_session_token",
                        type=ParameterType.STRING,
                        required=False,
                        secret=True,
                        description="AWS Session Token (optional; required for temporary credentials)",
                        env_var="AWS_SESSION_TOKEN",
                    ),
                    ConfigField(
                        name="endpoint_url",
                        type=ParameterType.STRING,
                        required=False,
                        secret=False,
                        description="Custom AWS Lambda endpoint URL (optional; useful for LocalStack)",
                        env_var="AWS_LAMBDA_ENDPOINT_URL",
                    ),
                ]
            )
        
        # Merge: custom fields override defaults
        config_fields = merge_config_fields(default_fields, custom_fields)

        # --------------------------------------------------------------------------
        # Generic "optional OAuth" support for API/SaaS connectors
        #
        # Problem:
        # Some APIs support BOTH:
        # - API token / API key (often in a custom header like x-api-token)
        # - OAuth2 bearer tokens (Authorization: Bearer ...)
        #
        # Our platform wants to support "API token first, OAuth later" without requiring
        # separate connector code paths or forcing OAuth client_id/client_secret fields.
        #
        # Approach:
        # If OAuth is supported (oauth_provider set) BUT primary auth is api_key/bearer,
        # make token fields optional in the schema and enforce the "one-of" rule at runtime
        # in validate_config() (template handles this).
        #
        # This keeps orchestrator validation generic (no XOR logic in required_config) while
        # still preventing empty configs at runtime.
        # --------------------------------------------------------------------------
        try:
            if (
                category_value == "api_saas"
                and bool(inferred_auth.oauth_provider)
                and auth_type in (AuthType.API_KEY, AuthType.BEARER)
            ):
                by_name = {f.name: f for f in (config_fields or [])}

                def _ensure_field(
                    name: str,
                    *,
                    secret: bool = True,
                    description: str = "",
                ) -> None:
                    if name in by_name and by_name[name] is not None:
                        # Make optional (XOR enforced in validate_config)
                        by_name[name].required = False
                        if secret:
                            by_name[name].secret = True
                        if description and not (by_name[name].description or "").strip():
                            by_name[name].description = description
                        return
                    by_name[name] = ConfigField(
                        name=name,
                        type=ParameterType.STRING,
                        required=False,
                        secret=bool(secret),
                        description=description,
                    )

                # Always allow OAuth-style bearer token input when OAuth is supported.
                _ensure_field(
                    "access_token",
                    secret=True,
                    description="OAuth access token (Bearer). If provided, it takes precedence over api_key.",
                )

                # If primary auth is api_key, keep api_key present but optional.
                if auth_type == AuthType.API_KEY:
                    _ensure_field(
                        "api_key",
                        secret=True,
                        description="API token/key (e.g., Pipedrive API token). Used when access_token is not provided.",
                    )

                # IMPORTANT: OAuth app credentials should not be required per-connection in our platform.
                # They are typically configured centrally (API Gateway env / oauth_registry).
                # If the LLM added these as required fields, downgrade them to optional so users can
                # connect with API tokens now and OAuth tokens later.
                for oauth_field in ("client_id", "client_secret", "redirect_uri"):
                    if oauth_field in by_name and by_name[oauth_field] is not None:
                        by_name[oauth_field].required = False

                # Preserve original ordering as much as possible
                config_fields = list(by_name.values())

                # Everything above deliberately leaves EVERY credential field
                # optional, so neither the orchestrator's pre-start gate
                # (missingRequiredConfig) nor the connection form's Save/Test gate
                # can require one — by design: the one-of rule lives in the
                # generated validate_config. Say so in the metadata. Without this
                # the connector is indistinguishable from stripe's bug (a bearer
                # method naming four credential keys with required: []), which let
                # a credential-less connection save and fail at first use, and
                # llm-service/tests/test_connector_auth_contract.py rejects the
                # ambiguity rather than guessing which one it is looking at.
                auth_config.credentials_optional = True
        except Exception:
            # Never fail generation due to optional OAuth field adjustments.
            pass
        
        # Build resources using ResourceSynthesizer (new curated approach)
        # This replaces the old LLM-generated resource list with a safer, more reliable pipeline.
        resources = []
        synthesis_result: Optional[SynthesisResult] = None
        actions_result: Optional[ActionsSynthesisResult] = None
        # Optional user hint carried through PipelineContext (best-effort)
        api_category_hint: Optional[str] = (research_data or {}).get("api_category_hint") or None
        if isinstance(api_category_hint, str):
            api_category_hint = api_category_hint.strip().lower() or None
        
        if category == ConnectorCategory.API_SAAS:
            def _raw_to_resources():
                """Convert the researcher's mock_profile resources (raw['resources'])
                into ResourceConfig objects. Fallback for when ResourceSynthesizer
                yields nothing (see the zero-resource guard below)."""
                out = []
                for res in (raw.get('resources', []) or []):
                    if not isinstance(res, dict):
                        continue
                    name = res.get('name')
                    if not name:
                        continue
                    id_field = res.get('id_field')
                    if not isinstance(id_field, str) or not id_field.strip():
                        id_field = "id"
                    out.append(ResourceConfig(
                        name=name,
                        endpoint=res.get('endpoint', f"/{name}"),
                        id_field=id_field,
                        supports_list=bool(res.get('supports_list', True)),
                        supports_get=bool(res.get('supports_get', True)),
                        supports_create=bool(res.get('supports_create', False)),
                        supports_update=bool(res.get('supports_update', False)),
                        supports_delete=bool(res.get('supports_delete', False)),
                        pagination_type=res.get('pagination_type', 'offset') or 'offset',
                    ))
                return out
            try:
                # Use ResourceSynthesizer for curated resource generation
                synthesizer = ResourceSynthesizer()
                
                doc_eps = (research_data or {}).get("doc_api_endpoints") or []
                doc_auth_info = (research_data or {}).get("doc_auth_info")
                doc_text = research_data.get("documentation", "") if research_data else ""
                doc_length = len(doc_text)
                doc_source = research_data.get("source", "context7") if research_data else "context7"
                doc_metadata = research_data.get("metadata", {}) if research_data else {}
                # Optional category hint is only used for fallback tiers when docs are weak.
                # Priority:
                # 1) user-provided hint (from PipelineContext)
                # 2) OAuth registry metadata (when present)
                try:
                    provider = getattr(inferred_auth, "oauth_provider", None) or getattr(auth_config, "oauth_provider", None)
                    if not api_category_hint and provider:
                        # oauth_registry is provided via shared/mcp-connectors/oauth in Docker
                        from oauth.oauth_registry import OAUTH_PROVIDERS  # type: ignore
                        pcfg = (OAUTH_PROVIDERS or {}).get(str(provider), {}) or {}
                        hint = (pcfg.get("category") or "").strip().lower()
                        if hint:
                            api_category_hint = hint
                except Exception:
                    pass
                
                synthesis_result = synthesizer.synthesize(
                    api_name=connector_name,
                    doc_api_endpoints=doc_eps,
                    doc_auth_info=doc_auth_info,
                    doc_text=doc_text,
                    doc_length=doc_length,
                    doc_source=doc_source,
                    doc_metadata=doc_metadata,
                    category="api_saas",
                    api_category_hint=api_category_hint,
                )
                
                # Convert synthesis result to ResourceConfig objects
                for res_dict in synthesis_result.resources:
                    resources.append(ResourceConfig(
                        name=res_dict["name"],
                        endpoint=res_dict["endpoint"],
                        id_field=res_dict.get("id_field", "id"),
                        supports_list=res_dict.get("supports_list", True),
                        supports_get=res_dict.get("supports_get", True),
                        supports_create=res_dict.get("supports_create", False),
                        supports_update=res_dict.get("supports_update", False),
                        supports_delete=res_dict.get("supports_delete", False),
                        pagination_type=res_dict.get("pagination_type", "offset"),
                    ))
                
                self.log(f"ResourceSynthesizer produced {len(resources)} curated resources", level="info")
                for reason in synthesis_result.reasons:
                    self.log(f"  {reason}", level="debug")
            except Exception as e:
                # Fallback to LLM-generated resources if synthesis raised.
                self.log(f"ResourceSynthesizer failed: {e}, falling back to LLM resources", level="warning")
                resources.extend(_raw_to_resources())

            # ResourceSynthesizer can return SUCCESS with zero resources when all of
            # its sources come up empty (Context7 structured endpoints empty AND the
            # API is not in resource_fallbacks.yaml). An empty resource map yields a
            # connector that authenticates but cannot export/import any data, so fall
            # back to the researcher's LLM-extracted resources from the mock_profile.
            if not resources:
                resources = _raw_to_resources()
                if resources:
                    self.log(
                        f"ResourceSynthesizer returned 0 resources; fell back to "
                        f"{len(resources)} LLM resources from the researcher mock_profile",
                        level="warning",
                    )
            # Actions synthesis is best-effort: never cause resource fallback.
            if synthesis_result is not None:
                try:
                    actions_synthesizer = ActionsToolSynthesizer()
                    actions_result = actions_synthesizer.synthesize(
                        doc_api_endpoints=doc_eps,
                        doc_text=doc_text,
                        api_category_hint=api_category_hint,
                    )
                    self.log(f"ActionsToolSynthesizer produced {len(actions_result.actions)} curated actions", level="info")
                except Exception as e:
                    self.log(f"ActionsToolSynthesizer failed (continuing without actions): {e}", level="warning")
        else:
            # Non-API/SaaS categories: use LLM-generated resources as before
            # NOTE: For DB/warehouse connectors the LLM may hallucinate resources with missing fields.
            # Fail-closed by sanitizing and/or skipping invalid entries.
            raw_resources = raw.get('resources', []) or []
            for res in raw_resources:
                if not isinstance(res, dict):
                    continue
                name = res.get('name')
                if not name:
                    continue
                id_field = res.get('id_field')
                if not isinstance(id_field, str) or not id_field.strip():
                    id_field = "id"
                resources.append(ResourceConfig(
                    name=name,
                    endpoint=res.get('endpoint', f"/{name}"),
                    id_field=id_field,
                    supports_list=bool(res.get('supports_list', True)),
                    supports_get=bool(res.get('supports_get', True)),
                    supports_create=bool(res.get('supports_create', False)),
                    supports_update=bool(res.get('supports_update', False)),
                    supports_delete=bool(res.get('supports_delete', False)),
                    pagination_type=res.get('pagination_type', 'offset') or 'offset',
                ))

        # ---------------------------------------------------------------------
        # Align resources to Context7 structured endpoints (best-effort)
        #
        # Even with ResourceSynthesizer, doc-text extraction can surface alternate base paths
        # (e.g. "/api/v2/...") that are not present in Context7 structured endpoints.
        #
        # This step maps resources onto documented GET endpoints where possible and drops
        # non-GET/non-resource endpoints from the curated resource list.
        # ---------------------------------------------------------------------
        try:
            doc_eps_for_align = (research_data or {}).get("doc_api_endpoints") or []
            if doc_eps_for_align:
                resources = self._align_and_filter_resources_to_docs(resources, doc_eps_for_align)
        except Exception:
            # Best-effort: never crash spec build; QA will still catch contradictions.
            pass

        # ---------------------------------------------------------------------
        # Pagination inference + validation (deterministic, fail-closed for invalid)
        # Priority:
        # 1) Explicit valid pagination_type from LLM output
        # 2) Context7 structured endpoints (research_data.doc_api_endpoints)
        # 3) MockProfile endpoint matcher/response hints
        # 4) Default offset
        # ---------------------------------------------------------------------
        resources = self._apply_pagination_inference(resources, research_data=research_data, mock_profile=mock_profile)
        
        # Build operations - start with category defaults
        operations = self._get_default_operations(category)
        
        # Add custom operations from LLM
        for custom_op in raw.get('custom_operations', []):
            operations.append(OperationConfig(
                name=custom_op.get('name'),
                type=OperationType(custom_op.get('type', 'source')),
                description=custom_op.get('description', ''),
                parameters=[
                    ParameterDefinition(
                        name=p.get('name'),
                        type=ParameterType(p.get('type', 'string')),
                        required=p.get('required', False),
                    )
                    for p in custom_op.get('parameters', [])
                ],
            ))

        # Deduplicate operations by name (prefer later definitions, usually from LLM)
        # This prevents malformed specs like duplicate export/discover_schema from
        # failing pre-generation validation.
        ops_by_name: Dict[str, OperationConfig] = {}
        for op in operations:
            if not op or not getattr(op, "name", None):
                continue
            ops_by_name[op.name] = op  # last wins

        deduped_ops: List[OperationConfig] = []
        seen_names = set()
        for op in operations:
            if not op or not getattr(op, "name", None):
                continue
            if op.name in seen_names:
                continue
            if ops_by_name.get(op.name) is op:
                deduped_ops.append(op)
                seen_names.add(op.name)

        operations = deduped_ops
        
        # Determine connector identifier early (used for dependency + capability inference).
        # Prefer the original api_name passed through the pipeline when available.
        connector_name = raw.get('_api_name') or raw.get('name', 'unknown_connector')

        # Build dependencies
        python_deps = raw.get('python_dependencies', [])
        if not python_deps:
            python_deps = self._get_default_dependencies(category)
        
        # Inject dependencies based on advertised formats and compressions
        category_value = category.value
        supported_formats = get_formats_for_category(category_value)
        supported_compressions = get_compressions_for_category(category_value)
        
        format_deps = get_dependencies_for_formats(supported_formats)
        compression_deps = get_dependencies_for_compressions(supported_compressions)
        
        # Merge all dependencies (deduplicate)
        all_deps = set(python_deps)
        all_deps.update(format_deps)
        all_deps.update(compression_deps)
        # AWS Lambda connectors use boto3 (SigV4 + credential chain) rather than username/password.
        if (connector_name or "").strip().lower().replace("-", "_") == "aws_lambda":
            all_deps.add("boto3>=1.26.0")

        # Context7-assisted dependency inference (fail-closed):
        # Only accept dependencies from a curated allowlist so Docker builds remain reliable.
        try:
            if documentation and doc_source == "context7":
                all_deps.update(infer_python_dependencies_from_documentation(documentation))
        except Exception as e:
            self.log(f"Dependency inference from Context7 docs failed (ignored): {e}", "warning")

        python_deps = sorted(list(all_deps))

        # Filter out standard-library modules that are sometimes incorrectly suggested as pip deps.
        # Example: "sqlite3" is a stdlib module, not a pip-installable package.
        stdlib_modules = {"sqlite3"}
        python_deps = [
            dep for dep in python_deps
            if not any(dep == m or dep.startswith(m + "==") or dep.startswith(m + ">=") for m in stdlib_modules)
        ]
        
        # Determine base_url: CRITICAL FIX (Jan 2026)
        # For api_saas connectors, never use the mock server's base_url (localhost:9999) as the default.
        # We must use the *real* API base_url (from ResearchResult) so connectors work for test_connection.
        # The mock_profile.base_url is only used during QA offline testing via MCP_BASE_URL env override.
        base_url = raw.get('base_url')
        # If LLM provided a docs/developer-portal URL, treat it as non-authoritative and prefer research metadata.
        bu = (base_url or "").strip().lower()
        if bu and ("localhost" in bu or "127.0.0.1" in bu or "developers." in bu or "docs." in bu or "/docs/" in bu):
            base_url = ""
        if not base_url and research_data:
            # PRIORITY 1: Use the real API base_url discovered by ResearcherAgent (passed via research metadata)
            base_url = (research_data.get("metadata") or {}).get("research_base_url") or ""
        if not base_url and mock_profile:
            # FALLBACK: Only use mock_profile.base_url if we have no other choice (rare; usually mock is localhost)
            base_url = mock_profile.base_url

        # AWS Lambda connectors use boto3 and do not need an HTTP base_url.
        if (connector_name or "").strip().lower().replace("-", "_") == "aws_lambda":
            base_url = ""
        
        # =====================================================================
        # CAPABILITY INFERENCE (new)
        # Use layered approach: override > documentation > operations > defaults
        # =====================================================================
        # Ensure DB connectors have the required driver deps (fail-closed, deterministic).
        python_deps = self._inject_database_driver_dependencies(connector_name, category, python_deps)
        # Normalize/sanitize dependencies after all injections (keeps requirements buildable).
        python_deps = normalize_python_dependencies(
            connector_name=connector_name,
            category=getattr(category, "value", str(category)),
            deps=python_deps,
        )
        operation_names = [op.name for op in operations]
        
        try:
            inferred = infer_capabilities(
                connector_name=connector_name,
                category=category.value,
                operations=operation_names,
                documentation=documentation,
                doc_source=doc_source,
                capability_signals=capability_signals,
            )
            
            self.log(
                f"Capability inference for {connector_name}: "
                f"source={inferred.supports_source}, dest={inferred.supports_destination}, "
                f"cdc={inferred.supports_cdc} (confidence={inferred.confidence}, source={inferred.source})"
            )
            
            supports_source = inferred.supports_source
            supports_destination = inferred.supports_destination
            supports_cdc = inferred.supports_cdc
            
            # Store inference metadata for later (will be added to metadata.json)
            capability_inference_metadata = inferred.to_dict()
            
        except Exception as e:
            self.log(f"Capability inference failed, using LLM values: {e}", "warning")
            # Fall back to LLM-provided values or defaults
            supports_source = raw.get('supports_source', True)
            supports_destination = raw.get('supports_destination', False)
            supports_cdc = raw.get('supports_cdc', False)
            capability_inference_metadata = {}

        # =====================================================================
        # API/SAAS WRITE CAPABILITY DETECTION (fail-closed)
        # =====================================================================
        # For API/SaaS connectors, use the deterministic write detector + policy
        # overrides to accurately determine destination capability.
        #
        # This replaces the generic documentation-based inference with a more
        # precise endpoint analysis approach.
        # =====================================================================
        write_detector_metadata = None
        
        if category == ConnectorCategory.API_SAAS:
            try:
                # Prefer real discovered endpoints from mock_profile (highest signal)
                api_endpoints = []
                # If a direct OpenAPI spec was augmented earlier, those endpoints
                # are authoritative for write detection — the spec literally
                # declares which verbs each path supports. Bypass the
                # mock_profile/resource fallbacks for that case, since
                # ResourceSynthesizer can over-filter parameterized paths like
                # /pet/{petId} (which has DELETE) and leave write_detector with
                # only action-tail GET endpoints.
                doc_eps_raw = (research_data or {}).get("doc_api_endpoints") or []
                if doc_eps_raw:
                    for ep in doc_eps_raw:
                        if not isinstance(ep, dict):
                            continue
                        path = (ep.get("path") or "").strip()
                        method = (ep.get("method") or "").strip().upper()
                        if not path or not method:
                            continue
                        api_endpoints.append(
                            ApiEndpoint(
                                path=path,
                                method=method,
                                description=str(ep.get("description") or ""),
                            )
                        )
                elif mock_profile and getattr(mock_profile, "endpoints", None):
                    for ep in mock_profile.endpoints:
                        for m in getattr(ep, "methods", []) or []:
                            api_endpoints.append(
                                ApiEndpoint(
                                    path=getattr(ep, "path", ""),
                                    method=getattr(m, "value", None) or str(m),
                                    description=getattr(ep, "description", "") or "",
                                )
                            )
                else:
                    # Fallback: derive endpoints from ResourceConfig capabilities
                    for resource in resources:
                        endpoint_path = getattr(resource, "endpoint", None) or f"/{getattr(resource, 'name', 'resource')}"

                        # read-ish endpoints (not used for write detection, but ok to include)
                        if getattr(resource, "supports_list", False) or getattr(resource, "supports_get", False):
                            api_endpoints.append(
                                ApiEndpoint(
                                    path=endpoint_path,
                                    method="GET",
                                    description=f"Read {resource.name}",
                                )
                            )

                        if getattr(resource, "supports_create", False):
                            api_endpoints.append(
                                ApiEndpoint(
                                    path=endpoint_path,
                                    method="POST",
                                    description=f"Create {resource.name}",
                                )
                            )

                        if getattr(resource, "supports_update", False):
                            api_endpoints.append(
                                ApiEndpoint(
                                    path=endpoint_path,
                                    method="PUT",
                                    description=f"Update {resource.name}",
                                )
                            )

                        if getattr(resource, "supports_delete", False):
                            api_endpoints.append(
                                ApiEndpoint(
                                    path=endpoint_path,
                                    method="DELETE",
                                    description=f"Delete {resource.name}",
                                )
                            )
                
                # Run write capability detector
                detector = WriteCapabilityDetector()
                detector_result = detector.detect_write_capability(
                    connector_name=connector_name,
                    endpoints=api_endpoints,
                    documentation=documentation or "",
                    resources=[r.dict() if hasattr(r, 'dict') else r for r in resources],
                )
                
                # Apply policy overrides
                policy_loader = WritePolicyLoader()
                final_result = policy_loader.apply_overrides(
                    connector_name=connector_name,
                    detector_result=detector_result,
                )
                
                # Log expired overrides (warn only)
                policy_loader.log_expired_overrides()
                
                # Override supports_destination with detector result
                supports_destination = final_result.supports_destination
                
                # Store write detector metadata
                write_detector_metadata = final_result.to_dict()
                
                self.log(
                    f"Write capability detection for {connector_name}: "
                    f"supports_destination={supports_destination} "
                    f"(confidence={final_result.confidence:.2f}, decision={final_result.decision})"
                )
                
                # Force CDC off for API/SaaS (APIs don't support CDC)
                if supports_cdc:
                    self.log(
                        f"Forcing supports_cdc=False for API/SaaS connector '{connector_name}'",
                        "info"
                    )
                    supports_cdc = False
                
            except Exception as e:
                self.log(
                    f"Write capability detection failed for {connector_name}, "
                    f"defaulting to supports_destination=False: {e}",
                    "warning"
                )
                supports_destination = False
                supports_cdc = False

        # ---------------------------------------------------------------------
        # OPERATION-CAPABILITY CONSISTENCY ENFORCEMENT
        # ---------------------------------------------------------------------
        # Ensure operations list matches advertised capabilities:
        # - If supports_destination=True, must have import_data operation
        # - If supports_destination=False, must NOT have import_data operation
        # - If supports_source=False, must NOT have export operation
        # ---------------------------------------------------------------------
        operation_names_set = set(operation_names)
        
        if supports_destination and "import_data" not in operation_names_set:
            self.log(
                f"Adding import_data operation for destination-capable connector {connector_name}",
                "info"
            )
            # Add import_data operation
            operations.append(OperationConfig(
                name="import_data",
                type=OperationType.DESTINATION,
                description="Import data to the destination",
                parameters=[
                    ParameterDefinition(
                        name="object",
                        type=ParameterType.STRING,
                        required=False,
                        description="Target object/table name"
                    ),
                    ParameterDefinition(
                        name="data",
                        type=ParameterType.ARRAY,
                        required=False,
                        description="Data records to import"
                    ),
                ],
            ))
        
        elif not supports_destination and "import_data" in operation_names_set:
            self.log(
                f"Removing import_data operation for non-destination connector {connector_name}",
                "warning"
            )
            operations = [op for op in operations if op.name != "import_data"]
        
        if not supports_source and "export" in operation_names_set:
            self.log(
                f"Removing export operation for non-source connector {connector_name}",
                "warning"
            )
            operations = [op for op in operations if op.name != "export"]

        # ---------------------------------------------------------------------
        # CDC CAPABILITY GATING (fail-closed)
        #
        # We only advertise CDC when the generated connector can actually
        # participate in CDC pipelines without additional manual edits.
        #
        # For data warehouses: CDC as a destination requires upsert + delete ops
        # (so the runtime can apply Debezium-style mutations).
        # ---------------------------------------------------------------------
        if category == ConnectorCategory.DATA_WAREHOUSE and supports_cdc:
            has_upsert = "upsert_data" in operation_names or "upsert" in operation_names
            has_delete = "delete_data" in operation_names or "delete" in operation_names
            if not (supports_destination and has_upsert and has_delete):
                self.log(
                    f"CDC capability gated off for data_warehouse '{connector_name}': "
                    f"missing destination upsert/delete operations",
                    "warning",
                )
                supports_cdc = False
        
        # Calculate quality tier (if we have synthesis/actions results)
        quality_tier_str = None
        quality_score_val = None
        authoritativeness_score_val = None
        curated_actions_list = None
        
        if synthesis_result or actions_result:
            try:
                # Import quality calculator in both package and local/dev modes
                try:
                    from src.agents.tool_generator.schemas.quality import ConnectorQualityTierCalculator
                except Exception:
                    from schemas.quality import ConnectorQualityTierCalculator
                
                calculator = ConnectorQualityTierCalculator()
                
                auth_score = synthesis_result.authoritativeness.score if synthesis_result else 0.5
                resource_count = len(resources)
                has_actions = bool(actions_result and actions_result.actions)
                qa_passed = True  # Assume QA will run later; for now always True
                
                quality = calculator.calculate(
                    authoritativeness_score=auth_score,
                    resource_count=resource_count,
                    has_actions=has_actions,
                    qa_passed=qa_passed,
                )
                
                quality_tier_str = quality.tier.value
                quality_score_val = quality.score
                authoritativeness_score_val = quality.authoritativeness_score
                
                if actions_result:
                    curated_actions_list = actions_result.actions
                
                self.log(f"Quality tier: {quality_tier_str} (score={quality_score_val:.1f})", level="info")
                for reason in quality.reasons:
                    self.log(f"  {reason}", level="debug")
                    
            except Exception as e:
                self.log(f"Failed to calculate quality tier: {e}", level="warning")
        
        # Create spec with inferred capabilities
        spec = ConnectorSpec(
            name=connector_name,
            display_name=raw.get('display_name', raw.get('name', 'Unknown Connector')),
            version=raw.get('version', '1.0.0'),
            description=raw.get('description', ''),
            category=category,
            supports_source=supports_source,
            supports_destination=supports_destination,
            supports_cdc=supports_cdc,
            api_category_hint=api_category_hint,
            base_url=base_url,
            auth=auth_config,
            config_fields=config_fields,
            operations=operations,
            resources=resources,
            max_batch_size=raw.get('max_batch_size', 10000),
            supported_formats=supported_formats,  # Category-scoped formats
            python_dependencies=python_deps,
            quality_tier=quality_tier_str,
            quality_score=quality_score_val,
            authoritativeness_score=authoritativeness_score_val,
            curated_actions=curated_actions_list,
        )
        
        # Add supported_compressions to spec metadata (if not already a field)
        # This will be used by metadata template to populate capabilities
        spec._supported_compressions = supported_compressions
        
        # Persist capability inference metadata for debugging and auditing
        spec._capability_inference = capability_inference_metadata
        
        # Persist write detector metadata (for API/SaaS connectors)
        if write_detector_metadata:
            spec._write_detector = write_detector_metadata
        
        return spec
    
    def _get_default_operations(self, category: ConnectorCategory) -> List[OperationConfig]:
        """Get default operations for a category"""
        if category == ConnectorCategory.RELATIONAL_DB:
            return create_database_operations()
        elif category == ConnectorCategory.DOCUMENT_DB:
            return create_database_operations()
        elif category == ConnectorCategory.CLOUD_STORAGE:
            return create_storage_operations()
        else:
            return create_api_operations()
    
    def _get_default_dependencies(self, category: ConnectorCategory) -> List[str]:
        """Get default Python dependencies for a category"""
        # Keep this list minimal. The base connector runtime already ships
        # FastAPI/uvicorn/pydantic via templates. We only add *connector-specific*
        # deps here (drivers, SDKs, etc).
        deps: List[str] = []

        if category == ConnectorCategory.DOCUMENT_DB:
            # Most common doc DB driver (Mongo). More may be injected later via
            # _inject_database_driver_dependencies().
            deps.append("pymongo>=4.0.0")
        elif category == ConnectorCategory.CLOUD_STORAGE:
            deps.append("boto3>=1.26.0")

        return deps

    def _inject_database_driver_dependencies(
        self,
        connector_name: str,
        category: ConnectorCategory,
        python_deps: List[str],
    ) -> List[str]:
        """
        Ensure generated DB connectors include the correct pip drivers.

        Without this, the generated DB template will fail at runtime because it
        dynamically imports modules like `mysql.connector` / `psycopg2` / `redis`.
        """
        name = (connector_name or "").strip().lower().replace("-", "_")
        deps = set(python_deps or [])

        # Relational / SQL-ish
        if category in (ConnectorCategory.RELATIONAL_DB, ConnectorCategory.DATA_WAREHOUSE):
            if "mysql" in name or "mariadb" in name:
                deps.add("PyMySQL==1.1.3")
                deps.add("cryptography>=41.0.0")  # PyMySQL: MySQL 8 caching_sha2_password auth
            if "postgres" in name or "postgresql" in name or "cockroach" in name:
                # Prefer psycopg2-binary for Docker builds (psycopg2 often requires build tooling).
                # If the LLM suggested "psycopg2", drop it to avoid pip build failures.
                for d in list(deps):
                    low = (d or "").strip().lower()
                    if low.startswith("psycopg2") and "binary" not in low:
                        deps.discard(d)
                deps.add("psycopg2-binary>=2.9.0")
            if "oracle" in name:
                deps.add("oracledb>=1.2.0")
            if "sqlserver" in name or "mssql" in name:
                # Note: requires system ODBC driver in the runtime image.
                deps.add("pyodbc>=5.0.0")

        # Document / key-value / wide-column
        if category == ConnectorCategory.DOCUMENT_DB:
            if "mongo" in name or "mongodb" in name:
                deps.add("pymongo>=4.0.0")
            if "redis" in name:
                deps.add("redis>=5.0.0")
            if "elastic" in name or "elasticsearch" in name:
                deps.add("elasticsearch>=8.0.0")
        if category == ConnectorCategory.WIDE_COLUMN_DB:
            if "cassandra" in name:
                deps.add("cassandra-driver>=3.29.0")

        return sorted(deps)

    # =========================================================================
    # PAGINATION INFERENCE (deterministic + validated)
    # =========================================================================

    def _apply_pagination_inference(
        self,
        resources: List[ResourceConfig],
        *,
        research_data: Optional[Dict[str, Any]] = None,
        mock_profile: Optional[MockProfile] = None,
    ) -> List[ResourceConfig]:
        allowed = {"offset", "page", "cursor", "link"}
        doc_eps = (research_data or {}).get("doc_api_endpoints") or []

        for r in resources:
            current = (getattr(r, "pagination_type", None) or "offset").lower()
            if current not in allowed:
                current = ""

            inferred_type = (
                current
                or self._infer_pagination_type_from_docs(r, doc_eps)
                or self._infer_pagination_type_from_mock(r, mock_profile)
                or "offset"
            )
            if inferred_type not in allowed:
                inferred_type = "offset"

            r.pagination_type = inferred_type

            pag_param, lim_param = self._infer_pagination_params(r, doc_eps, mock_profile)

            if pag_param:
                r.pagination_param = pag_param
            else:
                # Ensure defaults for the strategy
                r.pagination_param = {
                    "offset": "offset",
                    "page": "page",
                    "cursor": "cursor",
                    # Link-header pagination often still uses page/per_page in practice;
                    # keep existing default unless absent.
                    "link": getattr(r, "pagination_param", None) or "page",
                }.get(inferred_type, "offset")

            if lim_param:
                r.limit_param = lim_param
            else:
                r.limit_param = getattr(r, "limit_param", None) or "limit"

            try:
                r.max_page_size = int(getattr(r, "max_page_size", 100) or 100)
            except Exception:
                r.max_page_size = 100

        return resources

    def _infer_pagination_type_from_docs(self, resource: ResourceConfig, doc_eps: List[Dict[str, Any]]) -> Optional[str]:
        if not doc_eps:
            return None
        endpoint = (getattr(resource, "endpoint", "") or "").rstrip("/")

        for ep in doc_eps:
            if not isinstance(ep, dict):
                continue
            path = (ep.get("path") or "").rstrip("/")
            method = (ep.get("method") or "").upper()
            if method and method != "GET":
                continue
            if path != endpoint:
                continue

            desc = (ep.get("description") or "").lower()
            params = ep.get("parameters") or []
            names = set()
            if isinstance(params, list):
                for p in params:
                    if isinstance(p, dict) and p.get("name"):
                        names.add(str(p["name"]))

            # GitHub-style Link header pagination
            if "link header" in desc or 'rel="next"' in desc or ("pagination" in desc and "link" in desc):
                return "link"

            # Cursor markers
            for c in ["starting_after", "ending_before", "cursor", "after", "before", "page_info"]:
                if c in names or c in desc:
                    return "cursor"

            if "page" in names:
                return "page"
            if "offset" in names:
                return "offset"

        return None

    def _infer_pagination_type_from_mock(self, resource: ResourceConfig, mock_profile: Optional[MockProfile]) -> Optional[str]:
        if not mock_profile or not getattr(mock_profile, "endpoints", None):
            return None
        endpoint = (getattr(resource, "endpoint", "") or "").rstrip("/")
        for ep in mock_profile.endpoints:
            path = (getattr(ep, "path", "") or "").rstrip("/")
            if path != endpoint:
                continue
            resp = getattr(ep, "response", None)
            headers = getattr(resp, "headers", None) if resp else None
            if isinstance(headers, dict) and ("Link" in headers or "link" in headers):
                return "link"
            matcher = getattr(ep, "matcher", None)
            q = getattr(matcher, "query_params", None) if matcher else None
            if isinstance(q, dict):
                keys = set(q.keys())
                if "page" in keys:
                    return "page"
                if "offset" in keys:
                    return "offset"
                if "cursor" in keys or "after" in keys or "starting_after" in keys:
                    return "cursor"
        return None

    def _infer_pagination_params(
        self,
        resource: ResourceConfig,
        doc_eps: List[Dict[str, Any]],
        mock_profile: Optional[MockProfile],
    ) -> Tuple[Optional[str], Optional[str]]:
        endpoint = (getattr(resource, "endpoint", "") or "").rstrip("/")
        names = set()

        for ep in doc_eps or []:
            if not isinstance(ep, dict):
                continue
            path = (ep.get("path") or "").rstrip("/")
            method = (ep.get("method") or "").upper()
            if method and method != "GET":
                continue
            if path != endpoint:
                continue
            params = ep.get("parameters") or []
            if isinstance(params, list):
                for p in params:
                    if isinstance(p, dict) and p.get("name"):
                        names.add(str(p["name"]))

        if not names and mock_profile and getattr(mock_profile, "endpoints", None):
            for ep in mock_profile.endpoints:
                if (getattr(ep, "path", "") or "").rstrip("/") != endpoint:
                    continue
                matcher = getattr(ep, "matcher", None)
                q = getattr(matcher, "query_params", None) if matcher else None
                if isinstance(q, dict):
                    names = set(q.keys())
                    break

        pag = None
        lim = None

        if resource.pagination_type == "offset" and "offset" in names:
            pag = "offset"
        if resource.pagination_type == "page" and "page" in names:
            pag = "page"
        if resource.pagination_type == "cursor":
            for c in ["starting_after", "after", "cursor", "page_info"]:
                if c in names:
                    pag = c
                    break

        for candidate in ["limit", "per_page", "page_size", "count"]:
            if candidate in names:
                lim = candidate
                break

        return pag, lim
    
    # =========================================================================
    # CONVENIENCE METHODS
    # =========================================================================
    
    # =========================================================================
    # RETRY CONTEXT BUILDING
    # =========================================================================
    
    def _build_retry_context(self, qa_feedback: Dict[str, Any]) -> str:
        """
        Build enriched retry context from QA feedback for Architect retries.
        
        Includes:
        - Natural language summary (if available)
        - Structured hints with failure taxonomy and recommended changes
        - Soft instruction to change hypothesis or justify
        """
        try:
            from src.utils.masking import scrub_error_for_llm
        except ImportError:
            from utils.masking import scrub_error_for_llm

        parts = ["\n\n" + "=" * 60]
        parts.append("PREVIOUS QA VALIDATION FAILED - FIX THESE ISSUES")
        parts.append("=" * 60)
        
        # 1. Natural language summary (highest priority for LLM understanding)
        nl_summary = scrub_error_for_llm(qa_feedback.get("natural_language_summary", ""))
        if nl_summary and nl_summary.strip():
            parts.append("\n### What went wrong:")
            parts.append(nl_summary.strip())
        
        # 2. Basic error info
        error_code = str(qa_feedback.get("error_code") or "")
        error_msg = scrub_error_for_llm(str(qa_feedback.get("error_message") or ""), max_len=500)
        if error_code or error_msg:
            parts.append(f"\n### Error details:")
            if error_code:
                parts.append(f"- Error code: {error_code}")
            if error_msg:
                parts.append(f"- Error message: {error_msg}")
        
        # 3. Structured feedback with recommended changes
        structured = qa_feedback.get("structured_feedback") or {}
        failure_type = structured.get("type", "unknown")
        recommended_changes = structured.get("recommended_spec_changes") or []
        
        if failure_type and failure_type != "unknown":
            parts.append(f"\n### Failure type: {failure_type}")
        
        if recommended_changes:
            parts.append("\n### RECOMMENDED SPEC CHANGES (apply these):")
            for i, change in enumerate(recommended_changes[:5], 1):  # Limit to top 5
                path = change.get("path", "")
                action = change.get("action", "set")
                value = change.get("value", "")
                reason = change.get("reason", "")
                
                if action == "set":
                    parts.append(f"  {i}. Set `{path}` = \"{value}\"")
                elif action == "append":
                    parts.append(f"  {i}. Add to `{path}`: \"{value}\"")
                elif action == "remove":
                    parts.append(f"  {i}. Remove from `{path}`: \"{value}\"")
                else:
                    parts.append(f"  {i}. {action.capitalize()} `{path}`: \"{value}\"")
                
                if reason:
                    parts.append(f"      Reason: {reason}")
        
        # 4. Evidence (optional, for debugging)
        evidence = structured.get("evidence") or {}
        if evidence and isinstance(evidence, dict):
            # Only include key evidence items, not full dumps
            evidence_summary = []
            if "expected" in evidence:
                evidence_summary.append(f"Expected: {scrub_error_for_llm(json.dumps(evidence['expected'], default=str), max_len=200)}")
            if "sent_headers" in evidence:
                evidence_summary.append(f"Sent headers: {scrub_error_for_llm(str(evidence['sent_headers']))}")
            if "missing_module" in evidence:
                evidence_summary.append(f"Missing module: {scrub_error_for_llm(str(evidence['missing_module']))}")
            
            if evidence_summary:
                parts.append("\n### Evidence:")
                for e in evidence_summary[:3]:
                    parts.append(f"  - {e}")
        
        # 5. Legacy suggestions (for backward compatibility)
        suggestions = qa_feedback.get("suggestions") or []
        if suggestions and isinstance(suggestions, list):
            filtered_sugg = [str(s) for s in suggestions if str(s).strip()][:3]
            if filtered_sugg:
                parts.append("\n### Additional suggestions:")
                for s in filtered_sugg:
                    parts.append(f"  - {s}")
        
        # 6. Soft instruction to change hypothesis
        parts.append("\n" + "-" * 60)
        parts.append("IMPORTANT: You MUST apply at least one of the recommended changes above.")
        parts.append("If you believe the current spec is correct despite the QA failure,")
        parts.append("explain why in your reasoning before outputting the JSON.")
        parts.append("-" * 60 + "\n")
        
        # 7. Retry metadata if present
        retry_meta = qa_feedback.get("retry_meta") or {}
        if retry_meta.get("stagnation_detected"):
            repeat_count = retry_meta.get("repeated_count", 0)
            parts.append(f"\n⚠️ STAGNATION WARNING: You have generated the same spec {repeat_count} time(s).")
            parts.append("You MUST change something in auth, config_fields, or resources to make progress.\n")
        
        return "\n".join(parts)
    
    # =========================================================================
    # CONTEXT7 RESOURCE ALIGNMENT (deterministic, fail-closed)
    # =========================================================================

    def _align_and_filter_resources_to_docs(
        self,
        resources: List[ResourceConfig],
        doc_eps: List[Dict[str, Any]],
    ) -> List[ResourceConfig]:
        """
        Ensure generated ResourceConfig endpoints do not contradict Context7 structured endpoints.

        Strategy:
        - Build a set of documented GET endpoints.
        - For each resource:
          - Normalize endpoint formatting.
          - If endpoint is not documented, attempt to map to a best matching documented GET endpoint.
          - If endpoint is documented but does not support GET, drop it (resources are list/get oriented).
        """
        def norm(p: str) -> str:
            p = (p or "").strip()
            if not p:
                return ""
            if "://" in p:
                try:
                    p = p.split("://", 1)[1]
                    p = p.split("/", 1)[1] if "/" in p else ""
                    p = "/" + p
                except Exception:
                    pass
            # Strip query string / fragment and convert doc-style placeholders
            # e.g. "/foo/[id]?bar=baz" -> "/foo/{id}"
            try:
                p = p.split("?", 1)[0].split("#", 1)[0]
                p = re.sub(r"\\[([A-Za-z0-9_]+)\\]", r"{\\1}", p)
            except Exception:
                pass
            if not p.startswith("/"):
                p = "/" + p
            if len(p) > 1 and p.endswith("/"):
                p = p[:-1]
            return p

        # Treat common "action suffix" endpoints as documenting the collection path.
        # Example: "/persons/getAll" and "/persons/search" both imply the collection "/persons".
        # This prevents the aligner from reintroducing action-named "tables" like "getall/search".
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

        def is_action_segment(seg: str) -> bool:
            s = (seg or "").strip().lower()
            if not s:
                return False
            if s in action_suffixes:
                return True
            return bool(action_prefix_re.match(s))

        def strip_action_suffix(path: str) -> str:
            p = norm(path)
            if not p or p == "/":
                return p
            segs = [s for s in p.split("/") if s]
            if len(segs) < 2:
                return p
            last = (segs[-1] or "").strip().lower()
            if not is_action_segment(last):
                return p
            # Drop the action suffix, keep everything else (including version segments)
            return "/" + "/".join(segs[:-1])

        def strip_trailing_id(path: str) -> str:
            """Collapse `/pet/{petId}` → `/pet`. OpenAPI specs commonly put the
            item-fetch GET on the parameterized path and never declare GET on
            the bare collection; without this collapse the aligner drops the
            collection resource because doc_methods has no GET for `/pet`."""
            p = norm(path)
            if not p or p == "/":
                return p
            segs = [s for s in p.split("/") if s]
            if not segs:
                return p
            last = segs[-1].strip()
            if last.startswith("{") and last.endswith("}"):
                segs = segs[:-1]
            return "/" + "/".join(segs) if segs else p

        # Build doc maps
        doc_methods: Dict[str, set] = {}
        doc_get_paths: List[str] = []
        for ep in doc_eps or []:
            if not isinstance(ep, dict):
                continue
            # Normalize doc endpoints to collection paths when they end with action suffixes
            # OR with a trailing {param} segment (item-fetch endpoint).
            raw_path = str(ep.get("path") or "")
            path = strip_action_suffix(raw_path)
            path = strip_trailing_id(path)
            method = str(ep.get("method") or "").upper()
            if not path or not method:
                continue
            doc_methods.setdefault(path, set()).add(method)
        for p, ms in doc_methods.items():
            if "GET" in ms:
                doc_get_paths.append(p)

        def score_candidate(resource_name: str, candidate_path: str) -> Tuple[int, int]:
            """
            Return (score, penalty) where higher score wins, lower penalty wins on ties.
            """
            tokens = [t for t in (resource_name or "").lower().replace("-", "_").split("_") if t]
            segs = [s for s in candidate_path.lower().split("/") if s]

            score = 0
            for t in tokens:
                if t in segs:
                    score += 2
                if candidate_path.lower().endswith("/" + t):
                    score += 4

            # Prefer endpoints that are "collection/list" style (don't end in a path-param placeholder)
            penalty = 0
            if segs and segs[-1].startswith("{") and segs[-1].endswith("}"):
                penalty += 2
            # Prefer shorter, simpler endpoints on ties
            penalty += max(0, len(segs) - 6)
            return score, penalty

        def tokenize(name: str) -> List[str]:
            return [t for t in (name or "").lower().replace("-", "_").split("_") if t]

        aligned: List[ResourceConfig] = []
        for r in resources or []:
            if not r or not getattr(r, "endpoint", None):
                continue
            r.endpoint = norm(str(r.endpoint))

            # If docs show no GET for this endpoint, drop from resources (non-resource endpoint).
            ms = doc_methods.get(r.endpoint)
            if ms is not None and "GET" not in ms:
                continue

            # If endpoint not documented, attempt mapping to documented GET endpoint.
            if ms is None:
                best_path = None
                best = (-1, 10**9)
                for cand in doc_get_paths:
                    s, pen = score_candidate(getattr(r, "name", ""), cand)
                    if s <= 0:
                        continue
                    if (s, -pen) > (best[0], -best[1]):
                        best = (s, pen)
                        best_path = cand
                if best_path:
                    r.endpoint = best_path

            # Generic safety: drop endpoints that require path params for listing.
            # These endpoints often need an upstream parent ID and will fail in our default export flow.
            if "{" in (r.endpoint or "") and getattr(r, "supports_list", True):
                continue

            # Generic safety: drop "composite" resource names unless the chosen endpoint matches
            # MOST of the name tokens. This prevents mismatches like deals_activities -> /organizations/deals.
            toks = tokenize(getattr(r, "name", ""))
            if len(toks) >= 2:
                segs = [s for s in (r.endpoint or "").lower().split("/") if s and not (s.startswith("{") and s.endswith("}"))]
                covered = sum(1 for t in toks if t in segs)
                # Require strong coverage for composite names (>=2 tokens or >=70%).
                if covered < min(2, len(toks)) and (covered / max(1, len(toks))) < 0.7:
                    continue

            # Generic safety: drop suspicious nested collection endpoints like "/organizations/deals"
            # (plural/plural) that frequently require a parent ID ("/organizations/{id}/deals").
            # If we keep these, exports commonly fail with 404/400 at runtime.
            segs2 = [s for s in (r.endpoint or "").split("/") if s]
            if "{" not in (r.endpoint or "") and len(segs2) == 2:
                if segs2[0].endswith("s") and segs2[1].endswith("s"):
                    continue

            aligned.append(r)

        # Always merge in a safe, documented collection endpoint set as fallbacks.
        # This helps when the LLM misses obvious top-level resources (e.g., "/deals") but docs include them.
        if doc_get_paths:
            seen_names = {getattr(r, "name", None) for r in aligned}
            seen_endpoints = {getattr(r, "endpoint", None) for r in aligned}
            for p in doc_get_paths:
                if "{" in p:
                    continue
                segs = [s for s in p.split("/") if s]
                if not segs:
                    continue
                # Prefer entity segment as the name (avoid action-suffix names like "search/getall")
                seg_last = segs[-1]
                seg_prev = segs[-2] if len(segs) >= 2 else ""
                if is_action_segment(seg_last):
                    name = seg_prev.replace("-", "_") if seg_prev else seg_last.replace("-", "_")
                else:
                    name = seg_last.replace("-", "_")
                if name in seen_names and len(segs) >= 2:
                    name = f"{segs[-2].replace('-', '_')}_{name}"
                if name in seen_names or p in seen_endpoints:
                    continue
                # Apply the same nested plural/plural filter
                if len(segs) == 2 and segs[0].endswith("s") and segs[1].endswith("s"):
                    continue
                aligned.append(
                    ResourceConfig(
                        name=name,
                        endpoint=p,
                        id_field="id",
                        supports_list=True,
                        supports_get=False,
                        supports_create=False,
                        supports_update=False,
                        supports_delete=False,
                        pagination_type="offset",
                    )
                )
                seen_names.add(name)
                seen_endpoints.add(p)
                if len(aligned) >= 25:
                    break

        return aligned
