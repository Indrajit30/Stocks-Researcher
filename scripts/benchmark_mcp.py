#!/usr/bin/env python3
"""Actual MCP client/server stdio benchmark using private synthetic fixture data."""
import argparse
import asyncio
import hashlib
import json
import os
import platform
import statistics
import sys
import time
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def measure(samples):
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters
    environment = {**os.environ, 'PYTHONPATH': str(ROOT), 'TELEMETRY_LOG': 'false', 'OTEL_ENABLED': 'false'}
    server = StdioServerParameters(command=sys.executable, args=['-B', str(ROOT / 'tests/mcp_fixture_server.py')],
                                  cwd=str(ROOT), env=environment)
    rows = []
    start = time.perf_counter()
    async with Client(server, read_timeout_seconds=15) as client:
        initialized_ms = (time.perf_counter() - start) * 1000
        tools = await client.list_tools()
        arguments = {'request': {'ticker': 'MSFT', 'metrics': ['revenue'], 'period': 'quarter',
                                'period_end': '2025-03-31', 'as_of': '2025-05-15'}}
        for index in range(samples):
            started = time.perf_counter()
            response = await client.call_tool('get_financial_metrics', arguments)
            elapsed = (time.perf_counter() - started) * 1000
            result = response.structured_content
            metric = (result.get('data') or {}).get('metrics', [{}])[0]
            rows.append({'sample': index, 'elapsed_ms': elapsed, 'is_error': response.is_error,
                'status': result['status'], 'value': metric.get('value'), 'unit': metric.get('unit'),
                'evidence_count': len(metric.get('evidence', [])), 'model_attempts': len(result['telemetry']['calls']),
                'estimated_cost_usd': result['telemetry']['estimated_cost_usd']})
    return {'initialize_ms': initialized_ms, 'tool_names': [tool.name for tool in tools.tools],
            'median_ms': statistics.median(row['elapsed_ms'] for row in rows), 'p95_ms': None,
            'correct_fixture_values': sum(row['value'] == '110' and row['unit'] == 'USD' and not row['is_error'] for row in rows),
            'rows': rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--samples', type=int, default=20)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.samples <= 25: parser.error('samples must be 1..25 (below the default process request-rate cap)')
    try:
        sdk = version('mcp')
    except Exception:
        parser.error('Use the separate requirements-mcp.lock environment')
    result = asyncio.run(measure(args.samples))
    source_hash = hashlib.sha256()
    for path in sorted((ROOT / 'backend').rglob('*.py')):
        source_hash.update(str(path.relative_to(ROOT)).encode()); source_hash.update(path.read_bytes())
    artifact = {'date_utc': datetime.now(timezone.utc).isoformat(), 'sdk_version': sdk,
        'python': platform.python_version(), 'platform': platform.platform(),
        'backend_source_sha256': source_hash.hexdigest(),
        'mcp_lock_sha256': hashlib.sha256((ROOT / 'requirements-mcp.lock').read_bytes()).hexdigest(),
        'fixture_sha256': hashlib.sha256((ROOT / 'tests/fixtures/companyfacts.json').read_bytes()).hexdigest(),
        'samples': args.samples, 'real_provider_calls': 0, 'actual_cost_usd': 0,
        'limits': 'Actual official SDK/stdin/stdout transport and local numeric proof path. Private temporary fixture DB; source providers mocked. One startup, sequential warm calls, no p95 for n<=25. Correct synthetic lookup values do not establish issuer/model quality. Startup includes fixture seeding/imports; not a production/live-provider latency estimate.', **result}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(artifact, indent=2) + '\n')
    print(json.dumps({key: artifact[key] for key in ('sdk_version', 'samples', 'initialize_ms', 'median_ms', 'correct_fixture_values', 'actual_cost_usd')}))


if __name__ == '__main__': main()
