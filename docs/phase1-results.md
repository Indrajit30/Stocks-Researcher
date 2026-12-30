# Phase 1: performance, caching and baseline instrumentation

Scope: Phase 1 only, on branch `phase-1-performance`. No agents, hybrid retrieval,
historical research endpoint, model routing, or Phase 2 features were introduced.
The supplied implementation plan remains an unrelated, untracked local file.

## Measured results

The original code was measured before runtime changes, then reproduced from
Git commit `e3389a3` using the same fixtures. Raw runs are in
[baseline](benchmarks/phase1-baseline.json) and [optimized](benchmarks/phase1-optimized.json).
Each scenario has nine observations: three repeats each for MSFT, AAPL and NVDA.
These symbols select synthetic company fixtures; the filing is not actual company data.
Environment: Python 3.12.2, macOS 14.5 ARM64, 20 ms injected delay per mocked
provider operation. Timer values include real local scheduling, parsing, FAISS and disk I/O.

<!-- benchmark-table-start -->
| Scenario | Original median | Phase 1 median | Change |
| --- | ---: | ---: | ---: |
| Cold ingestion | 662.665 ms | 245.739 ms | 62.9% lower |
| Warm index, report-cache miss | 639.858 ms | 165.808 ms | 74.1% lower |
| Complete report-cache hit | 0.763 ms | 3.053 ms | 2.290 ms higher |
<!-- benchmark-table-end -->

Warm misses use `refresh=true`: source data and report generation refresh while
immutable filing content, parsed chunks, the valid index and fixed query embeddings
remain reusable. Cold runs start with a fresh temporary data directory. Full hits
have fresh source caches and incur no provider calls. Hits now check source dependencies,
which explains their small absolute overhead. Identical source metadata checks do not
invalidate a report simply because the check timestamp changed.

| Work per generated report | Original | Phase 1 |
| --- | ---: | ---: |
| Executive-summary invocations | 2 | 1 |
| Successful LLM calls, valid fixture JSON | 15 | 14 |
| Index build/load invocations | 4 | 1 |
| Cold embedding requests | 5 | 2 |
| Warm embedding requests | 4 | 0 |

The original already rebuilt the index only once on cold ingestion; its other
three calls loaded the valid index. Phase 1 shares that loaded index in memory.
Dense cosine retrieval, top six chunks, `gpt-4o-mini`, `text-embedding-3-small`,
the existing analytical questions and temperature 0.2 are unchanged. Fixture embeddings
use eight dimensions for speed; production remains 1536 dimensions by default.
Generation now has an explicit 4096-token output cap and request budgets; v1 had
no explicit cap. Truncated model responses are treated as failures.

All 27 matched report-content hashes agree across the two implementations.
The hash covers company, deterministic metrics, four RAG sections/citations,
business, SWOT, CAPEX/financing and the retained final summary. Additional diagnostics,
freshness and filing metadata are excluded. This is a regression check on controlled
outputs, not evidence of real-world semantic accuracy, financial correctness across
all issuers, or identical stochastic live model answers. No p95 is reported for n=9.

Actual paid API calls: **zero**. Actual API spend for these runs: **$0**.
Mock usage is explicitly synthetic: 1000 input / 100 output tokens per chat call
and 100 tokens per embedded text. Cold input/output counts fall from 15,800/1,500
to 14,800/1,400; warm counts fall from 15,400/1,500 to 14,000/1,400. At the checked
standard price table, the synthetic estimated cold cost is $0.003166 vs $0.002956,
and warm cost $0.003158 vs $0.002940. These are not actual billed costs or live savings.

