# 📈 Stocks Researcher – AI Equity Research Assistant

**Stocks Researcher transforms raw regulatory filings, financial data, and market news into concise, structured equity research reports using vector search and LLM-powered reasoning.**

---

## 🎥 Demo

<p align="center">
  <img src="docs/demo1.gif" width="600">
</p>

⚠️ **Note:** Report generation involves document retrieval, metric aggregation, and LLM summarization.  
Actual runtime may take a couple of minutes depending on data size and API response times.

📄 Example generated report available in the `docs` folder:  
`MSFT_report (1).pdf`

---

## ❗ Problem Statement

Performing fundamental equity research is time-consuming.

Investors and analysts often need to visit multiple platforms to gather financial metrics, read regulatory filings, and track recent news before forming an opinion about a company. This manual process can take hours.

There is a need for a system that can consolidate trusted sources, retrieve the most relevant information, and present it in a concise, structured format.

---

## 💡 Solution Overview

Stocks Researcher automates the equity research workflow by combining authoritative data sources with Retrieval-Augmented Generation (RAG).

The system fetches regulatory filings through the SEC API, processes and chunks the documents, and stores their embeddings inside a FAISS vector database for efficient semantic retrieval.

When a user requests a company report, the application retrieves filing excerpts from FAISS and provides them as context to an LLM. Source grounding and the optional claim checks help review the output; generated analysis still requires verification.

To complement qualitative insights, the system integrates financial indicators such as revenue CAGR, operating margin, and leverage metrics via the Financial Modeling Prep (FMP) API. Recent company developments are added through a market news API.

The result is a unified, structured equity research report with source links. Runtime depends on provider latency, filing size and cache state; measured offline results are documented below.

---

## ✨ Key Features

- 📄 **Automated filing ingestion** from the SEC API
- 🧠 **Retrieval-Augmented Generation (RAG)** for grounded outputs
- 🔎 **Semantic search with FAISS** for high-relevance context selection
- 📊 **Financial KPI integration** (revenue growth, margins, leverage, etc.) via FMP
- 📰 **Recent news aggregation** for up-to-date developments
- 🧩 **Structured, analyst-style reports** instead of raw text dumps
- ⚡ **On-demand generation** through API-driven architecture
- 🧱 **Modular pipeline** enabling easy extension with new data sources
- 📑 **Export-ready outputs** suitable for investor review

---

## ⚙️ How It Works

1. **Fetch Data**  
   The system pulls company filings from the SEC API, financial metrics from the FMP API, and recent developments from a news provider.

2. **Process & Index**  
   Filings are cleaned, chunked, converted into embeddings, and stored in a FAISS vector database.

3. **User Request**  
   A ticker symbol is submitted through the UI.

4. **Retrieve Context**  
   The most relevant document segments are selected using semantic similarity search.

5. **Generate Report**  
   Retrieved context, metrics, and news are passed to the LLM to create a structured equity research summary.

6. **Deliver Output**  
   The final report is displayed in the UI and can be exported for further analysis.

---

## 🛠 Tech Stack

### Backend
- Python
- FastAPI
- FAISS
- Uvicorn

### AI / ML
- OpenAI LLMs
- Embeddings for semantic retrieval
- Retrieval-Augmented Generation (RAG)

### Data Sources
- SEC Filings API
- Financial Modeling Prep (FMP) API
- Market News API

### Frontend
- Lovable (AI-generated UI)
- React / TypeScript (exported project)

---

## 📂 Repository Structure

```
backend/        FastAPI application, RAG pipeline, data ingestion, report generation  
frontend/       Lovable-generated UI exported as a React/TypeScript project  
docs/           Demo media and example generated reports  
requirements.txt
README.md
```

---

## 🚀 Running Locally

### 1. Clone the repository
```bash
git clone https://github.com/Indrajit30/Stocks-Researcher.git
cd Stocks-Researcher
```

---

### 2. Backend setup
Use Python 3.12 and Node 22.18 or newer (CI/container use Node 22.22.0).

```bash
python3 -m venv .venv
source .venv/bin/activate   # Mac/Linux
pip install -r requirements.lock
```
Before starting the backend, create a .env file in the root directory of the project.

