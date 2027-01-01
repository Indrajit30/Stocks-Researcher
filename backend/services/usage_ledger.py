"""Private local accounting. Never persist prompts, documents or credentials."""
import json
import logging
import os
from pathlib import Path
import sqlite3
import time

from backend.services.config import ROOT


def ledger_path():
    path = Path(os.getenv('USAGE_DB_PATH', 'data/usage.sqlite3')).expanduser()
    return path if path.is_absolute() else ROOT / path


def connect(path=None):
    path = Path(path) if path is not None else ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Create privately before sqlite opens it; existing files are private too.
    fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)
    path.chmod(0o600)
    db = sqlite3.connect(path, timeout=5)
    db.execute('PRAGMA journal_mode=WAL')
    db.executescript('''
        CREATE TABLE IF NOT EXISTS usage_requests (
            request_id TEXT PRIMARY KEY, started_at REAL NOT NULL,
            observed_ns INTEGER NOT NULL, reserved_calls INTEGER NOT NULL,
            recorded_calls INTEGER NOT NULL, usage_complete INTEGER NOT NULL,
            estimated_cost_usd REAL NOT NULL, reserved_cost_usd REAL NOT NULL,
            pricing_version TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS usage_calls (
            request_id TEXT NOT NULL, call_index INTEGER NOT NULL,
            model TEXT NOT NULL, stage TEXT NOT NULL,
            input_tokens INTEGER, cached_input_tokens INTEGER,
            output_tokens INTEGER, usage_status TEXT NOT NULL,
            estimated_cost_usd REAL, elapsed_ms REAL,
            pricing_version TEXT NOT NULL, rates_json TEXT NOT NULL,
            PRIMARY KEY (request_id, call_index));
        CREATE TABLE IF NOT EXISTS usage_call_details (
            request_id TEXT NOT NULL, call_index INTEGER NOT NULL,
            cache_write_tokens INTEGER, cost_basis TEXT NOT NULL,
            PRIMARY KEY (request_id, call_index));
    ''')
    return db


def persist(trace):
    if os.getenv('USAGE_LEDGER_ENABLED', 'true').lower() != 'true':
        return
    try:
        with trace.lock:
            if not trace.reserved_calls:
                return  # Health checks and cache hits incur no model spend.
            snapshot = trace.snapshot()
            observed = time.time_ns()
            request = (trace.request_id, trace.started_wall, observed, trace.reserved_calls,
                       len(snapshot['calls']), int(snapshot['usage_complete']),
                       snapshot['estimated_cost_usd'], snapshot['reserved_cost_usd'],
                       snapshot['pricing_version'])
            calls = [(trace.request_id, index, call['model'], call['stage'],
                      call['input_tokens'], call['cached_input_tokens'], call['output_tokens'],
                      call['usage_status'], call['estimated_cost_usd'], call['elapsed_ms'],
                      snapshot['pricing_version'], json.dumps(trace.prices['models'][call['model']], sort_keys=True))
                     for index, call in enumerate(snapshot['calls'])]
        db = connect()
        try:
            with db:
                db.execute('''INSERT INTO usage_requests VALUES (?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(request_id) DO UPDATE SET
                    observed_ns=excluded.observed_ns, reserved_calls=excluded.reserved_calls,
                    recorded_calls=excluded.recorded_calls, usage_complete=excluded.usage_complete,
                    estimated_cost_usd=excluded.estimated_cost_usd,
                    reserved_cost_usd=excluded.reserved_cost_usd,
                    pricing_version=excluded.pricing_version
                    WHERE excluded.observed_ns >= usage_requests.observed_ns''', request)
                db.executemany('INSERT OR IGNORE INTO usage_calls VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', calls)
                db.executemany('INSERT OR IGNORE INTO usage_call_details VALUES (?,?,?,?)',
                    [(trace.request_id, index, call.get('cache_write_tokens'), call.get('cost_basis', 'token_rates'))
                     for index, call in enumerate(snapshot['calls'])])
        finally:
            db.close()
    except Exception:
        logging.getLogger('stocks.usage').warning('Local usage ledger write failed; check storage permissions and free space.')
