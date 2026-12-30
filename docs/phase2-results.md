# Phase 2 — financial evidence, history, hybrid retrieval and structured facts

Branch: `phase-2-financial-rag`, based on completed Phase 1 (`c598b59`).
Only Phase 2 is implemented. The existing deterministic report, models, FAISS,
JSON fields, warning panel and snapshot-based PDF endpoint remain available.

## What changed

- Filing ingestion preserves visible table cells as rows, headings, captions,
  preceding context, currency/unit text and span annotations. Table continuation
  chunks repeat available headers; oversized numeric rows are not silently cut.
  Hidden inline-XBRL/script/style content is excluded. Part I/II item sections
  remain separate. Risk factors and management discussion have named sections.
- Chunks retain the legacy `chunk_id` and receive a stable `evidence_id` based on
  company, accession, content/parser version, section locator and passage text.
  Evidence records include company/CIK, source URL, accession, form, filing date,
  reporting period, acceptance timestamp when known, locator, index version,
  retrieval method and separate score fields. Model output is never executed as HTML.
- SEC history selection supports a bounded set of 10-Q/10-K filings, including
  amendments. Metadata is checked before download. Default history is eight filings,
  at most two submission archive files; configurable ceilings are 16 and four.
  History combines existing per-filing FAISS vectors without re-embedding them.
  A request also has a 5,000-history-chunk ceiling and the Phase 1 model/tool budgets.
- Retrieval filters company, availability date, form, section and requested period
  **before** dense top-k. BM25 adds exact terminology and identifiers; reciprocal
  rank fusion combines rankings without adding incomparable raw scores. Each
  retriever contributes up to 20 candidates by default, returning up to six complete
  passages under a conservative context bound. Lexical corpus statistics and fixed
  query embeddings are cached. Default standard reports still use dense retrieval.
