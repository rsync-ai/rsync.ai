## Tool Generator — LLD

### Repo Location
- Code lives under: `llm-service/src/agents/tool_generator/`
- Service entrypoint: `llm-service/src/agents/tool_generator/service.py`

---

### API Gateway Integration Points (Go)
- `api-gateway/internal/handlers/connector_generator.go`
  - canonicalizes connector id (kebab-case)
  - blocks expensive regeneration when a **versioned** connector already exists (unless forced)
  - proxies to tool-generator `/v1/generate`
  - forwards `api_category_hint`
- `api-gateway/internal/handlers/category_detector.go`
  - deterministic category detection endpoint used by the UI
- `api-gateway/internal/handlers/tools.go`
  - reads `metadata.json` and surfaces `quality_tier` + `qa_metadata` to clients

---

### Tool Generator Internal Pipeline (Python)

### Entry HTTP module
- `llm-service/src/agents/tool_generator/service.py`
  - FastAPI app + telemetry instrumentation
  - mounts `agents/integration.py` router under `/v1/*`

### Route layer
- `llm-service/src/agents/tool_generator/agents/integration.py`
  - `POST /v1/generate`:
    - validates internal-only connectors policy
    - resolves output directory to `shared/mcp-connectors/<canonical_id>/`
    - calls `AgentOrchestrator.execute(...)`

### Orchestration
- `llm-service/src/agents/tool_generator/agents/orchestrator.py`
  - pipeline stages:
    1) `DocResearcherAgent` (Context7 + caching)
    2) `ResearcherAgent` → `MockProfile`
    3) `ArchitectAgent` → `ConnectorSpec`
    4) `ConnectorBuilder` → code + artifacts
    5) `QAAgent` → mock-based validation
  - bounded retries (max iterations)
  - finalization writes tier + QA metadata into the connector metadata

### Documentation research + caching
- `llm-service/src/agents/tool_generator/agents/doc_researcher.py`
  - Context7 MCP calls (`/resolve`, `/query`)
  - Redis TTL cache (24h default) keyed by (library + topics + token budget)

### Resource synthesis / version selection
- `llm-service/src/agents/tool_generator/utils/resource_synthesizer.py`
  - progressive extraction (Context7 structured → doc-text → fallbacks)
  - `PathClassifier` confidence scoring
  - `VersionSelector` grouping/selection
  - `AuthoritativeScorer` tiering for strict vs permissive behavior

### QA (Digital Twin)
- `llm-service/src/agents/tool_generator/agents/qa.py`
  - runs `test_connection`, `discover_schema`, export smoke
  - A-then-C-soft export fallback and telemetry into `qa_metadata`
- `llm-service/src/agents/tool_generator/utils/qa_error_classifier.py`
  - classifies hard vs soft failures to avoid false “draft” results

### Versioning (fail-closed)
- `llm-service/src/agents/tool_generator/deployment/version_manager.py`
  - writes `versions/vX.Y.Z/*`
  - updates `latest.json` only when validation passes
  - atomic update (lock + rename)

### Docker build/start (best-effort)
- `llm-service/src/agents/tool_generator/deployment/docker_builder.py`
  - builds connector images and starts versioned containers (`rsync-ai-<id>-vX-Y-Z-mcp`)


