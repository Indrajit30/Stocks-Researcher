"""Phase 1 deterministic workflow; provider/retrieval/prompts remain unchanged."""
from datetime import date
from pathlib import Path
import time

from backend.services.business_swot import BUSINESS_TASKS, _ask_from_filing_chunks
from backend.services.cache import digest, key_lock, load_cache, normalize_ticker, remember, save_cache, versioned_key
from backend.services.capex_financing import build_capex_financing_section
from backend.services.config import settings
from backend.services.execution import parallel
from backend.services.filing_summary_vector import embed_questions, generate_answer, retrieve_evidence
from backend.services.filings import latest_metadata
from backend.services.ingestion import ingest
from backend.services.llm import LLMClient
from backend.services.metrics import SeriesPoint, net_debt_to_ebitda, operating_margin, revenue_cagr
from backend.services.news import get_stock_news
from backend.services.one_pager_summary import generate_one_page_summary
from backend.services.providers import get_company_profile, get_financial_snapshot
from backend.services.quality import section_quality
from backend.services.rag_pack import bullets_from_answer
from backend.services.telemetry import BudgetExceeded, Trace, current_trace, emit, timed
from backend.services.vector_index import build_or_load_index, index_identity
from backend.schemas.evidence import FilingFilters
from backend.services.retrieval import retrieve, local_model_signature

QUESTIONS = [
    'What were the key financial highlights this quarter? Include revenue, operating income, net income, EPS, and cash flow if disclosed.',
    'What did the company say about capital expenditures, investing activities, or major investment plans (e.g., data centers, infrastructure)?',
    'What were the key risks or uncertainties discussed this quarter?',
    'What were the major segment or product line drivers (e.g., cloud, productivity, devices), and what changed year-over-year?',
]
TITLES = ['Quarter highlights', 'Investment & CAPEX signals', 'Risks mentioned in filing', 'Segment / product drivers']
SECTION_KEYS = ['quarter_highlights', 'capex_signals', 'risks', 'segment_drivers']



def cached_news(ticker, days=7, limit=30, refresh=False):
    if not 1 <= days <= 30 or not 1 <= limit <= 100:
        raise ValueError('Invalid news window/limit')
    return remember('news_v2', {'ticker': normalize_ticker(ticker), 'days': days, 'limit': limit,
                              'asof': date.today().isoformat(), 'relevance_version': 'entity-dates-v2'},
                    lambda: get_stock_news(ticker, days=days, limit=limit), ttl=settings.news_ttl, refresh=refresh)


def calculate_metrics(fin):
    series = [SeriesPoint(int(x['year']), float(x['value'])) for x in fin.get('revenue_series', [])
              if x.get('year') is not None and x.get('value') is not None]
    growth = revenue_cagr(series, max_years=10) if series else None
    latest = fin.get('latest') or {}
    op = None
    if latest.get('operating_income') is not None and latest.get('revenue') is not None:
        op = operating_margin(float(latest['operating_income']), float(latest['revenue']))
    debt = None
    if all(latest.get(k) is not None for k in ['total_debt', 'cash_and_equiv', 'ebitda']):
        debt = net_debt_to_ebitda(*(float(latest[k]) for k in ['total_debt', 'cash_and_equiv', 'ebitda']))
    return {'revenue_cagr': growth[0] if growth else None, 'revenue_cagr_years': growth[1] if growth else None,
            'operating_margin': op, 'net_debt_to_ebitda': debt}


def attach_diagnostics(report, trace, cache_status):
    result = dict(report)
    trace.event('report', cache=cache_status)
    result['_timings_ms'] = dict(trace.timings)
    result['_telemetry'] = trace.snapshot()
    result['request_id'] = trace.request_id
    result['cache_status'] = cache_status
    return result


def get_report(ticker, refresh=False, reindex=False):
    own_trace = current_trace.get() is None
    trace = current_trace.get() or Trace()
    token = current_trace.set(trace)
    try:
        try:
            with timed('report_total'):
                report, cache_status = _get_report(normalize_ticker(ticker), refresh, reindex)
        except BudgetExceeded:
            return deadline_report(normalize_ticker(ticker), trace)
        return attach_diagnostics(report, trace, cache_status)
    finally:
        if own_trace:
            emit(trace)
        current_trace.reset(token)


