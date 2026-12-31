# Phase 5, increment 1: local read-only MCP

Branch: `phase-5-local-mcp`, based on Phase 4 commit `21be288`.
This completes **5.1, the local MCP interface**, with the numeric comparison service
needed by `compare_companies`. It does not complete every optional Phase 5 feature.
Phase 4's live latency/issuer-quality gates remain open; this increment does not
assert they passed. No paid research calls, external deployment or notifications
occurred.

## Setup and interface

The server uses the official Python MCP SDK **2.4.1** over **stdio**, verified against
the official [tool/structured output documentation](https://py.sdk.modelcontextprotocol.io/servers/tools/),
[transport documentation](https://py.sdk.modelcontextprotocol.io/run/) and
[release metadata](https://pypi.org/project/mcp/2.4.1/).
It advertises six tools with Pydantic input and structured output schemas:

| Tool | Default behavior | Additional explicit opt-in |
|---|---|---|
| `get_company_profile` | Fresh cached current profile with provenance | Refresh through existing FMP provider |
| `get_financial_metrics` | Up to four cached SEC metrics with arithmetic proofs | Refresh SEC facts first |
| `search_filings` | Lexical search over checksummed cached chunks | Existing dense/hybrid retrieval, including embeddings when needed |
| `compare_companies` | Two to four issuers, up to three metrics, cited differences | Refresh underlying facts first |
| `analyze_financial_risks` | Cited evidence only; `analysis=null` | Existing bounded research graph with `generate=true` |
| `generate_equity_report` | Exact immutable `report_id` snapshot | Existing fixed report workflow with `generate=true` |

No arbitrary SQL, URLs, paths, execution or trading tools are exposed. Missing data
returns unknown/partial instead of silently fetching. Tool-envelope `complete`
means the operation returned data, not that every report claim is verified. Legacy
verification metadata, including `enabled=false`, remains intact. Read-only hints
are host annotations; server policy enforces access. Explicit refresh/generation
can write derived local caches.

Use a separate Python 3.12 environment:

```bash
python3.12 -m venv .venv-mcp
.venv-mcp/bin/python -m pip install -r requirements-mcp.lock
.venv-mcp/bin/python -m pip check
MCP_ENABLED=true .venv-mcp/bin/python -B scripts/run_mcp.py
```

The last command waits for a host on stdin. While serving, stdout is protocol only;
logs use stderr. The application entry point accepts no transport switch and opens
no HTTP port. Discovery and available cached data need no provider keys. Blank
caches return unknown. The absolute-path launcher resolves the repository root
independently of the host's working directory.

Adapt [the example client configuration](mcp-client.example.json), replacing both
absolute paths. Host-specific placement/approval controls vary; no client settings
were modified automatically. Keep provider credentials in the private repository
`.env`/environment, not tool arguments or client JSON.

SDK v2's `httpx2` requires newer IDNA than the API's `idna==3.11`. The separate
fully pinned MCP profile uses `idna==3.22`, preserving all other existing API pins
and adding the SDK/transitive dependencies. `httpx2` coexists with `httpx==0.28.1`;
`opentelemetry-api==1.39.1` remains compatible with the optional Phase 4 exporter.
`requirements-mcp.txt` records resolution inputs. **Install `requirements-mcp.lock`
in its own environment; do not combine both full locks.** The API lock, existing
environment and default container profile were not upgraded.

## Tool calls and evidence

All tools take one `request` object. For example:

```json
{
  "name": "get_financial_metrics",
  "arguments": {
    "request": {
      "ticker": "MSFT", "metrics": ["revenue", "free_cash_flow"],
      "period": "quarter", "period_end": "2025-03-31",
      "as_of": "2025-05-15", "currency": "USD"
    }
  }
}
```

This queries available local facts; it does not assert this repository contains
those actual issuer filings. Results carry value/unit, actual reporting dates,
definitions, source URLs/accessions, evidence IDs and calculation inputs. The
service reuses `ResearchTools`, its calculation DAG and claim verifier, injecting
read-only `FactStore.metric` for cached mode. Arithmetic is never delegated to an LLM.

`compare_companies` accepts a `companies` array of `{ticker, period_end}`, a shared
`period`, `metrics`, `as_of` and currency. Supported values must have identical
**actual start/end dates**, units/currency and disclosed concept sets, and distinct
issuer CIKs, before subtraction. Decimal differences use `right_minus_base` and
cite both root evidence IDs. Missing facts, fiscal/calendar differences, different
tags, unknown currency or two tickers for one issuer are explicitly noncomparable,
with no difference. No FX conversion, fiscal date imputation, peer selection,
ranking or investment recommendation is added. Matching accounting/date checks
does not prove economic comparability. Alternative revenue tags are conservatively
noncomparable even when an analyst could reconcile them.

Cached filing search reuses BM25 and company/as-of/period/section filters, verifies
manifest/chunk identity and checksums, deduplicates evidence and checks acceptance
timestamps. It reads current parser/chunker versions, never deserializes an index,
embeds a missing query or downloads a reranker. Results explicitly say
`mode=bm25_cached` and warn about the offline lexical path, even if dense/hybrid was
requested. Bounds: 512 index directories, 8 MB per chunk file, 5,000 aggregate
chunks, plus history/top-k/context limits. Invalid/oversized files are skipped or
return unknown/error. Oversized table chunks are omitted whole, not cut into
unsupported rows. Distinct cached content versions sharing a form/date are omitted
as ambiguous instead of ordering hashes as if they were dates; this can also omit
legitimate same-day filings conservatively. Live-enabled search delegates to the
existing retrieval service.

Profiles exclude market cap and unperiodized financial figures. Historical profiles,
stale snapshots and future availability timestamps are unknown. A copied cache file
cannot make old snapshot metadata fresh. Existing local-date requests and UTC source
availability rules remain: around a date boundary, a profile can conservatively be
unavailable. Report snapshots require the exact ticker and hash-shaped report ID;
they preserve displayed content/status and never regenerate or refresh sources.
Use the existing UI/API for the matching PDF.

## Policy and operational limits

| Setting | Default |
|---|---:|
| `MCP_ENABLED` | false |
| `MCP_ALLOW_LIVE` | false |
| `MCP_ALLOW_GENERATION` | false |
| `MCP_TIMEOUT_SECONDS` | 180 |
| `MCP_MAX_MODEL_CALLS` | 24 |
| `MCP_MAX_COST_USD` | $0.05 per call |
| `MCP_SESSION_COST_USD` | $0.25 per server process |
| `MCP_REQUESTS_PER_MINUTE` | 30 validated calls |
| `MCP_MAX_OUTPUT_BYTES` | 1,000,000 data payload bytes |

Live access permits source requests and possible embedding costs. Model generation
requires both server flags plus a tool's `generate=true`; enabling generation alone
is invalid. No live opt-in was used during implementation. Existing global model,
token, HTTP and graph limits still apply. Nested research budgets now take the
minimum of outer/requested caps; they cannot renew a zero-model-call, time, cost
or correction limit. Numeric lookups never request generation.

Calls share bounded worker/admission pools. Capacity/rate failures are safe data.
Cancellation/deadlines stop scheduling cooperatively, retaining capacity until the
worker finishes; SDK/native calls cannot be forcibly recalled. Session spend
reservations cover concurrent calls and conservative unknown usage and reset on
process restart. Caps estimate server OpenAI spend, excluding FMP/news fees and
the host's own model costs. Separate processes have separate budgets/provider
limiters; these are not account-wide quotas. Concurrent live workers need a shared
provider-rate design before broader use.

The output bound excludes metadata and MCP compatibility text/structured-content
duplication. Oversized results are omitted explicitly; use narrower searches or
the existing report/PDF API for large results. Unknown fields and malformed scopes
are rejected before dispatch without echoing values, secrets or raw exceptions.
Excerpts are untrusted data and cannot authorize tools or change policy. Traces
reuse metadata-only request IDs, durations and usage. Process-lifetime job locks
now close cleanly at exit; the SDK environment exposed previous exit-time resource
warnings from those locks.

Stdio trusts the launching **OS user/local workspace**. `API_AUTH_TOKEN` protects
HTTP, not stdio. No MCP HTTP route is mounted in FastAPI. Remote transport, OAuth,
multi-user isolation and publication require a separately requested increment and
security review; do not expose the SDK object directly on a port based on this work.

## Tests and measured results

The API environment runs 121 backend checks with three optional protocol checks
skipped. The separate MCP profile passes all **121**, including all 101 prior checks.
New tests cover scoped proofs, date/concept/issuer comparability, missing facts and
currency, cached search corruption/bounds, source injection, generation denial,
profile freshness, snapshot reuse, malicious fields, outer caps, session spend,
rate/output limits, cancellation/deadlines and safe errors. A real SDK subprocess
session discovers schemas, calls lookup/comparison tools, receives safe errors,
verifies disabled generation and shuts down. Production-entry-point discovery also
works from another directory with keys blank. HTTP transport arguments are rejected.

Both Python dependency checks pass. Frontend build/application TypeScript checks
pass, with no frontend changes. A separate MCP CI job installs the optional profile
and runs the backend suite; GitHub execution remains pending. No default container
dependency change is needed.

| Local protocol measurement | Result |
|---|---:|
| Initialize fixture server (one observation) | 592.595 ms |
| Warm numeric lookup median (n=20) | 1.810 ms |
| Expected fixture values returned | 20/20 |
| Model attempts / actual provider calls | 0 / 0 |

The benchmark uses the actual SDK/stdin/stdout transport and a private temporary
fixture DB. All 20 expected numeric values have the correct fixture unit and
evidence, zero model attempts and **actual cost $0**. This verifies transport/proof
behavior, not real issuer/model quality. One startup includes imports/fixture
seeding; no p95 is reported for 20 sequential calls. Environment: Python 3.12.2,
macOS 14.5 arm64. Artifacts record SDK, dependency/source and fixture hashes.

| Report scenario | Before increment | After increment |
|---|---:|---:|
| Cold ingestion | 246.377 ms | 245.375 ms |
| Warm index, report miss | 163.605 ms | 160.335 ms |
| Full report cache hit | 4.082 ms | 3.711 ms |

Standard-report measurements retain three tickers × three repeats, dense retrieval,
the same model and 20 ms synthetic provider delay. Counts remain 14 generation
calls/one executive synthesis, two cold embedding requests/zero on warm index.
The normal report route never imports the MCP adapter. Small median differences
are local fixture variation, not a claimed live improvement or production regression.
The full suites preserve report/PDF contracts.

```bash
python -B -m unittest discover -s tests -q
.venv-mcp/bin/python -B -m unittest discover -s tests -q
.venv-mcp/bin/python -B scripts/benchmark_mcp.py --samples 20 \
  --output docs/benchmarks/phase5-mcp.json
python -B scripts/benchmark_phase1.py --label phase5-local-mcp \
  --output docs/benchmarks/phase5-report-results.json
```

Artifacts: [report before](benchmarks/phase5-report-baseline.json),
[report after](benchmarks/phase5-report-results.json),
[MCP protocol benchmark](benchmarks/phase5-mcp.json).

## Remaining scope

The comparative UI/API view beyond MCP, authorized transcript ingestion/change
analysis, opt-in watchlists/notifications and optional retrieval experiments have
not started. No transcript provider, external alert delivery, GraphRAG/RAPTOR/HyDE,
fine-tuning or multimodal model was added speculatively. Existing filing section
comparisons remain available. Further optional features should be separate changes.

Phase 4's live benchmark, independent issuer/judge review and real FinanceBench
corpus evaluation remain open. Real provider behavior, paid MCP generation and
third-party desktop host configuration were not exercised. Review the local MCP
increment before the next optional feature or remote exposure.
