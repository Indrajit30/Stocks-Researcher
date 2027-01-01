# Stocks Researcher

An equity research assistant combining RAG-based stock reports with bounded agentic
research workflows. It retrieves SEC filing evidence with FAISS, computes financial
metrics, and uses OpenAI models to produce structured analysis with source citations.
Users can generate a standard stock report, ask a custom research question, or
access read-only research tools through an optional local MCP server.

## Demo

<p align="center">
  <img src="docs/demo1.gif" width="600" alt="Stocks Researcher demo">
</p>

[Example stock report](<docs/MSFT_report (1).pdf>)

The demo and sample PDF illustrate the report format; the current app also includes
custom research, background jobs, and the reliability features described below.

## Implementation across five phases

| Phase | Implemented changes |
|---|---|
| **1 — Report performance** | Parallel source fetching and independent analysis stages; one shared filing index; batched and cached question embeddings; one executive synthesis; versioned source caches; provider retries, deadlines, request tracing, and immutable PDF snapshots. |
| **2 — Financial evidence and retrieval** | Table-aware parsing and chunks; bounded 10-Q/10-K filing history; company, date, and reporting-period filters; optional BM25/FAISS rank fusion and local reranking; filing-section comparisons; typed SEC XBRL facts in SQLite; news relevance, date, and duplicate checks. |
| **3 — Bounded agentic research** | Typed read-only tools; rule-based and LLM-assisted planning; evidence collection, synthesis, claim verification, and limited corrective passes; deterministic financial calculations; clarification and abstention; role-based model selection; cited research PDF exports. |
| **4 — Application reliability and delivery** | Persistent background jobs and resumable SSE streams; idempotent submissions, cancellation, expiry, and restart handling; standard-report and custom-research UI; optional workspace authentication, rate limits, health checks, metadata observability, Docker Compose, CI, and offline evaluation. |
| **5 — Local MCP integration** | An optional stdio MCP server with six structured tools, including comparable company metrics and cited risk evidence; cached reads by default; separate live-data and generation opt-ins; per-request and process-level spending limits; a separate dependency profile and client configuration example. |

Subsequent updates switched generation to Luna, added a persistent private usage
ledger, and simplified report diagnostics. The implemented Phase 5 scope is local
MCP; remote MCP hosting and a dedicated company-comparison UI are not included.

## Features

- **Stock reports:** company overview, financial metrics, filing highlights,
  investment analysis, business segments, SWOT, recent news, and executive summary.
- **Custom research:** a bounded planner selects read-only tools, retrieves evidence,
  checks numerical claims, and produces cited answers or abstains when evidence is
  insufficient.
- **Retrieval:** table-aware filing ingestion, FAISS semantic search, company/date/
  period filters, and optional hybrid retrieval and local reranking.
- **Performance:** parallel report stages, shared filing indexes, batched embeddings,
  and versioned caches with separate source freshness limits.
- **Reliable execution:** persisted background jobs, resumable progress streams,
  cancellation, request budgets, and plain-language diagnostics for partial reports.
- **Exports:** PDF downloads use the displayed report's saved snapshot.
- **Private accounting:** local token and estimated cost tracking, hidden from the UI.
- **Optional integrations:** local stdio MCP tools and metadata-only OpenTelemetry.

## How the application works

### Standard stock reports

The standard report follows a fixed workflow. It fetches the company profile,
financial statements, news, and SEC filing metadata in parallel. The filing is
cleaned, split into sections and table-aware chunks, and indexed with FAISS.
Cached indexes and question embeddings are reused when their dependencies match.

Independent analysis sections run concurrently against retrieved filing excerpts.
Financial ratios are calculated in Python, and one final synthesis produces the
executive summary. Source failures yield an explicitly partial report. Saved
snapshots keep the downloaded PDF aligned with the report displayed in the UI.

### Custom research with agentic RAG

Custom research follows a bounded **plan → collect → synthesize → verify → correct**
workflow. It resolves the company, dates, and reporting periods, requesting
clarification when necessary. Supported requests use deterministic plans where
possible; an LLM planner can choose from an allowlist of read-only tools.

Tools retrieve filing passages, SEC financial facts, period comparisons, ratios,
filing-section changes, company profiles, and news. Evidence retains its source,
company, availability date, reporting period, and units. Numerical checks use typed
facts and deterministic arithmetic; qualitative checks use cited passages and an
optional LLM judge. Corrective passes stay within tool, token, cost, and time limits.

Answers expose claim-level support and citations. When the available evidence does
not support an answer, the workflow returns a partial answer or abstains. This
agentic workflow supplements the fixed standard-report pipeline.

### Shared storage and services

| Component | Responsibility |
|---|---|
| SEC, FMP, and news clients | Fetch source data with pooled HTTP connections, bounded retries, rate limits, and provider timeouts |
| Filing store and FAISS | Preserve filing metadata, chunks, index identities, and searchable evidence |
| SEC fact store | Query financial facts and calculation proofs with actual periods and units |
| Versioned caches | Reuse source responses, embeddings, indexes, and complete reports with independent freshness rules |
| SQLite job store | Persist request status, progress events, and results for reconnection and expiry |
| Usage ledger | Persist provider tokens and versioned cost estimates without exposing them in the UI |