Add the following inside the .env file:

```bash
FMP_API_KEY=your_fmp_api_key
SEC_USER_AGENT=StockIntel (XYZ@gmail.com)
OPENAI_API_KEY=your_openai_api_key
NEWS_API_KEY=your_news_api_key
```

---

### 3. Start the backend server
```bash
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --workers 1 --no-access-log
```

Backend will be available at:
```
http://127.0.0.1:8000
```

---

### 4. Frontend API configuration

The frontend defaults to `http://127.0.0.1:8000`; a tunnel is optional.
To use another backend, copy `frontend/.env.example` to `frontend/.env` and set
`VITE_API_BASE_URL`. Restart Vite after changing it. Never put provider keys in frontend environment variables.

---

### 5. Frontend setup
```bash
cd frontend
npm ci
npm run dev
```

---

Open the URL shown in the terminal to access the UI.

---

## Phase 1 performance workflow

Phase 1 keeps the existing models, FAISS dense retrieval, report sections and PDF renderer.
The workflow now shares one filing index, batches and caches fixed question embeddings,
executes independent stages in bounded threads, and generates the executive summary once.
Source caches have separate freshness limits and versioned ingestion/index manifests.
Partial reports include `_errors` and are not cached as complete results. PDF downloads
use the displayed report's immutable `report_id` snapshot.

Copy `.env.example` to `.env` for the full list of limits, TTLs and model settings.
Logs include request IDs, stage/cache/retry metadata, provider token usage and estimated
OpenAI cost; source text, prompts, API keys and raw exceptions are excluded.
See [Phase 1 results and operating notes](docs/phase1-results.md) for measurements,
compatibility notes, limitations and the opt-in live benchmark.

Run offline verification from the repository root:

```bash
python -B -m unittest discover -s tests -v
python -B scripts/benchmark_phase1.py --baseline-ref e3389a3 --label baseline --output docs/benchmarks/phase1-baseline.json
python -B scripts/benchmark_phase1.py --output docs/benchmarks/phase1-optimized.json
cd frontend
npm ci
npm run build
npx tsc --noEmit -p tsconfig.app.json
```

Benchmarks use synthetic fixtures with fixed provider delays; they make no live calls.
The original backend is read from Git into a temporary directory for the baseline,
without checking out or modifying your working tree. Tests require Python 3.12 and
the packages in `requirements.txt`; no additional test framework is needed.

---

## Phase 2 financial evidence and research APIs

Phase 2 adds table-aware ingestion, bounded 10-Q/10-K history, date/company/period
filters, optional BM25 + FAISS rank fusion, cited section comparisons, and a local
SQLite SEC XBRL query service. News now checks entity relevance, publication times,
publishers and duplicate URLs/headlines. The existing report and PDF remain available.

Dense retrieval remains the default. Hybrid and local reranking are independent
opt-ins until evaluated with real issuer embeddings. No core dependency, Redis,
database server, model download or paid reranker is required.

The additive endpoints are `/filings/history`, `/filings/search`, `/filings/compare`,
`/financials/ingest` and `/financials/metric`. See
[Phase 2 API examples, measurements and limitations](docs/phase2-results.md).

Run the offline retrieval ablation with:

```bash
python -B scripts/eval_phase2.py --rerank --output docs/benchmarks/phase2-retrieval.json
```

This uses authored synthetic financial examples and makes no provider calls.
The Phase 2 notes include a separate opt-in command for real embeddings with an
explicit $0.01 estimated cost cap. No live benchmark was run during implementation.

---

## Phase 3 bounded custom research

`POST /research` adds typed read-only tools, bounded planning/correction, deterministic
financial arithmetic, a canonical claim/evidence ledger and structured output.
`GET /research/{research_id}.pdf?ticker=MSFT` downloads its immutable cited snapshot.
Standard reports retain fixed orchestration and existing defaults.

Model roles and limits are in `.env.example`. Strong-model escalation and exact
draft caching are disabled by default. Optional standard-report verification is
conservative and removes metrics without typed evidence; review its trade-offs
before enabling it. Qualitative research returns matched source excerpts rather
than treating an LLM judge as proof of a paraphrase.

