#!/usr/bin/env python3
"""Controlled offline benchmark; live API use is a separate explicit opt-in."""
import argparse
import hashlib
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
import threading
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--label', default='optimized')
    parser.add_argument('--samples', type=int, default=3)
    parser.add_argument('--delay', type=float, default=0.02)
    parser.add_argument('--baseline-ref', help='Read original backend Python files from this Git ref into a temporary directory')
    args = parser.parse_args()
    if args.samples < 1:
        parser.error('samples must be positive')
    source_temp = None
    if args.baseline_ref:
        source_temp = tempfile.TemporaryDirectory()
        source_root = Path(source_temp.name)
        files = subprocess.check_output(['git', 'ls-tree', '-r', '--name-only', args.baseline_ref, '--', 'backend'], cwd=ROOT, text=True).splitlines()
        for name in files:
            if not name.endswith('.py'):
                continue
            target = source_root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(subprocess.check_output(['git', 'show', f'{args.baseline_ref}:{name}'], cwd=ROOT))
        sys.path.insert(0, str(source_root))
    os.environ.update(FMP_API_KEY='fixture', OPENAI_API_KEY='fixture', NEWS_API_KEY='fixture',
                      SEC_USER_AGENT='Fixture (fixture@example.test)', EMBEDDING_DIMENSIONS='8',
                      OPENAI_MODEL='gpt-4o-mini', EMBEDDING_MODEL='text-embedding-3-small',
                      MODEL_FAST='gpt-4o-mini', MODEL_BALANCED='gpt-4o-mini', MODEL_STRONG='',
                      REPORT_VERIFY_CLAIMS='false', RESEARCH_EXACT_CACHE='false',
                      RETRIEVAL_MODE='dense', RERANK_REPORTS='false',
                      PROVIDER_MIN_INTERVAL='0', TELEMETRY_LOG='false', USAGE_LEDGER_ENABLED='false')
    from tests.fixture_runtime import FixtureRuntime, HTML
    output = args.output.resolve()
    revision = subprocess.check_output(['git', 'rev-parse', args.baseline_ref or 'HEAD'], cwd=ROOT, text=True).strip()
    source_directory = Path(source_temp.name) if source_temp else ROOT
    backend_hash = hashlib.sha256()
    for source in sorted((source_directory / 'backend').rglob('*.py')):
        backend_hash.update(str(source.relative_to(source_directory)).encode())
        backend_hash.update(source.read_bytes())
    rows = []
    stages = {}
    stage_lock = threading.Lock()
    with FixtureRuntime(args.delay) as fixture, ExitStack() as patches:
        from backend import main as api
        from backend.services import cache, vector_index, chunk_store
        if args.baseline_ref:
            from unittest.mock import patch
            from backend.services import filing_summary_vector, llm, embeddings
            def instrument(target, name, stage):
                original = getattr(target, name)
                def measured(*a, **kw):
                    start = time.monotonic()
                    try:
                        return original(*a, **kw)
                    finally:
                        with stage_lock:
                            stages[stage] = stages.get(stage, 0) + (time.monotonic() - start) * 1000
                        if stage == 'index_read_build':
                            fixture.counts['index_build_loads'] += 1
                patches.enter_context(patch.object(target, name, measured))
            for name, stage in [('get_company_profile', 'profile'), ('get_financial_snapshot', 'financial_snapshot'),
                                ('get_latest_filing_html', 'sec_download_metadata'), ('html_to_clean_text', 'parsing'),
                                ('split_into_sections', 'sectioning'), ('chunk_text', 'chunking'),
                                ('build_business_and_swot', 'business_swot'), ('summarize_filing_vector', 'rag'),
                                ('get_stock_news', 'news'), ('generate_one_page_summary', 'executive_synthesis'),
                                ('build_capex_financing_section', 'capex')]:
                instrument(api, name, stage)
            instrument(filing_summary_vector, 'build_or_load_index', 'index_read_build')
            instrument(llm.LLMClient, 'summarize', 'llm')
            instrument(embeddings.EmbeddingsClient, 'embed_texts', 'embedding')
        for ticker in ['MSFT', 'AAPL', 'NVDA']:
            for sample in range(args.samples):
                with tempfile.TemporaryDirectory() as temp:
                    os.chdir(temp)
                    cache.CACHE_DIR = Path('data/cache')
                    vector_index.INDEX_DIR = Path('data/index')
                    chunk_store.INDEX_DIR = Path('data/index')
                    vector_index.INDEX_DIR.mkdir(parents=True)
                    for scenario in ['cold_ingestion', 'warm_index_report_miss', 'full_report_hit']:
                        fixture.counts.clear()
                        stages.clear()
                        start = time.perf_counter()
                        report = api.equity_report(ticker, refresh=scenario == 'warm_index_report_miss', reindex=False)
                        elapsed = (time.perf_counter() - start) * 1000
                        stable = {k: report.get(k) for k in ['company', 'metrics', 'sections', 'business', 'swot', 'capex_financing', 'one_page_summary']}
                        rows.append({'ticker': ticker, 'sample': sample, 'scenario': scenario,
                                     'elapsed_ms': round(elapsed, 3), 'counts': dict(fixture.counts),
                                     'output_sha256': hashlib.sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest(),
                                     'stage_ms': {k: round(v, 3) for k, v in stages.items()} if args.baseline_ref else report.get('_timings_ms'),
                                     'synthetic_input_tokens': 1000 * fixture.counts['llm_calls'] + 100 * fixture.counts['embedded_texts'],
                                     'synthetic_output_tokens': 100 * fixture.counts['llm_calls'],
                                     'telemetry': report.get('_telemetry'), 'status': report.get('status', 'legacy')})
        os.chdir(ROOT)
    artifact = {'label': args.label, 'revision': revision, 'date_utc': datetime.now(timezone.utc).isoformat(),
                'backend_source_sha256': backend_hash.hexdigest(),
                'source_state': 'git_ref' if args.baseline_ref else 'working_tree',
                'python': platform.python_version(), 'platform': platform.platform(),
                'dataset': 'synthetic-filing-v1', 'filing_sha256': hashlib.sha256(HTML.encode()).hexdigest(),
                'model': 'gpt-4o-mini', 'embedding_model': 'text-embedding-3-small',
                'fixture_embedding_dimensions': 8, 'temperature': 0.2,
                'provider_delay_seconds': args.delay, 'real_api_calls': 0, 'actual_cost_usd': 0,
                'usage_note': 'Provider usage is synthetic (1000 input/100 output tokens per chat); not measured live tokens or billing.',
                'quality_note': 'Output hashes check fixture contract/evidence parity only; no real-world answer-quality claim.',
                'samples_per_scenario': 3 * args.samples, 'rows': rows,
                'median_ms': {s: round(statistics.median(r['elapsed_ms'] for r in rows if r['scenario'] == s), 3)
                              for s in ['cold_ingestion', 'warm_index_report_miss', 'full_report_hit']}}
    output.write_text(json.dumps(artifact, indent=2) + '\n')
    print(json.dumps({'output': str(output), 'median_ms': artifact['median_ms'], 'samples_per_scenario': 3 * args.samples}))
    if source_temp:
        source_temp.cleanup()


if __name__ == '__main__':
    main()