Runtime data lives under ignored `data/`; these local stores require no Redis or
external database server.

## Stack and structure

Python 3.12, FastAPI, SQLite, FAISS, OpenAI, React, TypeScript, Vite, and Tailwind CSS.

```text
backend/       API, ingestion, retrieval, research tools, reports, and persistence
frontend/      React application and browser tests
scripts/       Usage reports, evaluation tools, benchmarks, and MCP launcher
tests/         Offline regression tests and synthetic provider fixtures
evals/         Authored evaluation datasets
docs/          Demo assets, example report, and MCP client configuration
```

## Run locally

Use Python 3.12 and Node.js 22.18 or newer. CI and frontend containers use Node 22.22.

Create the backend environment:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.lock
cp -n .env.example .env
```

If `.env` already exists, keep it and update the required values:

| Variable | Purpose |
|---|---|
| `OPENAI_API_KEY` | Report generation, research, and embeddings |
| `FMP_API_KEY` | Company profiles and financial statements |
| `NEWS_API_KEY` | Company news |
| `SEC_USER_AGENT` | App name and a real contact email for SEC requests |

FMP access depends on your subscription and the requested company/endpoint.
Unavailable sources produce a partial report with an explanation in Reliability &
Diagnostics. Provider keys belong only in the backend `.env`; restart the backend
when changing them.

Start the API from the repository root:

```bash
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --workers 1 --no-access-log
```

In a separate terminal, start the frontend:

```bash
cd frontend
npm ci
npm run dev -- --host 127.0.0.1 --port 5173 --strictPort
```

Open [the app](http://127.0.0.1:5173) or [the API documentation](http://127.0.0.1:8000/docs).
The frontend defaults to the local API. For a different backend, copy
`frontend/.env.example` to `frontend/.env`, set `VITE_API_BASE_URL`, and restart Vite.
Never put secrets in `VITE_*` variables.

## Models, limits, and cost tracking

| Role | Default |
|---|---|
| Standard reports, research planning, synthesis, and qualitative judging | `gpt-6-luna` |
| Embeddings | `text-embedding-3-small`, 1536 dimensions |
| Optional stronger-model escalation | Disabled; `gpt-6.1-terra` is registered |

`OPENAI_MODEL` selects the standard-report model. Custom research uses `MODEL_FAST`
for planning/judging and `MODEL_BALANCED` for synthesis. `MODEL_STRONG` is optional;
an upgrade requires an allowed failure condition and improved evidence, rather
than model confidence alone.

Generation uses bounded output with reasoning disabled. Model capability and pricing
metadata live in `backend/model_capabilities.json` and `backend/model_pricing.json`.
Changes to model IDs require corresponding capability and pricing entries.

`.env.example` documents request limits, source cache TTLs, retrieval settings, and
optional features. Defaults include a 180-second report deadline, 24 model attempts,
and a $0.25 estimated OpenAI budget per request. Dense retrieval remains the default;
strong-model escalation, local reranking, and standard-report claim verification
are optional.

Usage is saved privately in `data/usage.sqlite3`. Inspect it from a terminal with
the backend environment activated:

```bash
python scripts/usage_report.py
```

The ledger stores model/stage, token counts, pricing versions, and estimated USD
spend. It contains no prompts, document text, or credentials, and no costs appear
in the UI. Reservations are saved before calls; missing or interrupted usage remains
incomplete. Cached report reuse and repeated trace emission do not double-count
calls. Cache-write usage and long-context rates are accounted for; omitted write
breakdowns use an explicitly marked conservative estimate. This is local estimated
spend, not an account balance or invoice, and excludes hosting and data subscriptions.

Set `USAGE_DB_PATH` to change storage or `USAGE_LEDGER_ENABLED=false` to disable
accounting. `.env` and `data/` are ignored by Git. Back up `data/` if you need to
retain accounting, jobs, or report snapshots.

## API and operations

Standard reports use a fixed workflow. Custom research uses bounded planning and
read-only tools; financial arithmetic runs in code. Interactive API examples and
request schemas are available at `/docs` on the running backend.

| Interface | Endpoints |
|---|---|
| Standard report | `GET /equity_report` |
| Custom research | `POST /research` |
| Background jobs | `POST /research/jobs`, `GET /research/jobs/{id}`, `DELETE /research/jobs/{id}` |
| Resumable progress | `GET /research/jobs/{id}/events` |
| Filing evidence | `/filings/history`, `/filings/search`, `/filings/compare` |
| Financial facts | `/financials/ingest`, `/financials/metric` |
| Research PDF | `GET /research/{research_id}.pdf?ticker=MSFT` |
| Health and diagnostics | `/health`, `/ready`, `/metrics` |

Jobs accept an `Idempotency-Key` header. Event streams resume using `Last-Event-ID`
or `?after=`. Jobs/results/events persist in SQLite, expire after 24 hours by
default, and share bounded worker capacity. Run **one backend process per data
volume**. In-flight jobs interrupted by a restart fail explicitly rather than
silently repeating provider calls.

This app serves a single trusted workspace. `API_AUTH_TOKEN` optionally protects
HTTP access; enter it through the UI's Workspace access control. The token remains
in tab memory. Configure it and review CORS settings before sharing the API outside
trusted localhost. Local stdio MCP relies on the launching OS user's permissions.

`/ready` checks local pricing, storage, and job readiness; it does not verify live
provider credentials. Optional OpenTelemetry requires
`requirements-observability.txt` and explicit environment configuration. It exports
metadata only and is disabled by default.

During generation, the UI offers a compact progress indicator and cancellation.
Finished reports hide job IDs, retention timestamps, and internal stage logs.
Reliability & Diagnostics explains missing information and suggested next steps;
raw error categories and stage timings remain under collapsed technical details.

## Containers

With `.env` configured:

```bash
docker compose up --build
```

The UI runs at `http://127.0.0.1:8080`, the API at `http://127.0.0.1:8000`, and data
persists in a named volume. Compose binds both services to loopback.

