# EthnoMedOne

[![CI](https://github.com/Liubailu-code/EthnoMedone/actions/workflows/check.yml/badge.svg)](https://github.com/Liubailu-code/EthnoMedone/actions/workflows/check.yml)

EthnoMedOne is an evidence-oriented research assistant for ethnomedicine and network-pharmacology exploration. It combines a parameterized Neo4j graph, deterministic tools, an optional model adapter, and approval-aware research workflows in one FastAPI application.

The project is designed to be useful without an LLM or a private dataset. You can run the synthetic demo locally, connect your own published graph snapshot, or integrate an OpenAI-compatible provider when you need natural-language planning.

> This project supports research and data exploration. It does not diagnose conditions, prescribe treatments, or establish clinical efficacy or causality.

## Highlights

- **Deterministic graph tools**: entity resolution, herb/compound/target traversal, comparison, reverse lookup, evidence lookup, pagination, and fixed read contexts.
- **Controlled research agent**: bounded tool calling, explicit budgets, ambiguity clarification, citation validation, and an offline mode that does not require model credentials.
- **Recoverable workflows**: report research with scope and final approvals, staged document ingestion, idempotent operation keys, content-hash approvals, checkpoint state, and replayable SSE events.
- **Safety boundaries**: clinical-use refusal, prompt-injection filtering, fixed tool allowlists, no model-generated SQL/Cypher, and numerical/comparison-symbol checks on claims.
- **Read-only MCP facade**: expose the same tool registry to a local MCP client when the optional MCP dependency is installed.
- **Source-aware ingestion**: semantic JSON chunking, heading-aware Markdown chunking, public abstract fetch scaffolding, and staging-only ingestion that never writes the primary graph implicitly.

## Architecture

```mermaid
flowchart LR
    UI[Web UI / REST / MCP] --> G[Input guards]
    G --> A[InteractiveResearchAgent]
    G --> W[ResearchReportWorkflow]
    W --> H[Human approval gates]
    A --> T[Typed tool registry]
    H --> T
    T --> N[(Neo4j published graph)]
    T --> E[(Evidence and source records)]
    A --> O[Output validation]
    W --> O
    W --> S[(Audit and checkpoint store)]
    O --> UI
```

The default application path is read-only. Every graph operation uses a named, parameterized tool; arbitrary SQL, Cypher, file paths, and model-generated execution plans are not accepted by the tool layer.

## Quick Start

### 1. Install

Python 3.12 or newer is required.

```bash
git clone https://github.com/Liubailu-code/EthnoMedone.git
cd EthnoMedone

python -m venv .venv
# Linux/macOS
source .venv/bin/activate
# Windows PowerShell
# .venv\Scripts\Activate.ps1

python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

### 2. Run the synthetic offline demo

The demo database is generated locally and is intentionally synthetic. It is ignored by Git and must not be treated as scientific data.

```bash
python scripts/create_demo.py
```

Linux/macOS:

```bash
export ETHNOMED_BACKEND=sqlite-baseline
export ETHNOMED_DB=data/ethnomedone.sqlite
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Windows PowerShell:

```powershell
$env:ETHNOMED_BACKEND = "sqlite-baseline"
$env:ETHNOMED_DB = "data/ethnomedone.sqlite"
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000`. API documentation is available at `/docs`; liveness and readiness checks are `/api/health` and `/api/ready`.

### 3. Optional Neo4j container demo

The repository also includes a synthetic Neo4j Compose setup. It does not mount or copy a private research dataset.

```bash
# Set a local-only password before starting the stack.
export NEO4J_PASSWORD=change-me-for-local-dev
docker compose up --build
```

The application is published on `http://127.0.0.1:8000`. For the companion PostgreSQL and observability services, see [`compose.dev.yaml`](compose.dev.yaml) and `scripts/dev_stack.ps1`.

## API Surface

| Endpoint | Purpose |
| --- | --- |
| `POST /api/ask` | Backward-compatible deterministic or model-assisted question answering |
| `POST /api/research` | Deterministic `offline` or bounded LangGraph `llm` / `auto` research; accepts graph release query parameters |
| `GET /api/graph/resolve` | Resolve Herb, Compound, or Target candidates |
| `GET /api/graph/herbs/{id}/compounds` | Paginated herb-to-compound traversal |
| `GET /api/graph/compare` | Exact common-compound comparison for two herbs |
| `GET /api/graph/targets/{id}/herbs` | Reverse target lookup |
| `GET /api/graph/herbs/{id}/subgraph` | Bounded local subgraph |
| `GET /api/evidence/{id}` | Read a validated evidence record |
| `POST /api/workflows/reports` | Start a recoverable research-report workflow |
| `GET /api/workflows/reports/options` | Check whether the server enables reviewed-text report requests |
| `POST /api/workflows/reports/{run_id}/resume` | Supply clarification and resume a waiting run |
| `POST /api/workflows/reports/{run_id}/scope-approval` | Approve a content-hash-bound research scope |
| `POST /api/workflows/reports/{run_id}/final-approval` | Approve a content-hash-bound report draft |
| `POST /api/workflows/reports/{run_id}/{gate}-rejection` | Reject the `scope` or `final` gate with its current hash and a reason |
| `GET /api/workflows/{run_id}/events/stream` | Replay workflow events as SSE |
| `POST /api/workflows/ingest/stage` | Stage a relative path in an explicitly configured local corpus root; returns a summary only |

Example request:

```bash
curl -X POST http://127.0.0.1:8000/api/research \
  -H "Content-Type: application/json" \
  -d '{"question":"H0003668有哪些成分？","mode":"offline","top_k":6}'
```

## Agent and Workflow Usage

The core objects can also be used directly from Python:

```python
from app.interactive_agent import InteractiveResearchAgent
from app.workflows import ResearchReportWorkflow

answer = InteractiveResearchAgent().run(
    "H0003668有哪些成分？",
    mode="offline",
)

workflow = ResearchReportWorkflow()
state = workflow.start(
    "比较两个候选药材的成分与靶点证据",
    subjects=["H0003668", "H0001115"],
)
state = workflow.advance(state["run_id"])
```

Before its first graph query the report saves the core, evidence, and identity releases. It then uses the saved versions across clarification and resume. Each approval endpoint requires `reviewer` and `content_hash`: send the `scope_hash` or `report_hash` returned by the workflow. Stale or already decided approvals return `409`; missing or malformed hashes return `422`. Approval, checkpoint, and replay event commit together. Checkpoints created before this change remain readable but cannot advance; use a new `operation_key` (CLI: `--operation-key`) to start a replacement run.

### Optional PostgreSQL Report Storage

By default, reports use the local SQLite audit file, independent of the Neo4j graph backend. To store report checkpoints, approvals, tool audit, and replayable events in PostgreSQL, install `python -m pip install -e ".[postgres]"` and set `ETHNOMED_AUDIT_DATABASE_URL` in the app or CLI process environment. Use a dedicated, access-controlled database; checkpoints include questions and evidence snippets. The application initializes its audit schema on first use and does not fall back to a local report file when PostgreSQL is unavailable. Existing SQLite reports are not copied automatically, and ingestion staging remains local.

### Optional LangGraph Research Mode

Install `python -m pip install -e ".[research]"` and configure the model environment variables to enable model-assisted evidence Q&A. The online path runs model, allowlisted tools, and evidence validation as LangGraph nodes. A non-unique entity resolution ends the request; the evidence Q&A page lets the user choose a business ID and submit a new request pinned to the same graph version. This is not a durable chat session. `offline` remains the default and `/api/ask` remains compatible. API callers using `auto` get an explicitly marked offline response only for model unavailability, not rejected evidence or exhausted budgets.

### Optional LangGraph Report Worker

Install `python -m pip install -e ".[worker]"`. Set `ETHNOMED_REPORT_ENGINE=langgraph` in the API process to queue new reports for a worker. Start `python scripts/run_report_worker.py` separately with the same `ETHNOMED_AUDIT_DATABASE_URL`, graph backend and graph connection settings. `--once` processes one sweep and exits. New worker-managed reports require PostgreSQL; existing reports keep their original engine. Status and approvals remain on the same local API. Do not expose these endpoints to untrusted users; they do not authenticate reviewers.

The worker pauses for clarification, scope approval, and final approval. Use `/resume` to submit clarification when requested; the worker automatically picks up a queued clarification or a recorded approval. `/events/stream` replays committed events using `Last-Event-ID` or `after`, up to 200 per request; it is not a live subscription. LangGraph stores the execution position with [PostgresSaver](https://docs.langchain.com/oss/python/langgraph/add-memory#use-in-production); the application ledger remains the authority for evidence and decisions. Interrupted read-only graph calls may be repeated, but committed transitions and audit records are not duplicated.

Use `/reports.html` to start or reopen a report by run ID, clarify herb names, and export the report as JSON after final approval. `/report-review.html` displays the evidence, snapshot versions, and decision for one approval round. The pages work with either report engine.

Reports use graph evidence by default. With `ETHNOMED_TEXT_RETRIEVAL=1` on both the API and worker, select **纳入已审核文本** when opening a new report (API: `include_reviewed_text: true`; CLI: `--include-reviewed-text`). The workflow pins a compatible text release before gathering evidence and runs local keyword retrieval against manually linked, confirmed herbs. Matching excerpts are a separate appendix included in both approvals and the JSON export. This report path does not use vectors, reranking, or external models. If compatible text is unavailable, the opted-in run remains pending; it does not switch to a graph-only report. Start a separate graph-only report using a new operation key, or retry after publishing a compatible text release.

## Optional Model and MCP Integrations

The base installation is offline-first. To enable the optional integrations:

```bash
python -m pip install -e ".[industrial]"
```

Copy the relevant variables from [`.env.example`](.env.example) into your shell or process manager. The application does not load a `.env` file automatically, and real credentials must never be committed.

The model adapter supports OpenAI-compatible chat, embedding, and reranking endpoints with concurrency limits, timeouts, bounded retries, circuit breaking, and token/cost budgets. Provider failures are not silently converted into model output; `auto` mode marks its deterministic fallback as `degraded`.

To inspect the read-only MCP contract without a provider:

```bash
python scripts/mcp_smoke.py
```

With the optional `mcp` package installed, run the stdio server with:

```bash
python -m app.mcp_server
```

## Data and Licensing Boundaries

- No private dataset, original book, database dump, embedding cache, or runtime report is included in this repository.
- `scripts/create_demo.py` creates synthetic records only for software demonstrations and tests.
- Bring your own licensed data through a controlled import pipeline. `scripts/chunk_corpus.py` writes only to the ignored staging directory; it does not publish to Neo4j.
- Public-API ingestion must respect the source provider's terms, rate limits, and attribution requirements.
- Identity match levels and graph associations are data-quality metadata. They are not efficacy, safety, or clinical evidence grades.
- The project does not redistribute upstream datasets or source books. Check the notices in `web/assets/` before redistributing third-party assets.

## Development

Run the deterministic test suite:

```bash
python -m pytest -q
python scripts/evaluate.py
```

Useful local commands:

```bash
python scripts/run_research_workflow.py "黄芩的科研证据" H0003668
python scripts/chunk_corpus.py path/to/your/licensed/source --output data/ingest-staging/corpus-v1
python scripts/chunk_corpus.py data/ingest-staging/corpus-v1 --verify
```

The staging bundle contains source documents, extracted chunks, a separate restricted partition, and a checksummed manifest. None of these files are published or approved for retrieval. The HTTP staging and approval routes are off unless `ETHNOMED_INGEST_ROOT` is configured for a trusted local environment.

To collect PubMed abstracts, set `NCBI_EMAIL` in the shell to your NCBI contact address, then run:

```bash
python scripts/fetch_publications.py 'ethnobotany[Title] AND hasabstract' --retmax 20 --output data/ingest-staging/pubmed.json
python scripts/chunk_corpus.py data/ingest-staging/pubmed.json --output data/ingest-staging/pubmed-corpus
```

Run one collection process per output path. Re-run the same command to resume a saved PMID list; a successful run does not overwrite an existing output. Collection is rate-limited and local-only. Public access does not grant redistribution rights; see the [NCBI data usage and copyright notices](https://www.ncbi.nlm.nih.gov/home/about/policies/).

Use [the reviewed text release procedure](docs/text-release.md) to validate and publish an explicitly selected subset to a configured Neo4j instance. Publication is an administrator action, not an agent tool, and does not enable text retrieval.

The optional development stack can be managed on Windows with:

```powershell
# Copy .env.example to .env and replace development secrets before sharing a host.
./scripts/dev_stack.ps1 -Action Up
./scripts/dev_stack.ps1 -Action Status
./scripts/dev_stack.ps1 -Action Down
# Add -Full to include Langfuse v3, ClickHouse, Redis, MinIO and isolated Neo4j.
./scripts/dev_stack.ps1 -Action Up -Full
```

`Up` validates the Compose file and waits for healthchecks before returning. The default stack starts only PostgreSQL for report audit storage; the `full` profile starts observability and optional local Neo4j. The default local credentials are for development only.

See [`docs/agent_workflow_implementation.md`](docs/agent_workflow_implementation.md) for implementation boundaries and [`implementation_plan.md`](implementation_plan.md) for the longer roadmap.

## Project Layout

```text
app/       FastAPI application, graph tools, Agent, Workflow, guards, audit, MCP
scripts/   Synthetic demo, ingestion helpers, workflow CLI, stack helpers
tests/     Unit and contract tests; no private source data is required
web/       Small static client for the REST API
docs/      Architecture and implementation notes
```

## Contributing

Issues and pull requests are welcome. Please keep changes reproducible and data-minimal:

1. Add or update tests for behavior changes.
2. Do not commit source books, private datasets, database files, credentials, or runtime output.
3. Keep graph access behind typed tools and parameterized queries.
4. Preserve explicit uncertainty, provenance, and clinical-safety boundaries in user-facing output.

Before opening a pull request, run `python -m pytest -q` and include the relevant test output in the PR description.
