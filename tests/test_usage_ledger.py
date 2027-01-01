"""Accounting tests use synthetic usage and isolated storage, never providers."""
import os
from pathlib import Path
import tempfile
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from backend.services.telemetry import Trace, emit
from backend.services.usage_ledger import connect


class UsageLedgerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / 'usage.sqlite3'
        self.env = patch.dict(os.environ, USAGE_LEDGER_ENABLED='true',
                              USAGE_DB_PATH=str(self.path), TELEMETRY_LOG='false', OTEL_ENABLED='false')
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.directory.cleanup()

    def test_cost_cached_tokens_and_idempotent_emission(self):
        trace = Trace()
        reservation = trace.reserve('gpt-4o-mini', 1000, 100)
        trace.usage('gpt-4o-mini', NS(prompt_tokens=100, completion_tokens=20,
                    prompt_tokens_details=NS(cached_tokens=40)), reservation)
        emit(trace)
        emit(trace)
        db = connect(self.path)
        try:
            row = db.execute('SELECT input_tokens, cached_input_tokens, output_tokens, estimated_cost_usd FROM usage_calls').fetchone()
            self.assertEqual(row[:3], (100, 40, 20))
            self.assertAlmostEqual(row[3], (60 * .15 + 40 * .075 + 20 * .6) / 1e6)
            self.assertEqual(db.execute('SELECT COUNT(*), usage_complete FROM usage_requests').fetchone(), (1, 1))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM usage_calls').fetchone()[0], 1)
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        finally:
            db.close()

    def test_unknown_and_interrupted_calls_are_not_free(self):
        trace = Trace()
        reservation = trace.reserve('gpt-4o-mini', 1000, 100)
        trace.usage('gpt-4o-mini', None, reservation)
        trace.reserve('gpt-4o-mini', 1000, 100)  # Process may stop before response.
        db = connect(self.path)
        try:
            self.assertEqual(db.execute('SELECT estimated_cost_usd, usage_status FROM usage_calls').fetchone(), (None, 'missing'))
            row = db.execute('SELECT usage_complete, reserved_calls, recorded_calls, reserved_cost_usd FROM usage_requests').fetchone()
            self.assertEqual(row[:3], (0, 2, 1))
            self.assertGreater(row[3], 0)
        finally:
            db.close()

    def test_parallel_calls_and_late_usage_are_recorded_once(self):
        trace = Trace()
        def call(_):
            reservation = trace.reserve('text-embedding-3-small', 100, 0)
            trace.usage('text-embedding-3-small', NS(prompt_tokens=10), reservation)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(call, range(12)))
        emit(trace)
        db = connect(self.path)
        try:
            self.assertEqual(db.execute('SELECT COUNT(*), SUM(input_tokens) FROM usage_calls').fetchone(), (12, 120))
            self.assertEqual(db.execute('SELECT reserved_calls, recorded_calls, usage_complete FROM usage_requests').fetchone(), (12, 12, 1))
        finally:
            db.close()

    def test_disabled_or_no_paid_calls_create_no_database(self):
        emit(Trace())
        self.assertFalse(self.path.exists())
        with patch.dict(os.environ, USAGE_LEDGER_ENABLED='false'):
            Trace().reserve('gpt-4o-mini', 10, 10)
        self.assertFalse(self.path.exists())

    def test_luna_cache_write_accounting_and_long_context_bound(self):
        trace = Trace()
        reservation = trace.reserve('gpt-6-luna', 1000, 100)
        self.assertAlmostEqual(reservation[1], (1000 * .125 + 100 * .5) / 1e6)
        trace.usage('gpt-6-luna', NS(prompt_tokens=100, completion_tokens=20,
                    prompt_tokens_details=NS(cached_tokens=40, cache_write_tokens=30)), reservation)
        self.assertAlmostEqual(trace.calls[0]['estimated_cost_usd'], (30 * .1 + 40 * .01 + 30 * .125 + 20 * .5) / 1e6)
        reservation = trace.reserve('gpt-6-luna', 1000, 100)
        trace.usage('gpt-6-luna', NS(prompt_tokens=100, completion_tokens=20), reservation)
        self.assertEqual(trace.calls[1]['cost_basis'], 'cache_write_upper_bound')
        self.assertAlmostEqual(trace.calls[1]['estimated_cost_usd'], (100 * .125 + 20 * .5) / 1e6)
        long_bound = Trace().reserve('gpt-6-luna', 300000, 100)
        self.assertAlmostEqual(long_bound[1], (300000 * .25 + 100 * .75) / 1e6)
        db = connect(self.path)
        try:
            self.assertEqual(db.execute('SELECT cache_write_tokens, cost_basis FROM usage_call_details WHERE request_id=? ORDER BY call_index', (trace.request_id,)).fetchall(),
                             [(30, 'token_rates'), (None, 'cache_write_upper_bound')])
        finally:
            db.close()