Pricing metadata lives in `backend/model_pricing.json`, checked against the official
[GPT-4o mini page](https://developers.openai.com/api/docs/models/gpt-4o-mini) and
[embedding model page](https://developers.openai.com/api/docs/models/text-embedding-3-small).
Changing to an unpriced model stops calls until a versioned table is configured.
The official mini page now labels its snapshot deprecated; the requested baseline
model was retained. Confirm account availability before the opt-in live run.

## Implementation and compatibility

- `report_workflow.py` owns the deterministic orchestration; `main.py` retains
  existing routes and a callable synchronous compatibility wrapper. The HTTP report
  endpoint runs orchestration outside the event loop. Profile, financial snapshot,
  filing metadata and news run independently; four RAG tasks, eight business/SWOT
  tasks and financing run after filing/index prerequisites. Synthesis runs once,
  after all resolved branches, including financing. Dense CAPEX evidence supplements
  the existing financing keyword searches; financing queries were retained.
- `execution.py` bounds orchestration and provider concurrency, admits at most four
  HTTP reports by default, applies per-provider spacing and transient-only backoff,
  honors deadlines/disconnects and propagates request context into threads. SDK
  retries are disabled to avoid hidden multiplied retries. Saturated requests get 503.
- `telemetry.py`, `llm.py` and `embeddings.py` record monotonic stage and individual
  model-call timings, model IDs, provider token/cached-token usage, estimated standard
  cost, retries, safe error categories and cache events. HTTP response and PDF timing
  are in request logs. No prompts, source bodies, keys, raw provider exceptions or
  identifying user-agent strings are logged by this instrumentation. Missing or still
  in-flight usage is marked incomplete and retains conservative budget reservations.
- `cache.py` uses atomic file replacement and per-key thread plus OS file locks.
  Complete simultaneous requests, refreshes and reindexes coalesce. Partial reports
  retain explicit status/errors and an immutable snapshot when time permits, but are
  never inserted into the successful-report cache.
- `filings.py` and `ingestion.py` separate metadata checks from immutable accession
  downloads and parsing. Cache identity retains accession, URL, content hash, parser
  and chunker versions; index identity additionally includes model and dimensions.
  FAISS stores the normalized embeddings. Index/chunk checksums are verified and the
  manifest is committed last. Latest filing metadata includes amendments and fiscal
  report date separately from filing availability date.
- Source TTL defaults: profile 24 hours, financial snapshot 1 hour, news 30 minutes,
  SEC metadata checks 5 minutes. Filing content and parsed/index artifacts are
  versioned rather than time-expired. Report keys include source revisions/freshness,
  ticker, current as-of date, model/settings, prompts/source hash and schema versions.
  This API remains current-date only; historical as-of queries are not added.
- `refresh=true` refreshes source checks/profile/financial/news and regenerates the
  report without discarding immutable filing artifacts. `reindex=true` bypasses the
  report cache and rebuilds the filing index; unchanged question embeddings survive.
  Newly filed/amended accession metadata selects a different ingestion/index identity.
- Existing JSON report fields remain. Optional `_errors`, `_timings_ms`, `_telemetry`,
  `status`, `freshness`, request/report IDs and cache status are now serialized.
  The frontend's existing warning panel can receive the diagnostics it expected.
  News caches include days/limit; news-summary caches include source freshness.
  Invalid tickers/cache identifiers and out-of-range news parameters are rejected.
- UI PDF links use the displayed `report_id` and disable refresh/reindex. Snapshot
  PDF exports make no provider calls. Older PDF callers without a report ID continue
  through the standard report/cache flow and retain explicit refresh/reindex behavior.
  Partial PDFs carry a visible incomplete-report notice. Filing evidence accepts an
  optional versioned `index_id`, with company/form/date checks; legacy lookup remains.
- Frontend API URL is configurable through `VITE_API_BASE_URL`, defaulting to local
  FastAPI. The visual layout is unchanged. The legacy `/report` CAGR argument mismatch
  is corrected; arithmetic remains deterministic Python.

## Validation

```bash
python -B -m unittest discover -s tests -v
python -B -m pip check
cd frontend
npm run build
npx tsc --noEmit -p tsconfig.app.json
npx eslint src/lib/api.ts src/components/EvidenceModal.tsx src/components/PdfDownload.tsx src/components/RagSectionPanel.tsx src/pages/Index.tsx
```

21 offline tests pass, covering index sharing, exactly one synthesis, batch/query
mapping, prerequisite order, TTLs/parameter keys, file corruption, changed accessions,
concurrent misses/reindex/refresh, cross-process single-flight, branch/schema failures,
safe partial results, budget/cancellation/deadlines, HTTP responsiveness/admission,
API aliases, PDF snapshots and legacy routes, and deterministic arithmetic examples.
`pip check`, production build, TypeScript and lint for changed frontend files pass.

Full-project `npm run lint` has three **pre-existing** errors in unchanged files:
empty interfaces in `components/ui/command.tsx` and `components/ui/textarea.tsx`,
and a `require()` import in `tailwind.config.ts`. Seven pre-existing fast-refresh
warnings remain. The build also reports pre-existing CSS import ordering and old
Browserslist-data warnings. These were preserved to avoid unrelated UI rewrites.

## Reproduce the benchmarks

From an activated Python environment with `requirements.txt` installed:

```bash
python -B scripts/benchmark_phase1.py --baseline-ref e3389a3 --label baseline --output docs/benchmarks/phase1-baseline.json
python -B scripts/benchmark_phase1.py --output docs/benchmarks/phase1-optimized.json
```

The baseline CLI extracts only original backend Python files into a temporary
directory; no checkout/reset is performed. Artifacts record each individual run,
dataset/filing hash, settings, source revision, platform, usage assumptions and stage
timings. The optimized source SHA identifies the measured working tree.

After reviewing the budget and configuring `.env`, the explicit opt-in live command is:

```bash
python -B scripts/benchmark_live.py --live --ticker MSFT --max-cost-usd 0.10 --output docs/benchmarks/phase1-live.json
```

This command has **not** been executed. It uses a temporary cache, one cold run,
one warm run and a cache hit, stops at the first partial failure, and splits the
$0.10 OpenAI estimate cap across the two generation requests. UTF-8 byte bounds
plus output caps reserve conservative token/cost allowances before each paid attempt,
including retries. There is no promise a large filing can finish under this cap.
The default token ceiling is 1,000,000 because preflight byte reservations deliberately
overestimate text token counts; the separate $0.25 default request estimate cap also applies.
Provider subscription fees/taxes and billing adjustments are outside this estimate;
use provider account limits for a billing-enforced ceiling. No live baseline is run
because the old code has no budget enforcement. Never publish the result as a
matched live v1/v2 improvement without separately authorized controlled measurement.

## Remaining limits and operating notes

- The production 30–90 s cold / 15–45 s warm targets remain unverified. Fixture cache
  hits are below the 1–3 s target, but do not establish real production performance.
  Expected live critical-path contributors are the sequential financial statements,
  cold filing embeddings, the slowest parallel analysis branch and final synthesis.
- Thread cancellation is cooperative. Queued/new calls and cache commits stop;
  already-started HTTP/model calls may finish and be billed. Their provider timeouts
  bound socket waits, not arbitrary remote streaming duration. Deadline responses are
  explicitly partial and do not cache a successful result.
- Rate limiting is per process. Default spacing is below the SEC's documented
  [10 requests/second ceiling](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data).
  Use one API process locally or divide provider limits across deployment processes;
  account-specific provider limits still need configuration. No distributed limiter,
  Redis or workers are required. OS file locking currently targets macOS/Linux.
- Existing retrieved-context citations and the coverage heuristic are retained;
  citation precision, real financial accuracy, prompt-injection resistance and
  numeric accounting edge cases are not newly proven by these fixture tests.
  Claim verification, temporal facts and retrieval evaluation belong to later phases.
- Old cache/index files remain on disk and are not migrated or trusted as v2 indices.
  First live use rebuilds the versioned artifacts. Snapshot retention/garbage collection
  remains a manual operational task; no background job or historical backfill is added.
- Required existing runtime packages are now pinned in `requirements.txt`: OpenAI,
  FAISS CPU, BeautifulSoup, ReportLab and HTTPX. Configuration examples contain no keys.
  Basic secret-pattern and tracked-env checks found no real keys in project sources;
  no comprehensive historical secret scan is claimed.
- Generated virtualenv, bytecode and `.DS_Store` were removed from Git tracking, with
  files kept on disk and history untouched. The ignore filename is now `.gitignore`.

Modified areas: backend orchestration, telemetry/config/pricing, HTTP/model clients,
cache/ingestion/index/retrieval, report schema, minimal frontend API/PDF/evidence wiring,
fixtures/tests/benchmark CLIs, requirements, environment examples, README and this report.
No database migration, additional service, deployment, or paid execution is required.

**Phase 2 has not started and requires the user's approval.**