def _get_report(ticker, refresh, reindex):
    asof = date.today().isoformat()
    sources, errors = parallel({
        'profile': lambda: remember('profile_v2', {'ticker': ticker}, lambda: get_company_profile(ticker),
                                    ttl=settings.profile_ttl, refresh=refresh),
        'financial_snapshot': lambda: remember('financial_v2', {'ticker': ticker}, lambda: get_financial_snapshot(ticker),
                                               ttl=settings.financial_ttl, refresh=refresh),
        'filing_metadata': lambda: latest_metadata(ticker, refresh=refresh),
        'news': lambda: cached_news(ticker, days=7, limit=15, refresh=refresh),
    })
    dependencies = {'ticker': ticker, 'asof': asof, 'sources': {
        key: {'revision': value['revision'], **({'fetched_at': value['fetched_at']} if key != 'filing_metadata' else {})}
        for key, value in sources.items()},
        'model': settings.model, 'embedding_model': settings.embedding_model,
        'dimensions': settings.embedding_dimensions, 'parser': settings.parser_version,
        'chunker': settings.chunk_version, 'prompt': settings.prompt_version, 'schema': settings.schema_version,
        'temperature': 0.2, 'max_output_tokens': settings.max_output_tokens,
        'retrieval_mode': settings.retrieval_mode, 'rerank': settings.rerank_reports,
        'reranker': local_model_signature() if settings.rerank_reports else None,
        'candidates': settings.retrieval_candidates, 'context_bound': settings.retrieval_max_tokens,
        'verify_claims': settings.verify_reports,
        'verification_models': (settings.model_fast, settings.model_balanced) if settings.verify_reports else None,
        'prompt_hash': digest({name: (Path(__file__).parent / name).read_text() for name in (
            'business_swot.py', 'capex_financing.py', 'one_pager_summary.py', 'filing_summary_vector.py', 'report_workflow.py', 'retrieval.py')})}
    key = versioned_key('equity_report_v3', dependencies)
    trace = current_trace.get()
    if trace.cancelled.is_set() or trace.remaining() <= 0:
        return _analyze(ticker, asof, {}, errors or [{'step': 'report', 'error_type': 'BudgetExceeded',
                          'message': 'Request deadline exceeded.'}]), 'miss'
    # Source checks precede this lock. Complete identical requests share one generation.
    with key_lock(key):
        cached = load_cache(key, settings.report_ttl)
        coalesced = bool(cached and (refresh or reindex) and cached.get('generated_at', 0) >= trace.started_wall)
        if not errors and cached is not None and (not refresh and not reindex or coalesced):
            return cached, 'hit'
        report = _analyze(ticker, asof, sources, errors, reindex)
        if settings.verify_reports:
            from backend.services.report_verification import verify_report
            report = verify_report(report)
        else:
            report['verification'] = {'enabled': False, 'status': 'not_run', 'method': 'legacy_generation'}
        report['generated_at'] = time.time()
        report['report_id'] = digest({'dependencies': dependencies, 'report': report})
        # Immutable snapshots preserve the exact displayed report, including partial status.
        if not trace.cancelled.is_set() and trace.remaining() > 0:
            save_cache(versioned_key('snapshot', {'id': report['report_id']}), report)
            if report['status'] == 'complete':
                save_cache(key, report)
        else:
            report.pop('report_id', None)
        return report, 'refresh' if refresh or reindex else 'miss'


