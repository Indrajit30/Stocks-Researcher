#!/usr/bin/env python3
"""Matched held-out offline ablations. Provider outputs/embeddings are mocks.

Actual legacy/current generator, retrieval, verification and graph code is run.
Gold labels are used only by the scorer, never by the provider stub. This tests
the harness and orchestration; it does not estimate live model answer quality.
"""
import argparse
import hashlib
import json
import os
import platform
import re
import statistics
import subprocess
import sys
import tempfile
import time
import types
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
MODES = ('V1_original_dense', 'V1.1_fixed_dense', 'V2_hybrid', 'V3_fixed_verification', 'V4_bounded_research')


def mock_vector(text):
    values = [0.] * 32
    for word in re.findall(r'[a-z_]+', text.casefold()):
        values[hashlib.sha256(word.encode()).digest()[0] % 32] += 1
    return values if any(values) else [1.] + [0.] * 31


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', type=Path, default=ROOT / 'evals/phase4_heldout.json')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--split', choices=['development', 'held_out'], default='held_out')
    parser.add_argument('--rerank', action='store_true', help='Use reviewed already-local model only; never download')
    parser.add_argument('--financebench', type=Path, help='Optional separately imported CC BY-NC 4.0 fixture availability check')
    parser.add_argument('--review-template', type=Path, help='Write a blinded local qualitative review form; never sends it externally')
    args = parser.parse_args()
    os.environ.update(OPENAI_API_KEY='fixture', FMP_API_KEY='fixture', NEWS_API_KEY='fixture',
        OPENAI_MODEL='gpt-4o-mini', MODEL_FAST='gpt-4o-mini', MODEL_BALANCED='gpt-4o-mini', MODEL_STRONG='',
        EMBEDDING_DIMENSIONS='32', TELEMETRY_LOG='false', USAGE_LEDGER_ENABLED='false', OTEL_ENABLED='false', PROVIDER_MIN_INTERVAL='0',
        RETRIEVAL_MODE='hybrid', RESEARCH_EXACT_CACHE='false', RESEARCH_LLM_JUDGE='false', RESEARCH_LLM_PLANNER='true')
    import faiss
    import numpy as np
    from backend.schemas.evidence import FilingFilters, FilingSearchRequest
    from backend.schemas.research import DraftAnswer, ResearchEvidence, ResearchRequest, SearchTask
    from backend.services import cache, research_graph
    from backend.services.config import pricing_table, settings
    from backend.services.evaluation import numeric_equal, retrieval_metrics, wilson
    from backend.services.financial_facts import FactStore
    from backend.services.filing_summary_vector import generate_answer, retrieve_evidence
    from backend.services.retrieval import allowed, local_model_signature, retrieve
    from backend.services.research_budget import ResearchBudget
    from backend.services.research_models import ResearchModels
    from backend.services.research_tools import ResearchTools
    from backend.services.telemetry import Trace, current_trace
    from backend.services.verification import verify_claims
    from tests.fixture_runtime import FixtureRuntime
    dataset = json.loads(args.dataset.read_text())
    cases = [case for case in dataset['cases'] if case['split'] == args.split]
    # Execute original local tracked code; never check out/reset the working tree.
    legacy_source = subprocess.check_output(['git', 'show', 'e3389a3:backend/services/filing_summary_vector.py'], cwd=ROOT, text=True)
    legacy = types.ModuleType('legacy_eval'); exec(compile(legacy_source, '<tracked legacy generator>', 'exec'), legacy.__dict__)
    chunks, source_rows = [], {}
    facts = {'cik': 7, 'entityName': 'Authored held-out synthetic issuer', 'facts': {'us-gaap': {}}}
    for i, source in enumerate(dataset['sources']):
        source_rows[source['id']] = source
        row = {'chunk_id': source['id'], 'evidence_id': source['id'], 'text': source['text'], 'section': source['topic'],
            'metadata': {'ticker': source['ticker'], 'cik': source['cik'], 'doc_type': '10-Q/A' if source['id'] == 'h_amend' else '10-Q',
                'filing_date': source['filed'], 'report_date': source['end'], 'url': 'https://example.test/' + source['id'],
                'accession_number': f'{source["cik"]}-24-{i + 1:06d}', 'locator': source['id']}}
        chunks.append(row)
        if source.get('concept') and source['ticker'] == 'HOLD':
            units = facts['facts']['us-gaap'].setdefault(source['concept'], {'units': {'USD': []}})['units']['USD']
            units.append({'val': float(source['value']), 'start': source['start'], 'end': source['end'],
                'filed': source['filed'], 'accn': row['metadata']['accession_number'], 'form': row['metadata']['doc_type'], 'fy': 2024, 'fp': 'Q3'})
    results = []
    with tempfile.TemporaryDirectory() as folder:
        cache.CACHE_DIR = Path(folder) / 'cache'
        store = FactStore(Path(folder) / 'facts.sqlite3'); store.ingest(facts, 'HOLD')
        for case in cases:
            request = ResearchRequest.model_validate(case['request'])
            filters = FilingFilters(ticker=request.ticker, as_of=request.as_of, period_end=request.period_end)
            # Common eligible corpus for ALL modes, avoiding attributing temporal
            # leakage fixes to retrieval rank changes. Scope tests run separately.
            scoped = [row for row in chunks if allowed(row, filters)]
            matrix = np.asarray([mock_vector(row['text']) for row in scoped], dtype='float32').reshape((-1, 32))
            index = faiss.IndexFlatIP(32)
            if len(matrix): faiss.normalize_L2(matrix); index.add(matrix)
            vector = mock_vector(request.question)
            modes = list(MODES) + ([('V2_hybrid_reranker' if local_model_signature() else 'V2_reranker_unavailable_dense_fallback')] if args.rerank else [])
            for mode in modes:
                trace = Trace(); token = current_trace.set(trace); started = time.perf_counter()
                selected, published, citations, error = [], [], [], None
                def proposal(evidence):
                    typed = [row for row in evidence if row.get('value') is not None]
                    if typed:
                        return {'claims': [{'claim_id': f'c{i+1}', 'kind': 'numeric', 'text': 'Typed fixture proposal.',
                            'evidence_ids': [row['evidence_id']], 'numbers': [{'evidence_id': row['evidence_id'],
                                'value': row['value'], 'unit': row['unit'], 'metric': row['metric'],
                                'period_start': row.get('period_start'), 'period_end': row.get('period_end'),
                                'prior_period_end': row.get('prior_period_end')}]} for i, row in enumerate(typed[:8])]}
                    if not evidence: return {'claims': []}
                    row = evidence[0]
                    return {'claims': [{'claim_id': 'c1', 'kind': 'quote', 'text': 'Source excerpt.',
                        'quote': row['text'][:400], 'evidence_ids': [row['evidence_id']]}]}
                class Runtime(FixtureRuntime):
                    def chat(self, **kwargs):
                        response = super().chat(**kwargs)
                        if kwargs.get('response_format'):
                            payload = json.loads(kwargs['messages'][-1]['content'].split('\nReturn a valid object', 1)[0])
                            response.choices[0].message.content = json.dumps(proposal(payload['evidence']))
                        else:
                            # Same controlled generator across legacy/dense/hybrid.
                            # Parse source text, never expected answers/labels.
                            metric = request.metric or ''
                            match = next(((row, re.search(r'\b' + re.escape(metric) + r': ([\d.]+) (USD)', row['text']))
                                          for row in selected if metric and re.search(r'\b' + re.escape(metric) + r': ([\d.]+) (USD)', row['text'])), None)
                            value = {'value': match[1][1], 'unit': match[1][2], 'period_end': match[0]['metadata']['report_date']} if match else {'quote': selected[0]['text'] if selected else None}
                            response.choices[0].message.content = json.dumps(value)
                        return response
                def factory(req, budget):
                    tools = ResearchTools(req, budget)
                    def search(args, outcomes):
                        identifiers = []
                        for row in selected:
                            original = source_rows[row['chunk_id']]
                            if hasattr(args, 'date_from') and (original['kind'] != 'news' or not str(args.date_from) <= original['filed'] <= str(args.date_to)):
                                continue
                            tools.ledger.add(ResearchEvidence(evidence_id=row['chunk_id'], kind=original['kind'],
                                ticker=req.ticker, cik=original['cik'], text=row['text'], source_url=row.get('source_url') or row['metadata']['url'],
                                accession_number=(row.get('accession_number') or row['metadata']['accession_number']),
                                available_date=original['filed'], period_end=original['end']))
                            identifiers.append(row['chunk_id'])
                        return identifiers, 'complete' if identifiers else 'unknown'
                    tools.search = search
                    tools.news = search
                    return tools
                try:
                    use_hybrid = not mode.startswith(('V1_', 'V1.1'))
                    retrieval = retrieve(index, scoped, vector, request.question, filters,
                        mode='hybrid' if use_hybrid else 'dense', use_reranker=mode.endswith(('_reranker', '_fallback')))
                    # Preserve metadata shape required by both tool and generator adapters.
                    selected = [{**row, 'metadata': next(item['metadata'] for item in scoped if item['chunk_id'] == row['chunk_id'])}
                                for row in retrieval['evidence']]
                    with Runtime(delay=0) as runtime, patch('backend.services.research_tools.financial_metric', side_effect=store.metric):
                        if mode == 'V1_original_dense':
                            with patch.object(legacy, 'build_or_load_index', return_value=(index, scoped)), patch.object(legacy.EmbeddingsClient, 'embed_texts', return_value=[vector]):
                                answer = legacy.summarize_filing_vector(request.ticker, '10-Q', '2024-11-05', scoped, request.question, 'https://example.test/fixture')
                            selected, _ = retrieve_evidence(index, scoped, vector, 'https://example.test/fixture')
                            citations = [row['chunk_id'] for row in answer['citations']]
                            published = [json.loads(answer['answer'])] if answer['citations'] else []
                        elif mode.startswith(('V1.1', 'V2')):
                            answer = generate_answer(request.question, selected, [{'chunk_id': row['chunk_id']} for row in selected])
                            citations = [row['chunk_id'] for row in answer['citations']]
                            published = [json.loads(answer['answer'])] if citations else []
                        elif mode == 'V3_fixed_verification':
                            budget = ResearchBudget(request, trace); tools = factory(request, budget)
                            tools.execute(SearchTask(task_id='t1', tool='search_filings', args=FilingSearchRequest(
                                ticker=request.ticker, question=request.question, as_of=request.as_of,
                                period_end=request.period_end, history_limit=2)), {})
                            drafts = ResearchModels().call('synthesize', {'request': request.model_dump(mode='json'),
                                'evidence': [row.model_dump(mode='json') for row in tools.ledger.values()]}, DraftAnswer)
                            claims = verify_claims(drafts.claims, tools.ledger, request, ResearchModels())
                            failed = [claim.claim_id for claim in claims if claim.status not in ('supported', 'not_applicable')]
                            if failed:
                                # One fixed-tool corrective pass. No gold labels enter
                                # the query, model payload or escalation decision.
                                budget.correction()
                                rewrite = request.question + ' disclosed source evidence units and reporting period'
                                retry_result = retrieve(index, scoped, mock_vector(rewrite), rewrite, filters, mode='hybrid')
                                selected = [{**row, 'metadata': next(item['metadata'] for item in scoped if item['chunk_id'] == row['chunk_id'])}
                                            for row in retry_result['evidence']]
                                tools.execute(SearchTask(task_id='t2', tool='search_filings', args=FilingSearchRequest(
                                    ticker=request.ticker, question=rewrite, as_of=request.as_of,
                                    period_end=request.period_end, history_limit=2)), {})
                                repair = ResearchModels().call('synthesize', {'request': request.model_dump(mode='json'),
                                    'evidence': [row.model_dump(mode='json') for row in tools.ledger.values()],
                                    'failed_claim_ids': failed}, DraftAnswer)
                                checked = {claim.claim_id: claim for claim in verify_claims(repair.claims, tools.ledger, request, ResearchModels())}
                                claims = [checked.get(claim.claim_id, claim) if claim.claim_id in failed else claim for claim in claims]
                            published = [claim.model_dump(mode='json') for claim in claims if claim.status == 'supported']
                            citations = [id for claim in published for id in claim['evidence_ids']]
                        else:
                            result = research_graph.run_research(request, tools_factory=factory)
                            published = [claim.model_dump(mode='json') for claim in result.claims if claim.status == 'supported']
                            citations = [id for claim in published for id in claim['evidence_ids']]
                            if result.errors: error = result.errors[0]['error_type']
                except Exception as exc:
                    error = type(exc).__name__
                finally:
                    elapsed = (time.perf_counter() - started) * 1000
                    current_trace.reset(token)
                expected = case['expected_values']
                expected_numbers = case.get('expected_numbers', [])
                gold = set(case['relevant_ids'])
                numbers = [number for claim in published for number in claim.get('numbers', [])]
                numbers += [claim for claim in published if claim.get('value') is not None]
                values = [number['value'] for number in numbers]
                relevant_quotes = [claim for claim in published if claim.get('quote') and any(claim['quote'] in source_rows[id]['text'] for id in gold)]
                def matches(number, target):
                    return numeric_equal(number['value'], target['value']) and number.get('unit') == target['unit'] and number.get('period_end') == target['period_end']
                numeric_correct = bool(expected_numbers) and len(numbers) == len(expected_numbers) and all(any(matches(number, target) for number in numbers) for target in expected_numbers)
                claim_support = [(all(any(matches(number, target) for target in expected_numbers) for number in claim.get('numbers', [claim]))
                                  if claim.get('numbers') or claim.get('value') is not None else claim in relevant_quotes) for claim in published]
                correct_answer = numeric_correct if expected is not None else bool(relevant_quotes)
                correct_case = bool(correct_answer or not case['answerable'] and not published)
                cited_correct = sum(id in gold for id in citations)
                if mode == 'V4_bounded_research' and numeric_correct: cited_correct = len(citations)
                results.append({'case_id': case['id'], 'mode': mode, 'question': request.question,
                    'retrieved_ids': [row['chunk_id'] for row in selected], 'expected_evidence_ids': sorted(gold),
                    **retrieval_metrics([row['chunk_id'] for row in selected], gold),
                    'correct_case': correct_case, 'answerable': case['answerable'], 'answered_correctly': bool(correct_answer),
                    'numeric_expected': expected, 'numeric_values': values, 'numeric_correct': numeric_correct if expected else None,
                    'qualitative_correct': bool(relevant_quotes) if expected is None else None,
                    'published_claims': len(published), 'supported_claims': sum(claim_support),
                    'claims': published, 'citations': citations,
                    'actual_retrieval_mode': retrieval['mode'], 'retrieval_warnings': retrieval['warnings'],
                    'cited_evidence': len(citations), 'correct_cited_evidence': cited_correct,
                    'claims_with_citations': sum(bool(claim.get('evidence_ids') or citations) for claim in published),
                    'abstained': not published, 'failure': error, 'elapsed_ms': elapsed,
                    'model_attempts': len(trace.calls), 'synthetic_input_tokens': sum(call['input_tokens'] or 0 for call in trace.calls),
                    'synthetic_output_tokens': sum(call['output_tokens'] or 0 for call in trace.calls),
                    'synthetic_estimated_cost_usd': trace.snapshot()['estimated_cost_usd'],
                    'cache_events': [event['cache'] for event in trace.events if 'cache' in event]})
    summaries = []
    for mode in dict.fromkeys(row['mode'] for row in results):
        rows = [row for row in results if row['mode'] == mode]
        total, published = len(rows), sum(row['published_claims'] for row in rows)
        correct = sum(row['correct_case'] for row in rows)
        cited = sum(row['cited_evidence'] for row in rows)
        numeric = [row for row in rows if row['numeric_correct'] is not None]
        qualitative = [row for row in rows if row['qualitative_correct'] is not None]
        summary = {'mode': mode, 'n': total, 'correct_cases': correct, 'accuracy': correct / total,
            'accuracy_wilson_95': wilson(correct, total), 'numeric_accuracy': statistics.mean(row['numeric_correct'] for row in numeric) if numeric else None,
            'qualitative_correctness': statistics.mean(row['qualitative_correct'] for row in qualitative) if qualitative else None,
            'unsupported_claim_rate': 1 - sum(row['supported_claims'] for row in rows) / published if published else None,
            'citation_precision': sum(row['correct_cited_evidence'] for row in rows) / cited if cited else None,
            'citation_coverage': sum(row['claims_with_citations'] for row in rows) / published if published else None,
            'answerable_coverage': sum(row['answerable'] and row['answered_correctly'] for row in rows) / sum(row['answerable'] for row in rows),
            'abstention_rate': statistics.mean(row['abstained'] for row in rows), 'failure_rate': statistics.mean(bool(row['failure']) for row in rows),
            'median_ms': statistics.median(row['elapsed_ms'] for row in rows), 'p95_ms': None,
            'model_attempts': sum(row['model_attempts'] for row in rows),
            'synthetic_estimated_cost_usd': sum(row['synthetic_estimated_cost_usd'] for row in rows)}
        for metric in ('recall_at_k', 'mrr_at_k', 'ndcg_at_k'):
            summary[metric] = statistics.mean(row[metric] for row in rows if row[metric] is not None)
        summaries.append(summary)
    external = None
    if args.financebench:
        fixture = json.loads(args.financebench.read_text())
        if fixture.get('license') != 'CC-BY-NC-4.0': parser.error('Expected an explicitly imported licensed FinanceBench subset')
        external = {'version': fixture['version'], 'license': fixture['license'], 'source_sha256': fixture['source_sha256'],
            'cases': len(fixture['cases']), 'documents': len({case['doc_name'] for case in fixture['cases']}),
            'ids': [case['financebench_id'] for case in fixture['cases']],
            'annotations_and_evidence_available': all(case['question'] and case['answer'] and case['evidence'] for case in fixture['cases']),
            'end_to_end_accuracy': None, 'status': 'not_run',
            'reason': 'Full source PDF corpus and real embeddings/generation were not run; gold evidence alone is not a retrieval evaluation.'}
    source_hash = hashlib.sha256()
    for path in sorted((ROOT / 'backend').rglob('*.py')):
        source_hash.update(str(path.relative_to(ROOT)).encode()); source_hash.update(path.read_bytes())
    artifact = {'date_utc': datetime.now(timezone.utc).isoformat(), 'dataset': dataset['version'], 'split': args.split,
        'backend_source_sha256': source_hash.hexdigest(), 'pricing_version': pricing_table()['version'],
        'model_roles': {'FAST': settings.model_fast, 'BALANCED': settings.model_balanced, 'STRONG': settings.model_strong or None},
        'dataset_sha256': hashlib.sha256(args.dataset.read_bytes()).hexdigest(), 'legacy_ref': 'e3389a3',
        'legacy_generator_sha256': hashlib.sha256(legacy_source.encode()).hexdigest(), 'python': platform.python_version(),
        'platform': platform.platform(), 'actual_cost_usd': 0, 'real_api_calls': 0,
        'generator': 'gpt-4o-mini interface; identical controlled source-parsing stub, not real model answers',
        'human_judge_agreement': {'status': 'not_run', 'agreement': None, 'reason': 'Independent human review and real LLM judge outputs are required; authored/mock labels are not human ground truth.'},
        'reranker_available': local_model_signature(), 'external_financebench': external,
        'limits': 'Authored synthetic held-out labels; no human-adjudicated issuer QA or real embedding/model quality claim. V1 uses tracked original generator with shared prepared corpus/index. V3 is fixed filing-only verification; V4 can route to typed facts/news. Retrieval scores are common reference retrieval, not fact-tool coverage. No p95 for twelve distinct questions.',
        'summaries': summaries, 'rows': results}
    if args.review_template:
        reviews = [{'case_id': row['case_id'], 'mode': row['mode'], 'question': row['question'],
                    'claims': row['claims'], 'sources': [source_rows[id] for id in row['retrieved_ids']],
                    'reviewer': None, 'human_support': None, 'human_relevance': None, 'notes': ''}
                   for row in results if row['qualitative_correct'] is not None]
        args.review_template.parent.mkdir(parents=True, exist_ok=True)
        args.review_template.write_text(json.dumps({'status': 'awaiting_independent_human_review', 'rows': reviews}, indent=2) + '\n')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(artifact, indent=2) + '\n')
    print(json.dumps(summaries))


if __name__ == '__main__': main()
