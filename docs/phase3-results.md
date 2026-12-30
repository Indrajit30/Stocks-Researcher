# Phase 3: bounded research and claim verification

Implemented on `phase-3-bounded-research`, based on Phase 2 commit `213e41d`.
Phase 4 has not started. Existing standard report orchestration remains fixed;
custom research uses an explicit bounded state machine without a new graph dependency.
No core dependencies were added.

## Behavior and API

`POST /research` accepts a ticker, question, optional company name/CIK, as-of date,
standard/deep mode and optional explicit financial periods. A ticker is required
for execution; ambiguous identities, mismatched names and missing material periods
return `clarification_required`, rather than guessing a fiscal calendar.

```bash
curl -s http://localhost:8000/research -H 'Content-Type: application/json' -d '{
  "ticker": "MSFT", "question": "What was quarterly revenue?",
  "as_of": "2025-05-15", "metric": "revenue", "period": "quarter",
  "period_end": "2025-03-31", "limits": {"max_model_calls": 0}
}'

curl -s http://localhost:8000/research -H 'Content-Type: application/json' -d '{
  "ticker": "MSFT", "question": "What risks does the filing describe?",
  "as_of": "2025-05-15", "mode": "deep"
}'
```

The first request uses typed SEC facts and deterministic arithmetic, without
generation or embeddings. Providers may still require network access on cache
misses. The second can make paid model/embedding calls within its budget.

The graph validates scope, plans, collects bounded parallel evidence, synthesizes,
verifies, corrects only failed claims and finalizes. The seven predefined read-only
tools cover filing search, financial facts, period comparisons, ratios, news,
filing section comparisons and current profiles. Typed arguments are checked
before dispatch. Ratio inputs reference prior task results, never arbitrary numbers.
Tool failures are safe structured data. Documents cannot select tools or alter
budgets. Public stages, outcomes, evidence and usage are returned; private model
reasoning is never requested or exposed.

Responses include claim-specific evidence IDs, source URLs/snippets, dates,
accessions where available, typed numbers, status/reason codes, tool outcomes,
correction count and telemetry. Partial or unresolved results are explicit.
`GET /research/{research_id}.pdf?ticker=MSFT` renders the immutable snapshot,
including each supported claim's evidence and calculation inputs, without rerunning
research. Snapshot content hashes and ticker scope are checked on read.

## Verification and limits

The canonical evidence ledger checks company/CIK, availability date, SEC acceptance
timestamp, period and identifier collisions. Numeric verification checks source
concepts, units, current/prior periods, reconciled revisions and independently
recomputed calculation graphs. Same-day conflicting disclosures remain unresolved;
both sources are retained. Published numeric prose is rendered from verified fields.
Missing evidence, mismatched values and unresolved contradictions are omitted.
Predictions and interpretations are not promoted to verified facts.

Qualitative verification uses exact quote matching and a fallible FAST model judge.
A judge verdict plus a real quote cannot prove a proposed paraphrase. Accepted
qualitative judgments therefore publish the matched source excerpt, with only its
matching evidence IDs, rather than the paraphrase. This establishes quote fidelity,
not truth, completeness or relevance. Instruction-like excerpts are conservatively
rejected; this can also reject benign source text. This is application-level
corrective verification, not a trained Self-RAG model.

`REPORT_VERIFY_CLAIMS=false` preserves existing report behavior by default.
Enabling it adds conservative claim verification to the existing fixed workflow,
without planning. Legacy FMP metrics lack the necessary typed period/unit evidence
ledger and are cleared in that verified view, as is untraceable market cap. Numeric
narratives that cannot be proved are redacted. Those reports are explicitly partial
and are not cached as successful complete reports. This opt-in has a substantial
usefulness trade-off; it is not a validated replacement for the default report.

| Limit | Standard custom research | Deep research |
|---|---:|---:|
| Wall time | 90 seconds | 180 seconds |
| Model attempts | 6 | 10 |
| Logical tool calls | 8 | 12 |
| Tokens | 250,000 | 500,000 |
| Estimated OpenAI spend | $0.10 | $0.25 |
| Correction rounds | 1 | 2 |

These defaults live in `backend/services/research_budget.py`. Request `limits`
can only lower them; global `REPORT_*` limits apply as an additional minimum.
Logical tools are distinct from underlying HTTP calls (global default 40).
`RESEARCH_MAX_FANOUT=4`, capped by the worker count, limits branches. Plans have
at most eight tasks. Structured responses allow one schema repair; transient
provider retries retain their separate configured cap (default one), with every
attempt accounted for. Token reservations conservatively bound UTF-8 input bytes,
schema and output allowance until actual usage arrives. Unknown usage remains
marked missing/estimated. Third-party API fees and local compute are not priced
when provider costs are unknown.

Deadlines/disconnects stop scheduling and return abstention where applicable.
Cancellation is cooperative: an in-flight SDK/native call can continue until its
provider timeout. No cancelled/expired research snapshot is published.

## Model roles and caching

FAST handles planning/judging; BALANCED handles synthesis. Both default to the
existing `gpt-4o-mini` baseline. STRONG is disabled unless explicitly configured;
escalation requires failed verification/schema/contradiction and newly retrieved
evidence, never self-reported confidence. Capabilities and prices must be reviewed
before an unrecognized model ID is accepted.

| Model | Input / cached input / output per million tokens | Configuration |
|---|---|---|
| gpt-4o-mini | $0.15 / $0.075 / $0.60 | Existing deprecated baseline; temperature 0.2 |
| gpt-5.2 | $1.75 / $0.175 / $14.00 | Optional STRONG; reasoning effort `none` |

