#!/usr/bin/env python3
"""Synthetic workflow/verification ablations. No live provider calls are possible."""
import copy
import json
import os
import platform
import statistics
import sys
import tempfile
import time
import argparse
import hashlib
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    os.environ.update(OPENAI_API_KEY='fixture', FMP_API_KEY='fixture', NEWS_API_KEY='fixture',
        OPENAI_MODEL='gpt-4o-mini', MODEL_FAST='gpt-4o-mini', MODEL_BALANCED='gpt-4o-mini', MODEL_STRONG='',
        PROVIDER_MIN_INTERVAL='0', TELEMETRY_LOG='false', USAGE_LEDGER_ENABLED='false', RESEARCH_EXACT_CACHE='false', RESEARCH_LLM_JUDGE='true')
    from backend.services import cache, financial_facts, research_graph
    from backend.services.llm import shared_client
    from backend.services.research_budget import ResearchBudget
    from backend.services.research_models import ResearchModels
    from backend.services.telemetry import Trace, current_trace
    from backend.services.config import pricing_table, settings
    from backend.schemas.research import DraftAnswer
    from tests.research_runtime import FACTS, ResearchRuntime, request_for
    dataset_path = ROOT / 'evals/phase3_research.json'
    dataset = json.loads(dataset_path.read_text())
    rows = []
    with tempfile.TemporaryDirectory() as directory:
        cache.CACHE_DIR = Path(directory) / 'cache'
        for case in dataset['cases']:
            for mode in ('fixed_generation', 'adaptive_tools_without_verification', 'bounded_verified_research'):
                shared_client.cache_clear()
                request = request_for(case)
                payload = copy.deepcopy(FACTS)
                if case.get('missing_debt'):
                    del payload['facts']['us-gaap']['ShortTermBorrowings']
                if case.get('conflict'):
                    records = payload['facts']['us-gaap']['RevenueFromContractWithCustomerExcludingAssessedTax']['units']['USD']
                    records.append({**records[0], 'val': 111, 'accn': '0000000002-25-000002'})
                store = financial_facts.FactStore(Path(directory) / f"{case['id']}.sqlite3")
                store.ingest(payload, 'TEST')
                trace = Trace(); token = current_trace.set(trace)
                started = time.perf_counter()
                error, corrections, tools_used = None, 0, 0
                with ResearchRuntime(case) as runtime, patch('backend.services.research_tools.financial_metric', side_effect=store.metric):
                    try:
                        if mode == 'bounded_verified_research':
                            response = research_graph.run_research(request, tools_factory=runtime.factory)
                            published = [claim for claim in response.claims if claim.status == 'supported']
                            corrections, tools_used = response.corrections, len(response.tools)
                            error = response.errors[0]['error_type'] if response.errors else None
                        else:
                            budget = ResearchBudget(request, trace)
                            tools = runtime.factory(request, budget)
                            state = research_graph.State(stage='collect')
                            plan = research_graph.rule_plan(request)
                            research_graph.collect(plan, state, tools, budget)
                            models = ResearchModels()
                            if mode == 'fixed_generation':
                                published = models.call('synthesize', {'request': request.model_dump(mode='json', exclude={'limits'}),
                                    'evidence': [row.model_dump(mode='json') for row in tools.ledger.values()],
                                    'failed_claim_ids': [], 'accepted_claim_ids': []}, DraftAnswer).claims
                            else:
                                published = research_graph.synthesize(request, tools, state, models)
                            tools_used = len(state.outcomes)
                    except Exception as exc:
                        published, error = [], type(exc).__name__
                    finally:
                        elapsed = (time.perf_counter() - started) * 1000
                        correct = sum(runtime.supported(claim) for claim in published)
                        telemetry = trace.snapshot()
                        current_trace.reset(token)
                answerable = case.get('expected_value') is not None if case['family'] == 'numeric' else not case.get('injection', False)
                rows.append({'case_id': case['id'], 'mode': mode, 'published_claims': len(published),
                    'supported_by_authored_labels': correct, 'unsupported_claims': len(published) - correct,
                    'abstained': not published, 'answerable': answerable,
                    'correct_case': bool(correct == len(published) and (published or not answerable)),
                    'logical_tools': tools_used, 'model_attempts': len(telemetry['calls']), 'corrections': corrections,
                    'synthetic_input_tokens': sum(call['input_tokens'] or 0 for call in telemetry['calls']),
                    'synthetic_output_tokens': sum(call['output_tokens'] or 0 for call in telemetry['calls']),
                    'synthetic_estimated_cost_usd': telemetry['estimated_cost_usd'], 'elapsed_ms': round(elapsed, 4), 'error_type': error})
    summaries = []
    for mode in dict.fromkeys(row['mode'] for row in rows):
        selected = [row for row in rows if row['mode'] == mode]
        published = sum(row['published_claims'] for row in selected)
        answerable = sum(row['answerable'] for row in selected)
        answered_correct = sum(row['answerable'] and row['published_claims'] > 0 and row['unsupported_claims'] == 0 for row in selected)
        summaries.append({'mode': mode, 'cases': len(selected), 'correct_cases': sum(row['correct_case'] for row in selected),
            'unsupported_claim_rate': sum(row['unsupported_claims'] for row in selected) / published if published else None,
            'published_claims': published, 'abstained_cases': sum(row['abstained'] for row in selected),
            'answerable_cases': answerable, 'correct_answered_cases': answered_correct,
            'correct_answer_coverage': answered_correct / answerable if answerable else None,
            'median_ms': statistics.median(row['elapsed_ms'] for row in selected),
            'model_attempts': sum(row['model_attempts'] for row in selected),
            'synthetic_estimated_cost_usd': sum(row['synthetic_estimated_cost_usd'] for row in selected)})
    source_hash = hashlib.sha256()
    for path in sorted((ROOT / 'backend').rglob('*.py')):
        source_hash.update(str(path.relative_to(ROOT)).encode()); source_hash.update(path.read_bytes())
    judge_cases = [case for case in dataset['cases'] if case['family'] == 'semantic']
    result = {'date_utc': datetime.now(timezone.utc).isoformat(), 'dataset': dataset['version'],
        'backend_source_sha256': source_hash.hexdigest(), 'pricing_version': pricing_table()['version'],
        'model_roles': {'FAST': settings.model_fast, 'BALANCED': settings.model_balanced, 'STRONG': settings.model_strong or None},
        'scripted_judge_agreement': {'cases': len(judge_cases), 'agree': sum((case['judge'] == 'supported') == case['supported'] for case in judge_cases),
                                    'limits': 'Fault-injected verdicts vs authored proposal labels, not measured model or human judge accuracy.'},
        'dataset_sha256': hashlib.sha256(dataset_path.read_bytes()).hexdigest(), 'platform': platform.platform(),
        'python': platform.python_version(), 'real_api_calls': 0, 'actual_cost_usd': 0,
        'limits': 'Authored adversarial fixtures and scripted provider outputs, not real issuer quality or human-adjudicated judge accuracy. The wrong-judge case must fall back to a matched source quote; this does not prove semantic relevance. Fixed/adaptive baselines are offline ablations, not public modes or the full standard report. No p95 for 16 unique cases. Token/cost figures are synthetic provider usage.',
        'summaries': summaries, 'rows': rows}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(summaries))


if __name__ == '__main__':
    main()
