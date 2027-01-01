"""Local operational policy: optional shared-workspace auth and bounded admission."""
import hashlib
import hmac
import os
import math
import sqlite3
import threading
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass

from fastapi import HTTPException, Request
from backend.services.config import ROOT  # Loads the repository .env before policy defaults.


@dataclass(frozen=True)
class Operations:
    auth_token: str = os.getenv('API_AUTH_TOKEN', '')
    cors_origins: tuple = tuple(x.strip() for x in os.getenv('CORS_ORIGINS', 'http://localhost:5173,http://127.0.0.1:5173').split(',') if x.strip())
    rate_per_minute: int = int(os.getenv('API_RATE_PER_MINUTE', '120'))
    expensive_per_minute: int = int(os.getenv('API_EXPENSIVE_PER_MINUTE', '12'))
    job_ttl: int = int(os.getenv('JOB_TTL_SECONDS', '86400'))
    job_max_records: int = int(os.getenv('JOB_MAX_RECORDS', '1000'))
    max_streams: int = int(os.getenv('JOB_MAX_STREAMS', '16'))
    heartbeat_seconds: float = float(os.getenv('SSE_HEARTBEAT_SECONDS', '10'))

    def __post_init__(self):
        if self.auth_token and len(self.auth_token) < 32:
            raise ValueError('API_AUTH_TOKEN must be at least 32 characters')
        if '*' in self.cors_origins:
            raise ValueError('CORS_ORIGINS must be an explicit allowlist')
        if any(not math.isfinite(value) or value <= 0 for value in (self.rate_per_minute, self.expensive_per_minute,
                self.job_ttl, self.job_max_records, self.max_streams, self.heartbeat_seconds)):
            raise ValueError('Operational limits must be positive')
        if self.job_ttl > 7 * 86400 or self.job_max_records > 10000 or self.max_streams > 128:
            raise ValueError('Local job limits exceed safety bounds')


operations = Operations()


def identity(request: Request):
    if not operations.auth_token:
        return 'local-workspace'
    header = request.headers.get('Authorization', '')
    expected = 'Bearer ' + operations.auth_token
    if not hmac.compare_digest(header.encode(), expected.encode()):
        raise HTTPException(401, 'Authentication required.', headers={'WWW-Authenticate': 'Bearer'})
    # Rotating a workspace key also revokes access to old jobs. No token is stored.
    return hashlib.sha256(expected.encode()).hexdigest()


class RateGate:
    def __init__(self):
        self.lock = threading.Lock()
        self.windows = OrderedDict()

    def check(self, principal, expensive=False):
        now = time.monotonic()
        bucket = (principal, expensive)
        limit = operations.expensive_per_minute if expensive else operations.rate_per_minute
        with self.lock:
            start, count = self.windows.pop(bucket, (now, 0))
            if now - start >= 60:
                start, count = now, 0
            self.windows[bucket] = (start, count + 1)
            while len(self.windows) > 4096:
                self.windows.popitem(last=False)
            if count >= limit:
                raise HTTPException(429, 'Rate limit reached; retry later.',
                                    headers={'Retry-After': str(max(1, int(60 - (now - start))))})


rate_gate = RateGate()


class Metrics:
    """Bounded labels; no URLs, identities, questions, documents or secrets."""
    def __init__(self):
        self.lock = threading.Lock()
        self.counts = Counter()
        self.duration_ms = 0.0
        self.cost_usd = 0.0

    def record(self, status, trace):
        snapshot = trace.snapshot()
        with self.lock:
            self.counts[f'http_{status // 100}xx'] += 1
            self.duration_ms += snapshot['elapsed_ms']
            self.cost_usd += snapshot['estimated_cost_usd']
            for event in snapshot['events']:
                if event.get('cache') in ('hit', 'miss', 'refresh', 'coalesced'):
                    self.counts['cache_' + event['cache']] += 1
            self.counts['model_attempts'] += len(snapshot['calls'])
            self.counts['model_input_tokens'] += sum(call['input_tokens'] or 0 for call in snapshot['calls'])
            self.counts['model_output_tokens'] += sum(call['output_tokens'] or 0 for call in snapshot['calls'])
            self.counts['model_usage_missing'] += sum(call['usage_status'] == 'missing' for call in snapshot['calls'])

    def record_job(self, status, trace):
        data = trace.snapshot()
        with self.lock:
            self.counts['jobs_' + (status if status in ('complete', 'partial', 'abstained', 'clarification_required', 'failed', 'cancelled') else 'failed')] += 1
            self.counts['job_model_attempts'] += len(data['calls'])
            self.counts['job_input_tokens'] += sum(call['input_tokens'] or 0 for call in data['calls'])
            self.counts['job_output_tokens'] += sum(call['output_tokens'] or 0 for call in data['calls'])
            self.cost_usd += data['estimated_cost_usd']
            for event in data['events']:
                if event.get('cache') in ('hit', 'miss', 'refresh', 'coalesced'):
                    self.counts['job_cache_' + event['cache']] += 1
                if event.get('stage') == 'quality':
                    self.counts['job_supported_claims'] += event.get('supported', 0)
                    self.counts['job_unresolved_claims'] += event.get('unresolved', 0)

    def snapshot(self):
        with self.lock:
            return {'scope': 'process_since_start', 'counts': dict(self.counts),
                    'http_total_ms': round(self.duration_ms, 3),
                    'estimated_openai_cost_usd': round(self.cost_usd, 8)}


metrics = Metrics()


def ready():
    from backend.services.config import pricing_table
    from backend.services import cache
    checks = {'pricing': False, 'storage': False, 'jobs': False}
    try:
        pricing_table(); checks['pricing'] = True
        cache.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        # Actual write/remove probe, not just a mode-bit check; no provider access.
        import tempfile
        with tempfile.TemporaryFile(dir=cache.CACHE_DIR) as handle:
            handle.write(b'ready'); handle.flush()
        checks['storage'] = True
        from backend.services.jobs import job_store
        job_store.initialize(); checks['jobs'] = True
    except (OSError, ValueError, KeyError, HTTPException, sqlite3.Error):
        pass
    return checks