def _analyze(ticker, asof, sources, errors, reindex=False):
    profile = sources.get('profile', {}).get('value') or {'ticker': ticker, 'name': ticker}
    fin = sources.get('financial_snapshot', {}).get('value') or {}
    try:
        metrics = calculate_metrics(fin)
    except (TypeError, ValueError):
        metrics = calculate_metrics({})
        errors.append({'step': 'metrics', 'error_type': 'InvalidData', 'message': 'Financial metrics unavailable.'})
    filing, chunks, retrieved, citations = {}, [], [], []
    ledger, retrieval_warnings = {}, []
    if 'filing_metadata' in sources:
        try:
            with timed('filing_preparation'):
                ingested = ingest(sources['filing_metadata'])
                filing = ingested['filing']
                chunks = ingested['chunks']
                index, meta = build_or_load_index(ticker, filing['form'], filing['filing_date'], chunks, force_rebuild=reindex)
                filing['index_id'] = digest(index_identity(ticker, filing['form'], filing['filing_date'], chunks))
                vectors = embed_questions(QUESTIONS)
                for question, vector in zip(QUESTIONS, vectors):
                    if settings.retrieval_mode == 'hybrid' or settings.rerank_reports:
                        result = retrieve(index, meta, vector, question,
                                          FilingFilters(ticker=ticker, as_of=date.fromisoformat(asof), forms=[filing['form']]),
                                          mode=settings.retrieval_mode, use_reranker=settings.rerank_reports)
                        evidence = result['evidence']
                        for row in evidence:
                            row['index_id'] = filing['index_id']
                        retrieval_warnings.extend(result['warnings'])
                        cites = [{'chunk_id': row['chunk_id'], 'section': row['section'], 'source_url': row['source_url'],
                                  'evidence_id': row['evidence_id'], 'accession_number': row['accession_number'],
                                  'filing_date': row['filing_date'], 'period_end': row['period_end'],
                                  'score': row['scores'].get('dense')} for row in evidence]
                        ledger.update({row['evidence_id']: row for row in evidence})
                    else:
                        evidence, cites = retrieve_evidence(index, meta, vector, filing['url'])
                        for row in evidence:
                            if row.get('evidence_id'):
                                md = row['metadata']
                                ledger[row['evidence_id']] = {'evidence_id': row['evidence_id'], 'chunk_id': row['chunk_id'],
                                    'ticker': ticker, 'cik': md['cik'], 'accession_number': md['accession_number'],
                                    'form': filing['form'], 'filing_date': filing['filing_date'], 'period_end': md.get('report_date'),
                                    'accepted_at': md.get('accepted_at'),
                                    'source_url': filing['url'], 'section': row['section'], 'text': row['text'],
                                    'locator': md['locator'], 'index_id': filing['index_id'], 'retrieval_method': 'dense',
                                    'scores': {'dense': row['score']}}
                    retrieved.append(evidence)
                    citations.append(cites)
        except Exception as exc:
            errors.append({'step': 'filing_preparation', 'error_type': type(exc).__name__,
                           'message': 'Filing retrieval unavailable; report is incomplete.'})
    branches = {}
    if len(retrieved) == len(QUESTIONS):
        for i, question in enumerate(QUESTIONS):
            branches[f'rag_{i}'] = lambda i=i, question=question: generate_answer(question, retrieved[i], citations[i])
    if chunks:
        for name, (question, k) in BUSINESS_TASKS.items():
            branches[name] = lambda question=question, k=k: _ask_from_filing_chunks(chunks, question, filing['url'], top_k=k)
        branches['capex'] = lambda: build_capex_financing_section(
            LLMClient(), ticker=ticker, company_name=profile.get('name') or ticker, as_of=asof,
            all_chunks=chunks, seed_chunks=retrieved[1] if len(retrieved) > 1 else [])
    results, branch_errors = parallel(branches)
    errors.extend(branch_errors)
    sections, quality = [], {}
    for i, title in enumerate(TITLES):
        result = results.get(f'rag_{i}', {'answer': 'Not available; filing analysis did not complete.', 'citations': []})
        sections.append({'title': title, 'bullets': bullets_from_answer(result['answer']), 'citations': result['citations']})
        quality[title] = section_quality(result['citations'])
    missing = {'bullets': ['Not available; analysis did not complete.'], 'citations': []}
    business = {name: results.get(name, missing) for name in list(BUSINESS_TASKS)[:4]}
    swot = {name: results.get(name, missing) for name in list(BUSINESS_TASKS)[4:]}
    news = {'window_days': 7, 'articles': sources.get('news', {}).get('value', [])[:8]}
    capex = results.get('capex', {'capex_investment_bullets': [], 'financing_and_capital_allocation': [],
                                'missing': ['Financing analysis unavailable.']})
    cited_ids = {citation['chunk_id'] for block in [*business.values(), *swot.values()]
                 for citation in block.get('citations', [])}
    for key in ('capex_investment_bullets', 'financing_and_capital_allocation'):
        cited_ids.update(citation['chunk_id'] for bullet in capex.get(key, []) for citation in bullet.get('citations', []))
    for chunk in chunks:
        if chunk['chunk_id'] in cited_ids and chunk['evidence_id'] not in ledger:
            md = chunk['metadata']
            ledger[chunk['evidence_id']] = {'evidence_id': chunk['evidence_id'], 'chunk_id': chunk['chunk_id'],
                'ticker': ticker, 'cik': md['cik'], 'accession_number': md['accession_number'],
                'form': md['doc_type'], 'filing_date': md['filing_date'], 'period_end': md.get('report_date'),
                'accepted_at': md.get('accepted_at'),
                'source_url': md['url'], 'section': chunk['section'], 'text': chunk['text'], 'locator': md['locator'],
                'index_id': filing.get('index_id'), 'retrieval_method': 'keyword', 'scores': {}}
    if capex.get('_meta', {}).get('failed'):
        errors.append({'step': 'capex', 'error_type': 'InvalidOutput', 'message': 'Financing analysis unavailable.'})
    summary = None
    if chunks:
        try:
            with timed('executive_synthesis'):
                summary = generate_one_page_summary(
                    LLMClient(), ticker=ticker, as_of=asof, company_profile=profile, metrics=metrics,
                    rag_sections={**{key: {'bullets': sections[i]['bullets'], 'citations': sections[i]['citations']}
                                     for i, key in enumerate(SECTION_KEYS)},
                                  'business': business, 'swot': swot, 'capex_financing': capex, 'news': news})
            if summary.get('_meta', {}).get('failed'):
                raise ValueError('Invalid executive output')
        except Exception as exc:
            summary = {'as_of': asof, 'bullets': [], 'notes': 'Executive summary unavailable.'}
            errors.append({'step': 'executive_synthesis', 'error_type': type(exc).__name__,
                           'message': 'Executive summary unavailable.'})
    return {'ticker': ticker, 'asof': asof, 'company': profile, 'metrics': metrics,
            'filing': {**filing, 'source_url': filing.get('url')}, 'sections': sections,
            'section_quality': quality, 'business': business, 'swot': swot, 'news': news,
            'capex_financing': capex, 'one_page_summary': summary,
            'evidence': list(ledger.values()), 'retrieval': {'mode': settings.retrieval_mode,
                'actual_methods': sorted({row['retrieval_method'] for row in ledger.values()}),
                'rerank_requested': settings.rerank_reports, 'warnings': sorted(set(retrieval_warnings))},
            'provenance': {'sec_urls': [filing['url']] if filing else [],
                           'chunk_ids': sorted({c['chunk_id'] for sec in sections for c in sec['citations']})[:25],
                           'form': filing.get('form'), 'filing_date': filing.get('filing_date')},
            'freshness': {name: {'fetched_at': value['fetched_at'], 'revision': value['revision']}
                          for name, value in sources.items()},
            'status': 'partial' if errors else 'complete', '_errors': errors}


def stored_report(report_id, ticker):
    import re
    if not re.fullmatch(r'[0-9a-f]{64}', report_id):
        raise ValueError('Invalid report identifier')
    report = load_cache(versioned_key('snapshot', {'id': report_id}))
    if report is None or report['ticker'] != normalize_ticker(ticker):
        raise FileNotFoundError('Report snapshot not found')
    return report


def deadline_report(ticker, trace):
    report = _analyze(ticker, date.today().isoformat(), {}, [
        {'step': 'report', 'error_type': 'BudgetExceeded', 'message': 'Request deadline exceeded; report incomplete.'}])
    return attach_diagnostics(report, trace, 'miss')
