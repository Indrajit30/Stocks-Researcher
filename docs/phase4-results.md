# Phase 4: local operations, progress and evaluation

Branch: `phase-4-production-readiness`, based on Phase 3 commit `0d00bd9`.
The local implementation is complete. Live issuer-quality and latency acceptance
remain unproven; this is not approval for an external multi-user deployment.
Phase 5 has not started. No paid research calls or external publication occurred.

## Changes and compatibility

Standard reports retain the existing fixed workflow, retrieval/model defaults,
sections and snapshot PDF. `/equity_report`, `/research` and existing financial/
filing endpoints remain available. The UI now submits jobs so it can show actual
stages without keeping one synchronous request open. It offers standard report
and custom research views, standard/deep research budgets, explicit dates, source
snippets/links, claim status, partial/errors, source freshness and cited PDFs.

The job API and SQLite catalog are additive. No Redis/Celery, SQL server, new
core Python runtime dependency, trading integration or MCP server was added.
Optional OpenTelemetry packages are separate. Production dependencies have a
complete `requirements.lock`; all prior direct Python pins were preserved, with
seven transitive pins added from the verified Linux container environment.

Security updates move the frontend to Vite 8.4.6, React Router 7.18.8 and Zod
4.6.7 with compatible resolver/SWC packages. React 18 and the app's route/view
structure remain. Node **22.18+** is now required; CI/container use 22.22.0.
The incompatible development-only Lovable tagging plugin and unused typography
plugin were removed. Existing visual components/styles were retained. Three
pre-existing lint errors and CSS import ordering were fixed. The final dependency
audit found zero advisories at the recorded run, versus 24 before updates;
this does not establish that all dependencies or OS images are vulnerability-free.

## Job API

```bash
curl -s http://127.0.0.1:8000/research/jobs \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: example_research_001' \
  -d '{"kind":"research","research":{
    "ticker":"MSFT","question":"What was quarterly revenue?",
    "metric":"revenue","period":"quarter","period_end":"2025-03-31",
    "as_of":"2025-05-15","limits":{"max_model_calls":0}
  }}'

# Replace JOB_ID with the returned id. Add Authorization if configured.
curl -N http://127.0.0.1:8000/research/jobs/JOB_ID/events
curl -N -H 'Last-Event-ID: 5' http://127.0.0.1:8000/research/jobs/JOB_ID/events
curl -s http://127.0.0.1:8000/research/jobs/JOB_ID
curl -X DELETE http://127.0.0.1:8000/research/jobs/JOB_ID

# Existing report workflow in a job:
curl -s http://127.0.0.1:8000/research/jobs \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: example_report_001' \
  -d '{"kind":"report","ticker":"MSFT","refresh":false,"reindex":false}'
```

Submissions return HTTP 202 with job ID, status, sequence, expiry and worker request
ID. Status includes the full final result when available. The `final` SSE event
points to that status/result resource, avoiding another report generation. Events
have monotonic sequence numbers, stage/status, timestamp and job ID; types are
`stage`, `section`, `error`, `final`, with comment heartbeats every ten seconds.
Resume via `Last-Event-ID` or `?after=`. Invalid/ahead cursors fail explicitly.

Verified research claim events identify support status. Legacy RAG section events
are explicitly **provisional**; the UI lists their completion and renders the full
report when final. It never presents a provisional section as verified. No fake
percentage, estimated remaining time, model thought process or reasoning stream is
shown. An exact quote establishes fidelity to a source, not relevance/truth.

Disconnecting the SSE view leaves the job running. The UI resumes the existing job
after transport failure, including when both SSE and status briefly fail, without
resubmitting research. It exposes an explicit cancel/reconnect control. Cancellation
stops scheduling cooperatively; already in-flight SDK/native calls may run until
their provider timeout. Late results cannot overwrite cancelled terminal jobs.

`Idempotency-Key` is scoped to the workspace owner and retained job lifetime.
The same key and identical body returns the existing job; a changed body gives
409. No key/new key intentionally permits another run. The UI retains a submission
key after an uncertain POST failure. Stream retries never create a job. Retrying
only individual failed report branches is not exposed: source/index caches are
reused, but a new report job can regenerate successful branches. Custom research
retains its existing targeted corrective loop.

## Persistence, limits and recovery

`data/jobs.sqlite3` stores status, final JSON results and ordered events using WAL
transactions and closed per-operation connections. It stores hashes of requests
for deduplication, not raw prompts. Source excerpts/generated results are retained
as intended job data. Job history is capped at 500 progress events plus the terminal
event. Defaults are 1,000 retained jobs, 24-hour TTL and 16 simultaneous SSE views.
Expiry is enforced on read/submit and removes event/result records lazily; idle
files are not a background secure-erasure service. Report/research snapshot caches
have their separate existing retention behavior; job expiry does not erase them.