- Optional local cross-encoder reranking has bounded candidates, 512-token model
  inputs, versioned score caching, CPU execution, `local_files_only=True` and
  `trust_remote_code=False`. No weights or new packages are downloaded automatically.
  Missing/unusable local models produce an explicit warning and dense fallback.
  The implementation follows the official
  [CrossEncoder API](https://sbert.net/docs/package_reference/cross_encoder/model.html).
- Filing comparisons select prior/current reporting periods of the same base form,
  use the most recent available version for each period, and return bounded section
  diffs with source identifiers for both sides. The result is a textual comparison,
  not a generated explanation of financial significance. Missing sections/periods
  yield unknown results. Inputs are capped at 64,000 characters/2,000 lines per side;
  diff output is capped at 200 lines and labeled partial when truncated.
- SQLite stores typed SEC XBRL company facts, provenance, dates, units, fiscal labels,
  accessions, amendment flags and exact Decimal text. Read-only, parameterized
  functions calculate supported metrics; callers cannot supply SQL. Calculations
  retain their input facts and method, or return an explicit unknown result.
- News filtering resolves ticker/company aliases, rejects ambiguous common symbols,
  checks aware UTC publication times, publisher and safe source URLs, removes
  tracking parameters and deduplicates URLs/near-identical headlines. Finnhub
  timestamps now use UTC rather than local time labeled as UTC. Articles are labeled
  reported news; this is rule-based relevance, not proof of publisher accuracy.
- The report UI now exposes retrieved filing context through its existing evidence
  modal. Modal loading uses an effect, handles stale responses, and safely renders
  text. Bold formatting remains available without injecting generated HTML. Existing
  PDF source URLs and report snapshots continue to work. Backend responses add an
  evidence ledger and requested/actual retrieval-method metadata.

SEC submission history and XBRL endpoints were checked against the official
[EDGAR API documentation](https://www.sec.gov/search-filings/edgar-application-programming-interfaces).
No live source downloads, paid embeddings or model generation were performed during
this implementation; automated tests use original synthetic fixtures.

## Financial definitions and conservative behavior

The existing report's FMP metrics remain its default; the new XBRL query service
is additive. It does not silently replace existing metrics with differently defined
numbers. `financial_facts.py` documents the mappings and definitions.

| Metric | Definition / required context |
| --- | --- |
| Revenue | Entity-wide US GAAP revenue tags; conflicting mapped concepts are unknown |
| Operating income | `OperatingIncomeLoss`, matched actual duration |
| EPS | Disclosed diluted GAAP EPS in currency/shares; no basic-EPS fallback or YTD subtraction |
| Operating cash flow | `NetCashProvidedByUsedInOperatingActivities` |
| CAPEX | Cash PP&E acquisition payments, not all forms of investment spending |
| Free cash flow | Operating cash flow minus PP&E payments with matching dates/currency |
| Operating margin | Operating income / positive revenue with matching dates/currency |
| Debt | Current + noncurrent long-term debt + short-term borrowings; every component required |
| Revenue growth | Same-definition revenue vs a comparable prior period with positive denominator |

Actual start/end dates determine annual versus quarterly contexts, including
non-calendar fiscal years and common 52/53-week variations. Raw XBRL `fy`/`fp`
labels describe the reporting context and are retained, not assumed to identify
the duration of every comparative fact. YTD cash-flow/CAPEX values are not mistaken
for standalone quarters. A quarter can be a disclosed fact or a clearly labeled
YTD difference with compatible concept, currency and fiscal-year start. The latter
retains both source filings and its accounting assumptions; it is not semantic
verification of undisclosed accounting changes. A prior YTD restated after the
current YTD is unknown rather than automatically subtracted.

Queries filter `filed <= as_of` before selecting revisions. Later restatements do
not leak into earlier views. Disclosed changes retain prior evidence. Conflicting
same-day values cannot be ordered using accession numbers and remain unknown.
Duplicate facts deduplicate without summing overlapping contexts. Zero/negative
denominators, negative PP&E payment sign ambiguity, unavailable debt components,
incompatible periods and currencies return unknown. There is no FX conversion,
silent imputation, taxonomy guessing or LLM arithmetic. Ratios use Decimal precision
34; values are returned as decimal strings with units and calculation inputs.

US-GAAP and IFRS standard facts can be stored; initial metric mappings are US-GAAP
only. Unsupported/custom tags and non-GAAP metrics are not silently mapped. Storage
is bounded to 100,000 standard facts per payload and 5,000 query candidates. The
legacy CAGR helper now uses elapsed years, not the number of observations; ambiguous
duplicate years and nonfinite inputs return unknown. Invalid margin/leverage
denominators also return null.

## Additive API

| Endpoint | Purpose |
| --- | --- |
| `GET /filings/history?ticker=MSFT&as_of=2025-12-01&limit=8` | Bounded source metadata |
| `POST /filings/search` | Filtered evidence retrieval; dense or hybrid |
| `POST /filings/compare` | Cited section changes across comparable periods |
| `POST /financials/ingest` | Read SEC company facts into the local cache/SQLite store |
| `POST /financials/metric` | Typed, deterministic financial lookup or calculation |

Example search body:

```json
{
  "ticker": "MSFT",
  "question": "What financing sources support capital expenditures?",
  "as_of": "2025-12-01",
  "forms": ["10-Q", "10-Q/A", "10-K", "10-K/A"],
  "mode": "hybrid",
  "top_k": 6,
  "history_limit": 8,
  "rerank": false
}
```

Optional search filters include `sections` (e.g. `risk_factors`) and exact
`period_end`. `as_of` is an inclusive UTC date-end, not an intraday timestamp.
Future dates are rejected. A document's filing date, reporting end and known
acceptance timestamp remain separate. Historical source selection never uses the
reporting period as evidence of publication availability.

Example comparison body:

```json
{
  "ticker": "MSFT",
  "as_of": "2025-12-01",
  "period_end": "2025-09-30",
  "section": "risk_factors",
  "form": "10-Q",
  "comparison": "yoy",
  "history_limit": 8
}
```

Example financial request body:

```json
{
  "ticker": "MSFT",
  "metric": "free_cash_flow",
  "period": "quarter",
  "period_end": "2025-09-30",
  "as_of": "2025-12-01",
  "currency": "USD"
}
```

These are request-shape examples, not assertions that a particular company's
financial periods or disclosures match them. The API abstains on unavailable
data. Debt requests use `period: "instant"`; other metrics use quarter/annual.
Revenue growth supports `comparison: "yoy"` or `"previous"`, and optional validated
`prior_period_end`. Financial lookups refresh cached SEC facts as needed; explicit
`?refresh=true` bypasses the source TTL. Local writes are ingestion/cache writes,
not external financial actions. Research endpoints share Phase 1 admission limits,
thread pools, deadlines, cancellation and per-request provider budgets.

## Retrieval evaluation and performance

The labeled offline dataset has 24 original synthetic passages across liquidity,
operations, risks and financial disclosures, with 16 questions. It is separate
from the unit-test retrieval cases and uses no external copyrighted filing text.
Fixed topic vectors deliberately give semantically related passages the same
vector; exact terms distinguish them. This exercises ranking/fusion behavior,
not the quality of OpenAI embeddings on real issuer filings. No parameters or
learned model were fitted to these examples.

<!-- retrieval-results-start -->
| Mode | Recall@6 | MRR@6 | Median query latency |
| --- | ---: | ---: | ---: |
| Phase 1-style dense | 1.000 | 0.248 | 0.060 ms |
| Hybrid, no reranker | 1.000 | 0.938 | 0.086 ms |
| Reranker unavailable: dense fallback | 1.000 | 0.248 | 0.088 ms |
<!-- retrieval-results-end -->

Recall is relevant IDs retrieved / labeled relevant IDs. Reciprocal rank is
1 / position of the first relevant passage, or zero when absent; MRR averages
that value across questions. Latency is the median of per-question medians across
five repeats on warm local FAISS/BM25 state, excluding ingestion/embedding time.
There are only 16 distinct questions, so no p95 is claimed. Raw individual timings,
retrieved IDs, labels, dataset/source hashes and environment are in
[the evaluation artifact](benchmarks/phase2-retrieval.json).

The mean conservative context bound is about 962 tokens for dense and 959 for
hybrid. This is a UTF-8 byte bound with framing allowance, not measured tokenizer
usage. Provider input/output tokens and actual cost are zero for the offline run.
No answer generation, semantic judge or true cross-encoder quality measurement is
included. A stub tests score ordering/cache invalidation; a missing model tests
fallback. Dense remains the default and reranking remains disabled because this
fixture result is insufficient to justify a production quality claim.

The standard-report fixture benchmark compares the saved Phase 1 run taken before
Phase 2 changes with the Phase 2 default-dense path. Each has nine observations per
scenario, 20 ms per mocked provider operation, Python 3.12.2 on macOS 14.5 ARM64.

<!-- report-results-start -->
| Scenario | Phase 1 median | Phase 2 median |
| --- | ---: | ---: |
| Cold ingestion | 244.382 ms | 273.418 ms |
| Warm index, report-cache miss | 161.882 ms | 183.614 ms |
| Full report-cache hit | 3.145 ms | 3.028 ms |
<!-- report-results-end -->

The measured generated-report overhead is roughly 29 ms cold / 22 ms warm, with
new parsing, source metadata, evidence serialization and fixture scheduling.
This is not a claim of improved standard-report latency over Phase 1, nor an
estimate of live-provider performance. Successful generated fixtures still use
one index load/build, two cold embedding requests / zero warm, 14 LLM calls and
one executive summary. Source revisions and citation IDs intentionally change
under the versioned Phase 2 parser. Metrics, report shape, warning fields,
source lookup and snapshot PDF are covered by regression tests. Raw runs:
[before](benchmarks/phase2-report-baseline.json),
[after](benchmarks/phase2-report-results.json).

## Run and verify

No core dependency or external service was added. SQLite and BM25 use the standard
library plus existing FAISS/NumPy. The parser now uses BeautifulSoup's built-in
HTML parser, avoiding the previously undeclared `lxml` requirement.

```bash
python -B -m unittest discover -s tests -v
python -B -m pip check
python -B scripts/eval_phase2.py --rerank --output docs/benchmarks/phase2-retrieval.json
python -B scripts/benchmark_phase1.py --label phase2-default-dense --output docs/benchmarks/phase2-report-results.json
cd frontend
npm run build
npx tsc --noEmit -p tsconfig.app.json
npx eslint src/lib/api.ts src/components/EvidenceModal.tsx src/components/RagSectionPanel.tsx
```

**50 backend tests pass**, including all 21 Phase 1 regressions. New cases cover
company/date/form/section/period isolation, fusion/deduplication, context bounds,
local-model fallback/cache versions, amendments, metadata archive bounds, empty
and malformed filings, table continuations, period diffs with both sources,
read-only SQL, decimals/units, same-day conflicts, restatements, YTD vs quarterly
cash flow, EPS, missing debt, non-calendar years, growth, signs/denominators,
source traceability, news dates/aliases/duplicates and API/PDF integration.
`pip check`, build, TypeScript and lint for changed frontend files pass.

Full-repository lint still has the same three pre-existing errors in untouched
`ui/command.tsx`, `ui/textarea.tsx` and `tailwind.config.ts`, plus seven fast-refresh
warnings. The existing CSS import-order and old Browserslist warnings remain.
No live source or paid-model validation, browser automation, deployment, or
production accuracy audit was performed.

Optional **paid embedding** evaluation, not run here:

```bash
python -B scripts/eval_phase2.py --live-embeddings --max-cost-usd 0.01 --output docs/benchmarks/phase2-retrieval-live.json
```

This explicitly opts into embedding the authored corpus and its questions in one
shared batch under the existing request budget and versioned price table. It
records actual provider usage and estimated cost, not a billing guarantee. It is
still a synthetic financial dataset, not a real-filing evaluation. A larger,
authorized and labeled issuer corpus is needed before enabling hybrid/reranking
by default. The Phase 1 opt-in report benchmark remains available separately.

## Configuration, migration and remaining limits

Defaults are in `.env.example`:

```dotenv
RETRIEVAL_MODE=dense
RETRIEVAL_CANDIDATES=20
RETRIEVAL_MAX_TOKENS=24000
FILING_HISTORY_LIMIT=8
FILING_HISTORY_ARCHIVES=2
RERANK_REPORTS=false
RERANKER_LOCAL_PATH=
RERANKER_REVISION=
```

Hybrid can be requested per search or enabled for reports through `RETRIEVAL_MODE`.
To evaluate a local cross-encoder, separately install a compatible
`sentence-transformers` package, provide reviewed/licensed local model files and
a model revision string, then opt in with `rerank: true` or `RERANK_REPORTS=true`.
No named model, download or paid reranking service is selected automatically.
Changing local files/revision invalidates its score cache. In-flight native model
inference cannot be forcibly stopped; response deadlines/cancellation still stop
queued work and subsequent calls/cache commits.

SQLite is created lazily at `data/financial_facts.sqlite3` when facts are ingested;
there is no destructive schema migration. Parser/chunker versions select new
ingestion/index caches. Previous report snapshots and index IDs remain readable;
old cache files are left on disk. The supplied plan remains unchanged and untracked.

Remaining limitations:

- Live retrieval quality, actual token savings and cross-encoder contribution are
  unmeasured. Parent/child retrieval was not adopted without evidence of benefit.
- History is intentionally bounded; unavailable older periods return unknown.
  Original and amended filings are separate documents; partial amendments are not
  silently merged into complete original filings. Filing-period filters scope the
  document, not every comparative number within a financial table.
- Parsing is best effort. Complex merged/nested/malformed tables can remain
  ambiguous; the parser does not turn inferred table cells into trusted numbers.
  Financial arithmetic uses typed XBRL contexts instead.
- Companyfacts does not establish every accounting policy or custom concept. IFRS
  metric mappings, custom tags, share-class-specific EPS and GAAP/non-GAAP
  reconciliation need separate accounting review. Quarterly YTD differences are
  labeled derived, not proof of unchanged accounting basis between filings.
- Text diffs compare the same form and reporting-end proximity, not verified
  equivalent fiscal-calendar transitions. Missing durations/sections yield unknown
  or explicit comparability notes, not generated financial explanations.
- News relevance remains a conservative ruleset. Unknown issuers need cached company
  names or explicit ticker syntax; alias ambiguity can reduce recall. No premium
  scraping, paywall bypass or invented company news was added.
- Report citations identify retrieved context, not automatically proven support
  for each generated claim. The claim verifier and bounded research agent remain
  Phase 3 work, which has not started.

Modified areas: parsing/chunking/ingestion, source metadata/history, evidence and
financial schemas, hybrid retrieval/reranking, temporal comparisons, SQLite facts,
numeric guards, news relevance, additive bounded API routes, minimal citation UI,
configuration examples, fixtures/tests/evaluation CLIs, README and measured artifacts.

**Stop here for review. Phase 3 requires the user's approval.**
