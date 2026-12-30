# Vessel Engineering Copilot

A tenant-aware, multi-agent AI platform for ship's crew — built with **LangGraph**, **FastMCP** remote tool servers, and async parallel execution. 

## Architecture

```text
                          ┌─────────────────────────┐
                          │    FastMCP Servers       │
                          │                          │
                          │  :8001 Telemetry MCP     │
                          └──────────┬──────────────┘
                                     │ MCP Protocol
                          ┌──────────▼──────────────┐
                          │   MCPClientManager       │
                          │   (graph.py)             │
                          └──────────┬──────────────┘
                                     │
┌────────────────────────────────────▼────────────────────────────────────┐
│                        LangGraph Orchestrator                          │
│                                                                        │
│  __start__ → TriageRouter → ResolveEquipment                           │
│                  │                                │                     │
│          (blocked queries)              DocumentRetriever               │
│                  │                                │                     │
│                  ▼                        ATEXHazardCheck               │
│            SynthesisAgent                        │                     │
│                                    ┌─────────────┼──────────┐          │
│                                    ▼             ▼          ▼          │
│                              Logbook      Onboarding    Checklist      │
│                              Extraction   Compat.       Agent          │
│                                    │             │          │          │
│                              FanOutOrchestrator (CEMG-wrapped)         │
│                                    │                                   │
│                              SynthesisAgent                            │
│                                    │                                   │
│                              OutputGuardrail                           │
│                                    │                                   │
│                              ActionAgent (HITL pause)                  │
│                                    │                                   │
│                              ProfileConsolidation                      │
│                                    │                                   │
│                                AuditNode → END                         │
└────────────────────────────────────────────────────────────────────────┘
```

## Core Capabilities

### Enterprise AI Knowledge Platform
- **Advanced RAG**: Retrieves equipment manuals, safety standards, and troubleshooting guides
- **Output Guardrails**: Enforces mandatory ATEX safety warnings when gas hazards are active
- **LLMOps**: Token counting, cost estimation, triage utilization audit

### Autonomous Multi-Agent AI Platform
- **Streamlit UI**: Real-time telemetry dashboard + Copilot Chat interface
- **FastMCP Integration**: Telemetry MCP server with realistic maritime data simulation
- **CEMG Memory**: Causal Experience Memory Graph for tool failure avoidance
- **Persistent HITL**: Interactive UI for Work Order approval/rejection gates
- **Deterministic Action Policy**: Strict rules block automated actions in safety-critical ATEX zones

## Project Structure

```
vessel-engineering-copilot/
├── app.py                      # Streamlit Frontend + Async loop management
├── graph.py                    # LangGraph orchestrator + MCPClientManager
├── db.py                       # Async SQLite data-access layer
├── schema.sql                  # Tenant-aware database schema
├── requirements.txt            # Production dependencies
├── .env.example                # Environment variable template
├── Dockerfile                  # Main app container
├── Dockerfile.mcp              # MCP server container (parameterized)
├── docker-compose.yml          # Full stack: app + Telemetry MCP
│
├── mcp_servers/                # FastMCP remote tool servers
│   └── telemetry_server.py     # Port 8001 — machinery vibration, gas readings
│
├── mlops/                      # MLOps infrastructure
│   ├── model_config.yaml       # Centralized model/guardrail/feature config
│   └── eval_tracker.py         # Evaluation regression tracker
│
├── tests/                      # Test suites
│   ├── seed.py                 # Database seeding script
│   ├── test_harness.py         # End-to-end integration tests (7 scenarios)
│   ├── test_mcp_servers.py     # MCP server integration tests
│   ├── run_evals.py            # Guardrail/RAG/CEMG evaluation assertions
│   ├── audit_report.py         # LLMOps metrics reporting CLI
│   └── render_graph.py         # Workflow diagram generator
│
└── .github/workflows/          # CI/CD pipelines
    ├── ci.yml                  # Lint + test + build + eval regression
    └── deploy.yml              # Docker compose deployment
```

## Quick Start

### Option 1: Local Development (without MCP servers)

```bash
python -m venv venv
.\venv\Scripts\activate          # Windows
pip install -r requirements.txt
pip install -e ../cemg           # Install sibling CEMG package

python tests/seed.py             # Create and seed test database
python tests/test_harness.py     # Run all 7 scenarios (mocks only)
python tests/audit_report.py     # View LLMOps metrics
```

