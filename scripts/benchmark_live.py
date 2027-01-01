#!/usr/bin/env python3
"""Explicit opt-in, bounded OpenAI spend estimate; no live calls by default."""
import argparse
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', help='Explicit authorization for live provider calls')
    parser.add_argument('--ticker', default='MSFT')
    parser.add_argument('--max-cost-usd', type=float, required=True, help='OpenAI cost cap across both uncached requests, at most $1')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if not args.live or not 0 < args.max_cost_usd <= 1:
        parser.error('Require --live and 0 < --max-cost-usd <= 1')
    # Conservatively divide the total across cold/warm runs, including retries.
    os.environ['REPORT_MAX_COST_USD'] = str(args.max_cost_usd / 2)
    os.environ.setdefault('REPORT_TIMEOUT_SECONDS', '180')
    os.environ.setdefault('TELEMETRY_LOG', 'true')
    from backend.services.config import settings
    from backend.services.cache import normalize_ticker
    from backend.services.report_workflow import get_report
    from backend.services import cache, vector_index, chunk_store
    from backend.services.llm import shared_client
    ticker = normalize_ticker(args.ticker)
    required = ('OPENAI_API_KEY', 'FMP_API_KEY', 'NEWS_API_KEY', 'SEC_USER_AGENT')
    if any(not os.getenv(key) for key in required):
        parser.error('Configure OPENAI_API_KEY, FMP_API_KEY, NEWS_API_KEY and SEC_USER_AGENT in .env')
    output = args.output.resolve()
    rows = []
    with tempfile.TemporaryDirectory() as directory:
        cache.CACHE_DIR = Path(directory) / 'cache'
        vector_index.INDEX_DIR = Path(directory) / 'index'
        chunk_store.INDEX_DIR = vector_index.INDEX_DIR
        for scenario in ['cold_ingestion', 'warm_index_report_miss', 'full_report_hit']:
            start = time.monotonic()
            report = get_report(ticker, refresh=scenario == 'warm_index_report_miss')
            rows.append({'scenario': scenario, 'elapsed_ms': round((time.monotonic() - start) * 1000, 3),
                         'status': report['status'], 'filing': report['filing'],
                         'timings_ms': report['_timings_ms'], 'telemetry': report['_telemetry'],
                         'errors': report['_errors']})
            if report['status'] != 'complete':
                break  # Never keep spending to repair a failed benchmark automatically.
    artifact = {'date_utc': datetime.now(timezone.utc).isoformat(), 'ticker': ticker,
                'model': settings.model, 'embedding_model': settings.embedding_model,
                'requested_openai_cost_cap_usd': args.max_cost_usd, 'rows': rows,
                'limits': 'One observation per scenario; no p95 or quality claim. Cost is an estimate from provider usage and versioned standard prices, excludes FMP/news fees. In-flight calls cannot be recalled.'}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(artifact, indent=2) + '\n')
    print(json.dumps({'output': str(output), 'scenarios_completed': len(rows)}))
    shared_client.cache_clear()


if __name__ == '__main__':
    main()