See [Phase 3 API examples, measurements and remaining quality gates](docs/phase3-results.md).
Run the synthetic research ablation without provider calls:

```bash
python -B scripts/eval_phase3.py --output docs/benchmarks/phase3-research.json
```

Phase 4 adds a persisted local job API and progress UI; see the next section.

---

## Phase 4 progress, evaluation and local deployment

The UI offers standard reports and custom/deep research, actual stage status,
source excerpts, as-of/freshness labels, claim status and cited snapshot PDFs.
Streams reconnect to existing jobs; they never resubmit paid research automatically.
The synchronous APIs remain available.

The additive API is `POST /research/jobs`, `GET /research/jobs/{id}`,
`GET /research/jobs/{id}/events` and `DELETE /research/jobs/{id}`. Supply an
`Idempotency-Key` on submission; resume SSE with `Last-Event-ID` or `?after=`.
Jobs/results/events persist in `data/jobs.sqlite3`, expire after 24 hours, and share
the existing bounded worker capacity. Run exactly **one backend process per data
volume**. Restarted in-flight jobs fail explicitly instead of repeating provider calls.

For local containers:

```bash
cp .env.example .env
# Configure provider keys/contact details locally; never commit .env.
docker compose up --build
```

The UI is at `http://127.0.0.1:8080`; the API is at `http://127.0.0.1:8000`.
Compose binds to loopback and stores data in a named volume. `/health` is liveness,
`/ready` checks local pricing/storage/job readiness, and `/metrics` returns process
counters. Optional `API_AUTH_TOKEN` protects the workspace; enter it in the UI's
Workspace access control. It stays in tab memory. Never embed a secret in `VITE_*`.
This is a single trusted workspace, not a multi-tenant service.

CI runs offline backend/stream tests, frontend parser/browser tests, lint,
TypeScript checks and build. Optional OpenTelemetry exports metadata only, and is
disabled by default. Review [Phase 4 results and operations](docs/phase4-results.md)
for configuration, API examples, licensing, measured limits and remaining gates.

```bash
python -B -m unittest discover -s tests -q
python -B scripts/eval_phase4.py --rerank --output docs/benchmarks/phase4-evaluation.json
python -B scripts/benchmark_jobs.py --samples 100 --output docs/benchmarks/phase4-jobs.json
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

The held-out fixture results use controlled provider outputs and mock embeddings.
They do not establish real-model correctness or the live 3–4 minute latency target.
FinanceBench is separately imported for noncommercial evaluation; it is not bundled
as product data. Human-adjudicated issuer QA and capped live comparisons remain
open acceptance gates. Phase 5 has started with the local MCP increment below.

---

## Phase 5.1 local MCP

The optional stdio server exposes six read-only tools for profiles, financial
metrics, filing search, company comparison, risk evidence and equity reports.
It reuses existing services, source ledgers and arithmetic. Live access and model
generation are disabled by default; cached data needs no provider keys.

Use a separate Python 3.12 environment because SDK v2 needs newer IDNA than the
unchanged API dependency lock:

```bash
python3.12 -m venv .venv-mcp
.venv-mcp/bin/python -m pip install -r requirements-mcp.lock
MCP_ENABLED=true .venv-mcp/bin/python -B scripts/run_mcp.py
```

The server waits on stdin and opens no network port. Adapt the
[example MCP client configuration](docs/mcp-client.example.json) with absolute paths.
See [Phase 5.1 setup, tools, measurements and remaining scope](docs/phase5-results.md)
before enabling any live access. Remote MCP, the comparison UI, transcripts,
watchlists and experimental retrieval remain separate optional increments.

---

## 🔮 Future Scope

- 📰 **Improve news accuracy**  
  The current system uses the free tier of a news API, which relies on keyword matching and may not always return perfectly company-specific results. This can be improved by integrating premium providers or building dedicated scraping pipelines.

- 📊 **Expand financial depth**  
  The metrics in the report are based on what I considered useful for quick analysis. With input from finance professionals, the framework could be extended to include more rigorous and industry-standard evaluation measures.

---

## 👤 Author

**Indrajit Dalvi**  
MS Data Science – Rutgers University