### Option 2: Full Stack with Docker (MCP servers enabled)

```bash
# Build and start all services
docker-compose up --build -d

# Verify health
curl http://localhost:8001/mcp   # Telemetry MCP
```

### Option 3: Run Individual MCP Servers

```bash
# Start the telemetry MCP server for development
python -m mcp_servers.telemetry_server       # Port 8001
```

## Configuration

All configuration is centralized in [`mlops/model_config.yaml`](mlops/model_config.yaml):

- **Model settings**: Name, temperature, token costs
- **Guardrail thresholds**: ATEX LEL limits, bypass keyword lists
- **Feature flags**: MCP servers, CEMG, RAG, Prometheus toggles
- **MCP server URLs**: Endpoint configuration with timeouts

Environment variables override YAML config. See [`.env.example`](.env.example) for all options.

## Monitoring

The Streamlit app starts a **Prometheus metrics server on `:9090/metrics`** at startup.

Tracked metrics:

| Metric | Type | Description |
|--------|------|-------------|
| `workflow_latency_seconds` | Histogram | End-to-end workflow latency |
| `mcp_tool_latency_seconds` | Histogram | Per-tool MCP call latency |
| `mcp_tool_failures_total` | Counter | Cumulative MCP failures per tool |
| `llm_token_usage_total` | Counter | Prompt/completion tokens per agent |
| `llm_cost_estimate_usd` | Counter | Estimated cost per agent |
| `guardrail_blocks_total` | Counter | Guardrail intervention count |
| `circuit_breaker_state` | Gauge | 0=CLOSED, 1=HALF_OPEN, 2=OPEN per tool |

Distributed traces are exported via **OpenTelemetry** (console exporter by default; swap for Jaeger/OTLP by changing `BatchSpanProcessor`).

## Engineering safety and retrieval contracts

- Document retrieval scopes results by tenant and vessel, excludes unapproved or out-of-date documents, checks equipment/OEM model metadata, and returns page, section and revision provenance. The lexical side uses `rank-bm25`'s `BM25Okapi` with exact-identifier boosts. Dense retrieval uses a process-local HNSW index from USearch when available, with exact cosine scoring as a fallback. Reciprocal-rank fusion combines the lexical and dense rankings; there is no learned or cross-encoder reranker. Query expansion is additive and leaves equipment identifiers untouched. After inserting, deleting, or changing document embeddings in a running process, call `db.invalidate_document_vector_index()` so the HNSW cache is rebuilt. An equipment-specific diagnostic abstains when no applicable approved passage is found.
- `rag_ingestion.py` provides structure-aware chunk preparation for page-numbered extracted text. It keeps headings and nearby warnings/prerequisites with procedure text. PDF/OCR extraction and document approval remain upstream responsibilities; ingestion must explicitly set applicability and approval metadata.
- Telemetry used for ATEX decisions is rejected if IDs, timestamp, units, status, finite values, or declared sensor ranges fail deterministic validation. A reported stuck-sensor diagnostic blocks use. ATEX policy remains independent of triage confidence.
- Workflow-specific diagnostic, logbook, onboarding and checklist data is held in typed namespaces alongside the orchestration state. Low-confidence or explicitly ambiguous routing asks for clarification after the safety gate.
- Work orders are bound to a proposal hash, policy version, evidence IDs and approver. Lifecycle events are append-only, transitions use optimistic version checks, and approval does not mark work released or completed.
- MCP retries are bounded, use exponential backoff with jitter, have per-attempt timeouts and an overall deadline, and only retry connection/time-out failures.

SQLite is still the development persistence backend. `ensure_schema()` migrates existing SQLite files for these fields, but SQLite files are not a shared multi-replica store. Before deploying multiple app replicas, move application data, checkpoints and audit events to shared PostgreSQL-backed stores and configure object storage for versioned source documents. That deployment migration is not included in this change.

## CI/CD

GitHub Actions pipelines at `.github/workflows/`:

- **`ci.yml`**: Runs on every push/PR — linting (ruff), unit tests, eval regression (`run_evals.py`), Docker build validation
- **`deploy.yml`**: Builds Docker images and applies Kubernetes manifests in `k8s/` to AKS (requires Azure credentials configured as GitHub Secrets)