## Tests and evaluation

Backend tests use synthetic fixtures without paid provider calls:

```bash
python -B -m unittest discover -s tests -v
```

Frontend verification:

```bash
cd frontend
npm ci
npm test
npm run lint
npx tsc --noEmit -p tsconfig.app.json
npx tsc --noEmit -p tsconfig.node.json
npm run build
npx playwright install chromium
npm run test:e2e
```

CI runs the API and optional MCP dependency profiles separately, plus frontend unit
and browser tests, lint, type checks, and build. Keep the test fixtures and evaluator
scripts: they exercise source isolation, citations, arithmetic, budgets, job
lifecycle, cache behavior, and regression contracts.

To run the offline held-out evaluation with the backend environment activated:

```bash
python -B scripts/eval_phase4.py --output data/evals/research-evaluation.json
```

Evaluation fixtures use authored data and controlled model outputs; their results
are not live-model accuracy or latency claims. Benchmark outputs belong in ignored
`data/`, rather than the repository. Live benchmarks require an explicit opt-in and
cost cap; normal tests do not use live providers. FinanceBench imports are optional,
subject to its CC BY-NC 4.0 license, and kept separately under ignored `evals/local/`.
No FinanceBench dataset is bundled with this app.

## Optional local MCP

The read-only stdio server exposes company profiles, financial metrics, filing
search, company comparison, risk evidence, and equity reports. Cached lookups need
no provider keys. Live access and model generation are separately disabled by default.

| Tool | Purpose |
|---|---|
| `get_company_profile` | Read a cached company profile or explicitly refresh it when live access is allowed |
| `get_financial_metrics` | Retrieve typed SEC metrics with dates, units, and calculation evidence |
| `search_filings` | Search filing evidence within company and date scope |
| `compare_companies` | Compare two to four issuers, requiring compatible actual reporting periods, units, currencies, and concepts |
| `analyze_financial_risks` | Return cited risk evidence; generated assessments require additional opt-ins |
| `generate_equity_report` | Read a saved report snapshot or explicitly generate a report within server limits |

Use a separate environment because the MCP SDK dependency profile needs a newer
IDNA version than the API lock:

```bash
python3.12 -m venv .venv-mcp
.venv-mcp/bin/python -m pip install -r requirements-mcp.lock
MCP_ENABLED=true .venv-mcp/bin/python -B scripts/run_mcp.py
```

The server waits on stdin and opens no network port. Adapt the absolute paths in
[the MCP client example](docs/mcp-client.example.json). Review `MCP_*` settings in
`.env.example` before opting into live access or generation. Default OpenAI
limits are $0.05 per tool request and $0.25 per server process, subject to the
application's request budgets.

These tools do not expose trading, arbitrary SQL, shell commands, or arbitrary file
access. A connected client's own model usage is separate from the server's spending
limits and local usage ledger.

## Limitations

Generated analysis needs review. Citations and claim checks support inspection;
they do not establish that every interpretation is correct. Standard-report claim
verification is disabled by default; custom research can abstain when evidence is
insufficient. Broader issuer evaluation and human review remain useful before
relying on generated conclusions.

Cancellation is cooperative: already-started provider calls may finish and be
billed. FMP/news access varies by subscription, and filings and news have different
freshness limits. Completed reports hide internal job details; failures are
explained from confirmed error codes without another paid model call. Older saved
reports without status metadata receive a general explanation.

The current deployment model is one local trusted workspace, not a hosted
multi-tenant service. Remote MCP, a comparison dashboard, earnings-call transcripts,
and watchlists remain outside the implemented scope. Optional hybrid retrieval,
reranking, stronger models, and standard-report claim verification should be
evaluated on representative issuer questions before being enabled broadly.

## Author

**Indrajit Dalvi** — MS Data Science, Rutgers University
