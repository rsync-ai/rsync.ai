## Tool Generator — HLD

### Status
- **Scope**: MCP connector generation pipeline (“tool-generator”) + its product-facing integration via API Gateway and the UI
- **Audience**: Engineering (platform, backend, infra), product/ops (connector onboarding)

---

### Problem Statement
We need a **generic, reliable** way to generate MCP connectors (API/SaaS, databases, storage) that:
- don’t fail at runtime due to fragile LLM output,
- support **test_connection** and data operations out of the box,
- can be validated **without real credentials** in QA (mock/fixtures),
- can coexist across versions without breaking existing pipelines.

---

### Goals / Non‑Goals

### Goals
- **Spec-first generation**: output is derived from typed schemas + templates (not raw LLM code).
- **Fail-closed versioning**: never mark broken connectors as latest; pipelines can pin versions.
- **Mock-based QA**: validate behavior using a Digital Twin mock server; no real SaaS creds required in QA.
- **Tier + QA transparency**: attach tier, warnings, and QA metadata into connector metadata and API responses.
- **Category hinting**: improve resource synthesis and QA fallbacks for APIs with weak docs.
- **Deployment-ready**: generated connector is built and started as a dockerized MCP server (best-effort).

### Non‑Goals (current)
- Full OpenAPI/Postman ingestion coverage (present as a conditional stub; not yet a complete implementation).
- Real SaaS E2E validation in QA (explicitly avoided; done manually in demo/testing environments).

---

### System Context
The tool generator is part of the **platform runtime**, not an offline script:
- **Frontend** triggers generation and displays results + tier/warnings.
- **API Gateway** exposes stable REST endpoints and proxies to tool-generator.
- **Tool Generator (FastAPI)** runs the agentic pipeline and writes artifacts to a shared directory.
- **Backend Orchestrator / Executor** consume connector metadata and run pipelines against specific connector versions.

---

### External Interfaces

### API Gateway (product surface)
- `POST /api/v1/connectors/detect-category`
- `POST /api/v1/connectors/generate`
- `GET  /api/v1/connectors`
- `GET  /api/v1/connectors/{name}`

### Tool Generator (internal service)
- `POST /v1/generate` (agentic pipeline; synchronous)
- OAuth helper endpoints (if configured)

---

### Connector Artifact Model (On‑Disk Contract)

```
shared/mcp-connectors/<connector_id>/
  latest.json
  metadata.json                 # convenience copy of latest version metadata
  spec.json                     # convenience copy of latest version spec
  connector.py                  # convenience copy of latest version code
  versions/
    v1.0.0/
      connector.py
      metadata.json
      spec.json
      requirements.txt
      Dockerfile
      ...
```

**Fail-closed rule**: write the new version first; update `latest.json` only after validation passes.

---

### High-Level Architecture

```mermaid
flowchart LR
  UI[Frontend UI] -->|detect-category| GW[API Gateway]
  UI -->|generate connector| GW
  GW -->|proxy /v1/generate| TG[Tool Generator]
  TG --> C7[Context7 MCP]
  TG -->|write artifacts| FS[(shared/mcp-connectors)]
  TG -->|docker build/start (best-effort)| D[Docker Runtime]
  GW -->|read metadata/spec| FS
  ORCH[Backend Orchestrator] -->|list/get connector metadata| GW
  EXEC[Executor] -->|MCP tools| D
```

---

### Core Reliability Levers
- **Spec-first templates**: templates encode platform contracts; LLM output is constrained to structured spec.
- **Mock-based QA**: validate auth + request/response behavior using the Digital Twin server.
- **A-then-C-soft export validation**: if `discover_schema` returns 0 resources, try category defaults as warnings unless hard-fail.
- **Tier transparency**: propagate `quality_tier`, `qa_warnings`, and `qa_metadata.export_attempts` to users.

---

### Deployment Model
- Runs as docker-compose service `tool-generator` on port `5010`.
- Requires:
  - shared volume mounted at `/app/shared/mcp-connectors`
  - docker socket mount to build/start connector containers
  - optional persistent volume for OAuth token storage