Jobs share the existing admission semaphore and bounded orchestrator/branch pools.
At capacity submissions return 503/Retry-After rather than growing an unbounded
queue. A filesystem lock enforces **one backend process per data volume**. A second
process fails job readiness. Restarted queued/running records become failed with
`WorkerRestart`; they are never automatically reexecuted or charged again. Complete
results survive restart. This is a local worker/catalog, not a durable distributed
queue. No automatic migration beyond creating the additive catalog is required.

Existing per-request deadline/model/token/spend limits still apply, including
90-second standard and 180-second deep research defaults. See
[Phase 3 limits](phase3-results.md). There is no new model upgrade or cache policy.
`REPORT_VERIFY_CLAIMS`, STRONG routing and exact draft caching retain their defaults
(verification opt-in, STRONG disabled, exact draft cache disabled).

## Access, telemetry and containers

`API_AUTH_TOKEN` optionally requires a Bearer workspace key of at least 32
characters for all data routes, streams, PDFs, docs and metrics. Health/readiness
remain probe endpoints. The browser keeps the key in tab memory only and sends it
as a header, including when downloading a PDF. It is never in a URL, local storage
or `VITE_*` build setting. Owner checks apply to job reads/streams/cancellation.
Rotating the key revokes old job-owner access. This is shared-workspace auth;
there are no individual users, tenant isolation, SSO or per-user billing quotas.

CORS uses explicit origins (default local Vite origins; `.env.example` also lists
the local container UI); wildcard origins are rejected. Default fixed-window
limits are 120 HTTP requests/minute and 12 expensive submissions/requests/minute
per workspace, or direct peer address when unauthenticated. Forwarded client IPs
are not trusted. An edge proxy needs its own trusted client-IP policy for external
use. POST bodies require Content-Length and are limited to 32 KiB. Validation and
unexpected errors are safe, with request IDs; no raw provider exception/input is
echoed. Auth/rate errors receive readable CORS headers for allowed clients.

`/health` is liveness; `/ready` checks pricing metadata, writable cache storage and
the job catalog/worker lock without provider calls. Readiness does not verify API
keys, account/model availability, licensing or provider subscriptions. `/metrics`
returns bounded process counters for HTTP status, token/cost usage, missing usage,
cache outcomes, job status and supported/unresolved claim checks. These counters
reset on restart; claim support counters are not accuracy scores. Structured JSON
traces include request IDs, stage durations and model usage. Submission traces link
to the worker request ID. Prompts, documents, keys and identities are excluded from
operational traces by default; source data remains in the intentional result store.

Optional metadata-only OpenTelemetry:

```bash
pip install -r requirements.lock -r requirements-observability.txt
python -B scripts/check_observability.py
# In .env, only after choosing an authorized collector:
# OTEL_ENABLED=true
# OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://127.0.0.1:4318/v1/traces
```