Metadata was checked against the official [mini model page](https://developers.openai.com/api/docs/models/gpt-4o-mini),
[GPT-5.2 model page](https://developers.openai.com/api/docs/models/gpt-5.2) and
[structured outputs guide](https://developers.openai.com/api/docs/guides/structured-outputs)
on December 30, 2026. Account availability, live latency and comparative quality
were **not** tested; no claim is made that the optional model meets the quality/cost
gate. The default baseline is retained pending that evaluation.

Structured calls use provider JSON schema plus server-side Pydantic validation.
Stable system/schema prefixes and `prompt_cache_key` support provider caching;
only returned cached-token usage earns the cached rate. There is no padding or
guaranteed cache hit. See the [prompt caching guide](https://developers.openai.com/api/docs/guides/prompt-caching).
The optional exact draft cache (`RESEARCH_EXACT_CACHE=false`, five-minute TTL)
binds exact intent, evidence payload, company/dates, model/profile, prompt/schema
and local-workspace permission scope. Cached drafts are reverified. It assumes
one trusted local workspace and is unsuitable as tenant isolation. No semantic
cache, Batch interactive calls or fine-tuning was added.

## Offline measurements

Artifacts include backend source hashes, fixture identities, models, pricing
versions and actual API cost. Both experiments made **zero real API calls; actual
cost was $0**. Synthetic tokens/costs are controlled fixture values, not billing.

The standard-report benchmark used three tickers, three repeats each (nine samples
per scenario), with 20 ms synthetic provider delays. The before artifact was
recorded on Phase 2 before implementation. Medians:

| Scenario | Before Phase 3 | After Phase 3 |
|---|---:|---:|
| Cold ingestion | 241.978 ms | 237.326 ms |
| Warm index, report cache miss | 162.844 ms | 162.520 ms |
| Full report cache hit | 3.376 ms | 2.479 ms |

These small differences are local scheduling/cache noise, not a production speedup
claim. Standard reports still make 14 generation calls, one executive synthesis,
two cold embedding requests or zero with a warm index. There are no planner calls.
The full report cache hit makes no provider calls.

The research ablation runs 16 authored adversarial cases, including arithmetic,
units, revisions/conflicts, missing evidence, false citations, document injection,
schema failure, refusal and a deliberately wrong judge. All provider responses and
labels are scripted. The fixed-generation baseline uses the same rule-selected
tools but always generates; the adaptive baseline bypasses generation for typed
numeric answers. These are matched offline ablations, not the full old report or
public verification-bypass modes.

| Mode | Correct cases / 16 | Unsupported published claims | Answerable cases answered correctly | Abstentions | Model attempts | Synthetic estimated cost |
|---|---:|---:|---:|---:|---:|---:|
| Fixed generation | 3 | 11/14 (78.6%) | 3/12 (25%) | 2 | 17 | $0.00357 |
| Adaptive tools without verification | 9 | 5/11 (45.5%) | 6/12 (50%) | 5 | 10 | $0.00210 |
| Bounded verified research | 12 | 0/8 (0%) | 8/12 (66.7%) | 8 | 18 | $0.00378 |

The verified mode correctly abstains on four unanswerable cases, but also fails to
answer four answerable cases. It uses more model attempts/cost than the adaptive
baseline. Zero unsupported claims applies only to these fixture labels and the
quote-fidelity fallback, not live semantic correctness. The three scripted judge
verdicts agree with authored proposal labels twice; the third deliberately fails.
This is a fault-injection check, **not measured model/human judge agreement**.
Human-adjudicated issuer evaluation and contemporary account-model comparisons
remain open quality gates. No autonomous-research success is claimed.

Artifacts: [before report](benchmarks/phase3-report-baseline.json),
[after report](benchmarks/phase3-report-results.json),
[research ablation](benchmarks/phase3-research.json).

```bash
myenv/bin/python -B -m unittest discover -s tests -q
myenv/bin/python -B scripts/benchmark_phase1.py --label phase3 --output docs/benchmarks/phase3-report-results.json
myenv/bin/python -B scripts/eval_phase3.py --output docs/benchmarks/phase3-research.json
```

## Validation and remaining work

87 unit/integration tests pass, covering all 50 existing tests plus typed tools,
numeric source graphs, multi-tool dependencies/corrections, valid and malicious
planning, ambiguity, schema repair/refusal, 429 retries, budgets, bounded fanout,
deadlines, scope/date checks, injection, snapshot/PDF behavior and legacy report
compatibility. Python dependency checks, frontend production build and application
TypeScript checks pass. Full frontend lint still has three existing errors in
`components/ui/command.tsx`, `components/ui/textarea.tsx` and `tailwind.config.ts`,
plus seven existing refresh warnings. Build warnings about CSS import ordering
and Browserslist are unchanged; frontend files were not modified in Phase 3.

Live SEC/news/model behavior remains untested in this phase. Historical news may
be unavailable under a provider subscription and returns unavailable rather than
bypassing access. Profiles are current snapshots only and cannot be backdated;
UTC availability checks may conservatively reject a snapshot outside the requested
day. The ledger proves source/arithmetic consistency, not issuer truth. Provider
coverage, real qualitative relevance, judge quality and model migration still
require review. Exact caches and snapshots assume a trusted local workspace;
authentication, job APIs, streaming and UI expansion belong to later phases.
