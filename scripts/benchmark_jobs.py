#!/usr/bin/env python3
"""Local worker/store latency only, using typed synthetic facts and no providers."""
import argparse
import hashlib
import json
import math
import os
import platform
import statistics
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--samples', type=int, default=100)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.samples <= 500: parser.error('samples must be 1..500')
    os.environ.update(OPENAI_API_KEY='fixture', FMP_API_KEY='fixture', NEWS_API_KEY='fixture',
        TELEMETRY_LOG='false', USAGE_LEDGER_ENABLED='false', OTEL_ENABLED='false', PROVIDER_MIN_INTERVAL='0', RESEARCH_EXACT_CACHE='false')
    from backend.services import cache, financial_facts
    from backend.services.financial_facts import FactStore
    from backend.services.jobs import JobStore, TERMINAL
    from backend.schemas.jobs import JobRequest
    fixture_path = ROOT / 'tests/fixtures/companyfacts.json'
    rows = []
    with tempfile.TemporaryDirectory() as folder:
        cache.CACHE_DIR = Path(folder) / 'cache'
        facts = FactStore(Path(folder) / 'facts.sqlite3')
        facts.ingest(json.loads(fixture_path.read_text()), 'TEST')
        jobs = JobStore(Path(folder) / 'jobs.sqlite3')
        request = JobRequest.model_validate({'kind': 'research', 'research': {'ticker': 'TEST',
            'question': 'What was quarterly revenue?', 'metric': 'revenue', 'period': 'quarter',
            'period_end': '2025-03-31', 'as_of': '2025-05-15', 'limits': {'max_model_calls': 0}}})
        with patch('backend.services.research_tools.financial_metric', side_effect=facts.metric):
            for sample in range(args.samples):
                started = time.perf_counter()
                job = jobs.submit(request, 'fixture-workspace')
                acceptance_ms = (time.perf_counter() - started) * 1000
                deadline = time.monotonic() + 5
                while job['status'] not in TERMINAL and time.monotonic() < deadline:
                    time.sleep(.001)
                    job = jobs.get(job['id'], 'fixture-workspace')
                events, _ = jobs.events(job['id'], 'fixture-workspace')
                supported = next((event for event in events if event.get('verification') == 'supported'), None)
                final = next((event for event in events if event['type'] == 'final'), None)
                result = job.get('result') or {}
                rows.append({'sample': sample, 'status': job['status'], 'acceptance_ms': acceptance_ms,
                    'first_event_ms': max(0, (events[0]['at'] - job['created']) * 1000),
                    'first_supported_claim_ms': max(0, (supported['at'] - job['created']) * 1000) if supported else None,
                    'final_event_ms': max(0, (final['at'] - job['created']) * 1000) if final else None,
                    'observed_completion_ms': (time.perf_counter() - started) * 1000,
                    'events': len(events), 'model_attempts': len(result.get('telemetry', {}).get('calls', []))})
            # Keep fixture storage alive until worker callbacks have released traces.
            while jobs.traces: time.sleep(.001)
    summaries = {}
    for key in ('acceptance_ms', 'first_event_ms', 'first_supported_claim_ms', 'final_event_ms', 'observed_completion_ms'):
        values = [row[key] for row in rows if row[key] is not None]
        summaries[key] = {'n': len(values), 'median': statistics.median(values) if values else None,
            'p95': sorted(values)[math.ceil(.95 * len(values)) - 1] if len(values) >= 100 else None}
    source_hash = hashlib.sha256()
    for path in sorted((ROOT / 'backend').rglob('*.py')):
        source_hash.update(str(path.relative_to(ROOT)).encode()); source_hash.update(path.read_bytes())
    artifact = {'date_utc': datetime.now(timezone.utc).isoformat(), 'python': platform.python_version(),
        'platform': platform.platform(), 'backend_source_sha256': source_hash.hexdigest(),
        'fixture_sha256': hashlib.sha256(fixture_path.read_bytes()).hexdigest(), 'samples': args.samples,
        'real_api_calls': 0, 'actual_cost_usd': 0, 'ttft_ms': None,
        'limits': 'Sequential warm typed-fact jobs, SQLite/store/worker overhead only. No HTTP/SSE network/browser latency or real model tokens. First supported claim event precedes final evidence availability; UI waits for full result. p95 uses nearest rank only at n>=100; correlated local samples do not establish production tail latency.',
        'summaries': summaries, 'complete': sum(row['status'] == 'complete' for row in rows), 'rows': rows}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(artifact, indent=2) + '\n')
    print(json.dumps({'complete': artifact['complete'], 'summaries': summaries}))


if __name__ == '__main__': main()