No collector is contacted by default. The integration uses an explicit metadata
allowlist and bounded batch queue, not automatic LLM/HTTP instrumentation. Version
1.39.1 was selected to retain protobuf <7 compatibility with the existing Streamlit
pin; the newest exporter conflicted with that constraint. A real SDK in-memory
export test passed. Remote collector delivery/authentication was not exercised.
Reference: [OpenTelemetry Python instrumentation](https://opentelemetry.io/docs/languages/python/instrumentation/).
The optional SDK is not included in the default container image; enabling export
in a container requires an image installing both requirements files. The environment
flag alone does not install packages. Default containers use local JSON traces.

Docker builds use Python 3.12.12, Node 22.22.0 and an unprivileged Nginx image.
Compose binds UI/API to loopback, retains `data` in a named volume, uses read-only
roots with temporary `/tmp`, no-new-privileges and CPU/memory/process limits.
The proxy disables SSE buffering and allows 240-second reads. Both images build;
backend non-root/read-only/no-network readiness and frontend `nginx -t` smoke
checks passed. No stack was published externally. Back up the data volume as a
unit, including SQLite WAL files, before moving it. Do not share it between service
processes. Enable auth and an appropriate TLS/edge policy before any public use;
external deployment is outside this phase's performed actions.

## Evaluation method and results

`evals/phase4_heldout.json` is an authored synthetic corpus with one development
company/document and twelve held-out questions from a different issuer plus
negative scope cases. It covers quarterly tables, calculations/comparisons,
risks/liquidity, news, missing facts, wrong companies, amendments and as-of dates.
Existing tests also exercise same-day conflicts and injected content. Expected
numbers, units, periods, evidence IDs and labels are saved. No Phase 2/3 corpus or
answer values were reused. The toy embeddings are hashed token vectors, not real
semantic embeddings. Labels were authored during implementation, not independently
human-adjudicated. Functional adapter errors were corrected during runner bring-up;
no retrieval weights, model prompt or thresholds were tuned to these scores.

The matched ablation executes the tracked original summary helper from `e3389a3`
(shared current LLM interface/prepared index), current fixed dense generation,
hybrid with the same generation prompt, filing-only verification with a bounded
corrective pass available, and the bounded graph with typed financial/news tools.
All receive the same eligible source corpus/questions, with scope filters applied
before ranking. All fixed generation uses the same controlled source-parsing stub;
gold answers never enter the stub. V3/V4 need structured claim prompts, so they
are architectural comparisons, not isolated retrieval experiments. V4 can bypass
generation for typed numeric answers. Reference retrieval scores for V4 do not
measure typed-fact tool coverage. The no-local-reranker case is explicitly recorded
as a dense fallback, not as a successful reranker run.

| Mode | Correct / 12 | Recall@6 | MRR | nDCG | Citation precision | Unsupported published claims | Model attempts | Synthetic cost |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| V1 original helper / dense | 4 | 0.778 | 0.389 | 0.471 | 0.150 | 60.0% | 10 | $0.00210 |
| V1.1 fixed / dense | 4 | 0.778 | 0.389 | 0.471 | 0.150 | 60.0% | 10 | $0.00210 |
| V2 hybrid | 8 | 0.944 | 0.861 | 0.855 | 0.183 | 20.0% | 10 | $0.00210 |
| V3 filing verification | 5 | 0.944 | 0.861 | 0.855 | 0.700 | 30.0% | 12 | $0.00252 |
| V4 bounded graph | 12 | 0.944 | 0.861 | 0.855 | 1.000 | 0.0% | 3 | $0.00063 |
| Reranker unavailable / dense fallback | 4 | 0.778 | 0.389 | 0.471 | 0.150 | 60.0% | 10 | $0.00210 |

The complete artifact also records numeric/qualitative accuracy, citation coverage,
abstention/failure, individual timings, usage/cost and cache outcomes. Numeric
correctness requires every expected value with matching unit/period, no extras,
and tolerance `max(1e-6, abs(expected)*1e-4)` (0.01% relative). Empty/missing expected
values are scored through correct abstention, not as numeric successes. Qualitative
correctness/support uses the authored relevant-source/quote labels. Citation
precision is relevant cited references/all cited references; coverage is published
claims with references/all published claims. Coverage alone does not prove support.
Unsupported rate counts published claims failing the authored support checks;
case accuracy also counts correct abstention on the three unanswerable cases.
Recall@6/MRR/nDCG use binary relevant evidence, omit no-gold questions and deduplicate
IDs. nDCG discounts rank with log2. The amendment/period comparison retrieval
reference retains the requested current-period filter, so prior-period reference
recall is limited; the typed comparison tool can still retrieve both periods.

The bounded graph passes all twelve fixtures, including three correct abstentions;
its 95% Wilson interval for case accuracy is approximately 75.8–100%, even before
accounting for authored labels and mocks. This is not a production correctness
estimate. Filing-only verification performs worse than hybrid answer generation
on case accuracy and can publish a faithful but irrelevant quote; this regression
is retained in the report. No real LLM judge was evaluated against independent
human labels. `human_judge_agreement` is explicitly not run. A blinded local review
template is available through `--review-template`, rather than inventing reviewer
agreement. Real issuer QA, question relevance and judge calibration remain open.

FinanceBench's publisher lists [CC BY-NC 4.0](https://huggingface.co/datasets/PatronusAI/financebench).
The [upstream annotations](https://github.com/patronus-ai/financebench) were inspected
and a three-record subset was imported locally with attribution, original evidence
and a source hash, using an explicit noncommercial acknowledgement. It covers 3M,
Amcor and Microsoft. The importer and licensing metadata are reproducible; the
licensed data is ignored under `evals/local/`, not bundled as product/CI data.
The artifact verifies annotation/evidence availability only. Full source PDFs and
real embeddings/generation were not run, so **FinanceBench accuracy is not scored**.
Do not claim a full-corpus retrieval result from gold evidence strings alone.

```bash
python -B scripts/eval_phase4.py --rerank --output docs/benchmarks/phase4-evaluation.json
# Use only an authorized local copy of the upstream public JSONL:
python -B scripts/import_financebench.py /path/to/financebench_open_source.jsonl \
  --acknowledge-noncommercial \
  --ids financebench_id_03029 financebench_id_03882 financebench_id_04700 \
  --output evals/local/financebench-subset.json
python -B scripts/eval_phase4.py --rerank \
  --financebench evals/local/financebench-subset.json \
  --review-template evals/local/phase4-review.json \
  --output docs/benchmarks/phase4-evaluation.json
```

FinanceBench attribution: Islam, Kannappan, Kiela, Qian, Scherrer and Vidgen (2023),
*FinanceBench: A New Benchmark for Financial Question Answering*, arXiv:2311.11944.
No confidential documents are sent to an external evaluator.

## Performance and cost

Standard-report before/after measurements use three tickers × three repeats,
synthetic filing/provider responses, the same baseline models and dense retrieval,
20 ms provider delay, and cache scenarios from Phase 1. The before artifact was
recorded on Phase 3 before starting Phase 4. No report planner was added.

| Scenario | Before Phase 4 median | After Phase 4 median |
|---|---:|---:|
| Cold ingestion | 241.007 ms | 245.343 ms |
| Warm index, report miss | 159.342 ms | 159.820 ms |
| Full report cache hit | 3.517 ms | 4.406 ms |

The full cache-hit median rose by 0.889 ms in this run; cold/warm medians also rose slightly. These small samples do not isolate the cause or establish a production regression. Provider/generation call counts remain unchanged.

The original Phase 1 fixture baseline recorded 662.665 ms cold and 639.858 ms warm,
with 15 generation calls/two executive summaries versus the current 14/one. Its
complete cache hit was 0.763 ms and did not recheck source freshness; the newer
full-hit path does source freshness checks. These are local controlled fixtures,
not the stated real 3–4 minute workload. No live speedup percentage is claimed.

The job benchmark runs 100 sequential warm typed-fact jobs with no models or
network. Times measure the worker/SQLite path, not browser/SSE transport.

| Local job/store measurement | Median (n=100) | p95 |
|---|---:|---:|
| Job accepted | 1.562 ms | 2.124 ms |
| First queued event persisted | 0.054 ms | 0.084 ms |
| First supported claim event | 6.843 ms | 8.957 ms |
| Final event persisted | 7.879 ms | 9.869 ms |
| Completion observed by polling | 10.116 ms | 11.430 ms |

All 100 complete. p95 uses nearest rank only at n>=100; repeated local samples are
correlated and do not establish production tail latency. A supported claim event
precedes final source-ledger availability; the UI waits for the full result.
TTFT is null because no model tokens were streamed. No p95 is claimed for the
twelve-question quality set or nine-report scenarios. All measurements used
Python 3.12.2 on macOS 14.5 arm64; artifacts include source/fixture hashes.
Estimated evaluation costs are synthetic provider usage, with **actual cost $0**.

An existing opt-in live benchmark remains capped and stops after a partial result:

```bash
# Run only after explicitly approving live provider use and configuring keys.
python -B scripts/benchmark_live.py --live --ticker MSFT --max-cost-usd 0.05 \
  --output data/evals/phase4-live-report.json
# Optional public authored-corpus embedding evaluation under its own cap:
python -B scripts/eval_phase2.py --live-embeddings --max-cost-usd 0.01 \
  --output data/evals/phase4-live-embeddings.json
```

Those commands were not run. Caps estimate OpenAI spend, including conservative
unknown-usage reservations; FMP/news fees are excluded. A $0.05 cap can produce a
partial/abstained report instead of a completed benchmark. There is no current
actual issuer-quality baseline from which to set a justified cost/quality threshold.

Recorded artifacts: [report before](benchmarks/phase4-report-baseline.json),
[report after](benchmarks/phase4-report-results.json),
[job latency](benchmarks/phase4-jobs.json),
[held-out ablation](benchmarks/phase4-evaluation.json), and
[operations checks](benchmarks/phase4-operations.json).

## Validation and remaining gates

101 backend tests pass (87 existing plus 14 Phase 4 checks), including replay/
cursors, heartbeat/disconnect, duplicate keys, restart/expiry, cancellation/late
results, storage/stream/admission limits, auth/owner checks, CORS, validation,
rate limits, safe errors, PDF/legacy contracts and second-process exclusion.
Three frontend parser tests and three real-Chrome browser tests pass. Browser tests
cover one submission across reconnect, simultaneous network failures, evidence and
PDF UI, partial standard reports, verification labels and mobile overflow.
Frontend lint has zero errors/seven existing refresh warnings; both TypeScript
projects and production build pass. Python dependency checks and source parsing
pass. The two containers build and smoke checks pass. CI is configured but has not
yet executed on GitHub. No deployment, live subscription check or paid model run
was performed.

Remaining limits: one local workspace/process, cooperative cancellation, lazy
retention cleanup, no per-user quota/auth system, no branch-only report retry UI,
no remote OTLP delivery test, and no independently reviewed real issuer evaluation.
Default dense retrieval, report verification off and STRONG disabled are retained
until real quality/latency evidence justifies changing them. The public-deployment
acceptance gate remains open. Review Phase 4 before authorizing Phase 5.
