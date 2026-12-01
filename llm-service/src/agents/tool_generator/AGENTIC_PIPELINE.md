# Pure Agentic MCP Connector Transformation

## Overview

This document describes the Pure Agentic Pipeline for generating MCP connectors. The system moves from direct LLM code generation to a structured **Spec-First** approach using Pydantic schemas, Jinja2 templates, and a simulated "Digital Twin" mock server for verification.

## Architecture

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                        AGENTIC CONNECTOR GENERATION                          │
├─────────────────────────────────────────────────────────────────────────────┤
│                                                                              │
│   User Request                                                               │
│        │                                                                     │
│        ▼                                                                     │
│   ┌────────────┐      ┌────────────┐      ┌────────────┐                    │
│   │ Researcher │ ───▶ │  Architect │ ───▶ │  Builder   │                    │
│   │   Agent    │      │   Agent    │      │  (Jinja2)  │                    │
│   └────────────┘      └────────────┘      └────────────┘                    │
│        │                    │                   │                            │
│   MockProfile         ConnectorSpec        Generated Code                    │
│        │                    │                   │                            │
│        ▼                    ▼                   ▼                            │
│   ┌────────────┐      ┌────────────┐      ┌────────────┐                    │
│   │   Digital  │ ◀──▶ │  QA Agent  │      │ Deployment │                    │
│   │    Twin    │      │ (Validate) │      │  Service   │                    │
│   └────────────┘      └────────────┘      └────────────┘                    │
│                                                                              │
│   Generated connectors are discovered by the main services (API Gateway +   │
│   Orchestrator) directly from `metadata.json` — there is no separate         │
│   registry-sync or pipeline-validator stage in tool-generator.               │
│                                                                              │
└─────────────────────────────────────────────────────────────────────────────┘
```

## Two generation paths (read this first)

There are **two** code paths behind `POST /v1/generate`. Knowing which one runs
prevents the most common confusion in this codebase:

| Condition | Path | Entry point |
|---|---|---|
| `session_id` present (discover→confirm→generate flow) | **CURRENT / recommended** | `agents/session_fast_path.py` → `architect_rest.build_rest_spec()` / `architect_graphql.build_graphql_spec()` (deterministic spec builders) |
| no `session_id` (legacy single-submit) | **LEGACY** | `agents/orchestrator.py` → `agents/architect.py` (LLM monolith) |

Routing lives in `agents/integration.py` (`if request.session_id:` →
`_try_session_fast_path()`; else `AgentOrchestrator().execute()`). New work
should target the session/architect_rest/architect_graphql path; `architect.py`
remains only because the no-session route is not yet migrated off it.

## Phases

### Phase 1: The Constitution (Schemas & Templates)

**Purpose:** Define strict contracts to eliminate syntax errors and structural bugs.

**Components:**

| Component | Path | Description |
|-----------|------|-------------|
| `spec.py` | `schemas/` | ConnectorSpec, AuthConfig, OperationConfig |
| `mock.py` | `schemas/` | MockProfile, MockEndpoint, ChaosConfig |
| `versioning.py` | `schemas/` | SPEC_VERSION and migration logic |
| `connector.py.j2` | `templates/` | Jinja2 template for connector code |
| `metadata.json.j2` | `templates/` | Metadata template |
| `Dockerfile.j2` | `templates/` | Docker template |

### Phase 2: The Simulation Engine (Digital Twin)

**Purpose:** Enable valid verification without hitting live external APIs.

**Components:**

| Component | Path | Description |
|-----------|------|-------------|
| `server.py` | `mock_server/` | FastAPI-based mock server |
| `ChaosConfig` | `schemas/mock.py` | Error/latency injection settings |

### Phase 3: The Agent Swarm

**Purpose:** Specialized agents for the pipeline.

**Agents:**

| Agent | Path | Responsibility |
|-------|------|----------------|
| `ResearcherAgent` | `agents/researcher.py` | API docs → MockProfile |
| `ArchitectAgent` | `agents/architect.py` | MockProfile → ConnectorSpec |
| `QAAgent` | `agents/qa.py` | Validation loop with chaos mode |
| `AgentOrchestrator` | `agents/orchestrator.py` | Coordinates pipeline |

### Phase 4: Integration & Deployment

**Purpose:** Generate consumable artifacts for the ecosystem.

**Components:**

| Component | Path | Description |
|-----------|------|-------------|
| `DockerBuilder` | `deployment/docker_builder.py` | Build Docker images |
| `DeploymentService` | `deployment/service.py` | Full deployment pipeline |

Connector registration with the orchestrator is **not** a tool-generator step:
the main services discover connectors directly from `metadata.json` (see
*Integration with Existing Agents* below).

### Phase 5: Agentic Data Pipeline Strategy

Pre-launch, we removed the experimental `pipeline/*` integration layer to reduce
maintenance surface. End-to-end execution is validated through the main system
services (API Gateway + Orchestrator) and the connector runtime itself.

### Phase 6: Multi-Protocol + Discovery Flow (v3.1, May 2026)

A protocol-aware extension that turned the generator from REST-only into a
generic engine for any HTTP-based API. Adds GraphQL as a first-class protocol
and replaces the single-submit form with a discover→confirm→generate flow
that refuses to ship hallucinated connectors.

| Component | Purpose |
|-----------|---------|
| `schemas/contract.py` | `GenerationContract` with per-dimension `Fact{value, confidence, source, evidence}` model + critical-dim refusal logic |
| `agents/discoverer.py` | Coordinator that probes URL/HTML signals, runs introspection, applies vendor-registry pre-fill, asks targeted questions |
| `utils/protocol_detector.py` | Multi-signal scorer (URL paths, SDL keywords, query examples, live introspection probe) |
| `utils/graphql_introspection.py` | Full + minimal `__schema` queries with NON_NULL/LIST type-ref unwrapping |
| `utils/graphql_doc_parser.py` | HTML SDL/example extractor for when introspection is locked |
| `utils/vendor_registry.py` | 3-tier resolver: `config/vendor_apis.yaml` (curated) → `data/learned_apis.jsonl` (learned) → live discovery |
| `agents/architect_graphql.py` | `build_graphql_spec()`: contract → ConnectorSpec with auto-generated query templates + lazy-ops mode for >50 ops |
| `templates/connector_graphql.py.j2` | Sibling to `connector.py.j2`; emits `_execute_graphql` helper, registry-driven dispatcher, optional eager per-op methods |
| `mock_server/graphql_handler.py` | FastAPI mock with introspection synthesis, return-type-aware response shapes (Connection/list/mutation) |
| `validation/graphql_validator.py` | Pre-shipping spec validator with 14 stable rule codes (GQL000–GQL014) |
| `utils/discovery_telemetry.py` | OTEL spans tagging per-dimension `fact.<dim>.source` + `fact.<dim>.confidence` + elapsed_ms |

Generation is now a two-phase flow:

```
POST /v1/discover            ─→ open session, return GenerationContract
                                 with facts[] + open questions[]
                                 + can_generate flag

POST /v1/discover/{id}/confirm ─→ apply user answers, re-evaluate

POST /v1/generate              ─→ requires can_generate=true (refusal logic)
```

Critical dimensions (must reach confidence ≥0.6 before generation):
`protocol`, `base_url`, `auth_type`, `operations`. Below threshold ⇒
the API refuses with a `refusal_reason` listing exactly what's missing.

## API Endpoints (v1)

### Generation

```
POST /v1/generate          - Generate connector (legacy single-submit + V2 path)
POST /v1/validate          - Validate connector name (pre-generation)
GET  /v1/connectors        - List connectors (tool-generator view, for debugging)
GET  /v1/capabilities      - List available categories
```

### Discovery (Phase 6 — recommended for new integrations)

```
POST   /v1/discover                     - Open session, return contract+questions
GET    /v1/discover/{id}                - Read current contract state
POST   /v1/discover/{id}/confirm        - Apply user answers, re-evaluate
DELETE /v1/discover/{id}                - Drop session early

GET    /v1/vendors                      - List known vendors (Tier 1 + 2)
GET    /v1/vendors/{id}                 - Resolve a single vendor + its APIs
```

Sessions persist in Redis with a 30-min TTL. Concurrent generations of the
same vendor are isolated by opaque UUID `session_id`.

Note: pre-launch we intentionally removed unused deployment/pipeline HTTP endpoints
from tool-generator to reduce surface area. Connector deployment happens as part of
the generation flow (best-effort) and through the main system services.

## Usage Examples

### Generate a Connector

```python
from agents import AgentOrchestrator

orchestrator = AgentOrchestrator()
result = await orchestrator.execute(
    api_name="hubspot",
    description="HubSpot CRM API",
    docs_url="https://developers.hubspot.com/docs/api",
)

if result.success:
    print(f"Generated: {result.output.artifacts.spec.class_name}")
```

### Manual Spec Creation

```python
from schemas.spec import (
    ConnectorSpec, ConnectorCategory, AuthConfig, AuthType,
    create_api_operations
)
from generator.builder import ConnectorBuilder

spec = ConnectorSpec(
    name="my_api",
    display_name="My API",
    category=ConnectorCategory.API_SAAS,
    base_url="https://api.example.com/v1",
    auth=AuthConfig(type=AuthType.BEARER),
    operations=create_api_operations(),
)

builder = ConnectorBuilder()
result = builder.build(spec)
# result.code / .metadata / .requirements / .dockerfile hold the rendered files;
# DeploymentService (below) saves and deploys them.
```

### Deploy a Connector

```python
from deployment import DeploymentService, ConnectorArtifacts

service = DeploymentService()
result = await service.deploy(
    artifacts=ConnectorArtifacts(
        spec=spec,
        code=generated_code,
        metadata_json=metadata,
        requirements_txt=requirements,
        dockerfile=dockerfile,
    ),
    build_docker=True,
)
```

### Validate Pipeline Integration

The previous `pipeline/*` validation helpers were removed pre-launch.

## Integration with Existing Agents

### Intent Agent

The `DynamicConnectorRegistry` automatically discovers new connectors from:
1. MCP connectors directory (`metadata.json` files)
2. Tool Generator API
3. Existing connections

Generated connectors are visible after:
1. Files saved to `shared/mcp-connectors/`
2. Registry cache expires (5 minutes) or manual refresh

### Planner Agent

Connector discovery is performed via connector `metadata.json` in `shared/mcp-connectors/` and exposed through API Gateway.

### Backend-Orchestrator

The `server_manager.go` discovers connectors from `metadata.json` in connector directories.

## Configuration Files

### capability_rules.yaml

```yaml
categories:
  relational_db:
    source_operations: [export, query]
    destination_operations: [import_data]
    terminology:
      entity: table
      record: row
      
  api_saas:
    auth_patterns:
      - type: bearer
      - type: oauth2
    common_objects: [users, contacts]
```

## Best Practices

### 1. Use Spec-First Approach

Always define the `ConnectorSpec` before generating code. This ensures:
- Consistent structure
- Valid operations
- Proper authentication

### 2. Enable Chaos Testing

Use `ChaosConfig` in mock profiles to test robustness:

```python
chaos = ChaosConfig(
    enabled=True,
    latency_range_ms=(50, 200),
    error_rate=0.05,  # 5% random errors
)
```

### 3. Validate Before Deployment

Always run validation and smoke tests before deploying.

### 4. Sync Registries

After deployment, ensure the main services can see the new connector via API Gateway.

## Troubleshooting

### Connector Not Detected by Intent Agent

1. Check `metadata.json` exists and is valid
2. Verify `supports_source` / `supports_destination` flags
3. Trigger cache refresh or wait 5 minutes

### Planner Cannot Create Plans

1. Verify connector is in API Gateway `/api/v1/connectors` response
2. Ensure operations match expected patterns

### Operation Dispatch Fails

1. Verify method naming: `{connector_type}_{operation}`
2. Check `connector.py` has the method implemented
3. Validate JSON-RPC interface

## File Structure

```
llm-service/src/agents/tool_generator/
├── agents/                    # Agent Swarm (Phase 3)
│   ├── base.py               # Base agent class
│   ├── researcher.py         # API docs → MockProfile
│   ├── architect.py          # MockProfile → ConnectorSpec (LEGACY no-session path)
│   ├── architect_rest.py     # contract → ConnectorSpec (CURRENT REST path)
│   ├── architect_graphql.py  # contract → ConnectorSpec (CURRENT GraphQL path)
│   ├── session_fast_path.py  # session/discover → architect_rest|graphql
│   ├── discoverer.py         # discover→confirm contract coordinator (Phase 6)
│   ├── qa.py                 # Validation loop
│   ├── orchestrator.py       # Pipeline coordination (LEGACY no-session path)
│   └── integration.py        # HTTP endpoints + path routing
├── config/
│   └── capability_rules.yaml # Externalized policy
├── deployment/               # Phase 4
│   ├── docker_builder.py     # Docker image building
│   └── service.py            # Deployment orchestration
├── generator/
│   └── builder.py            # Jinja2 template rendering
├── mock_server/              # Phase 2
│   └── server.py             # Digital Twin mock server
├── schemas/                  # Phase 1
│   ├── spec.py               # ConnectorSpec
│   ├── mock.py               # MockProfile
│   └── versioning.py         # Spec versioning
├── templates/                # Phase 1
│   ├── connector.py.j2          # REST connector template
│   ├── connector_graphql.py.j2  # GraphQL connector template
│   ├── connector_database.py.j2 # DB connector template
│   ├── metadata.json.j2         # Metadata template
│   ├── requirements.txt.j2      # Requirements template
│   ├── Dockerfile.j2            # Docker template
└── tests/
    └── (trimmed pre-launch)
```

