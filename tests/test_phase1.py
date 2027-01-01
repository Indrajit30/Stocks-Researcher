"""Offline Phase 1 regression, concurrency, cache, budget and API tests."""
import asyncio
import contextvars
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

os.environ.update(FMP_API_KEY='fixture', OPENAI_API_KEY='fixture', NEWS_API_KEY='fixture',
                  SEC_USER_AGENT='Fixture (fixture@example.test)', EMBEDDING_DIMENSIONS='8',
                  OPENAI_MODEL='gpt-4o-mini', EMBEDDING_MODEL='text-embedding-3-small',
                  MODEL_FAST='gpt-4o-mini', MODEL_BALANCED='gpt-4o-mini', MODEL_STRONG='',
                  REPORT_VERIFY_CLAIMS='false', RESEARCH_EXACT_CACHE='false',
                  RESEARCH_LLM_JUDGE='true', RESEARCH_LLM_PLANNER='true', RESEARCH_ENABLED='true',
                  RETRIEVAL_MODE='dense', RERANK_REPORTS='false',
                  API_AUTH_TOKEN='', API_RATE_PER_MINUTE='1000', API_EXPENSIVE_PER_MINUTE='1000', OTEL_ENABLED='false',
                  PROVIDER_MIN_INTERVAL='0', TELEMETRY_LOG='false', USAGE_LEDGER_ENABLED='false')

from fastapi.testclient import TestClient
from backend import main as api
from backend.schemas.equity_report import EquityReport
from backend.services import cache, chunk_store, execution, report_workflow as workflow, vector_index
from backend.services.config import settings
from backend.services.embeddings import EmbeddingsClient
from backend.services.filing_summary_vector import embed_questions
from backend.services.ingestion import ingest
from backend.services.llm import LLMClient, shared_client
from backend.services.metrics import SeriesPoint, revenue_cagr, operating_margin, net_debt_to_ebitda
from backend.services.telemetry import BudgetExceeded, RequestCancelled, Trace, current_trace
from tests.fixture_runtime import FixtureRuntime

logging.getLogger('httpx').setLevel(logging.WARNING)


@contextmanager
def override_setting(name, value):
    old = getattr(settings, name)
    object.__setattr__(settings, name, value)
    try:
        yield
    finally:
        object.__setattr__(settings, name, old)


class Phase1Tests(unittest.TestCase):
    def test_parallel_provider_errors_keep_status_without_secrets(self):
        import requests
        for status in (402, 403, 429, 503):
            with self.subTest(status=status):
                response = NS(status_code=status, url='https://example.test/?apikey=private-key', text='private provider response')
                def fail():
                    raise requests.HTTPError('private-key in provider URL', response=response)
                values, errors = execution.parallel({'financial_snapshot': fail, 'profile': lambda: {'name': 'Fixture'}})
                self.assertEqual(values['profile']['name'], 'Fixture')
                self.assertEqual(errors[0]['http_status'], status)
                self.assertEqual(errors[0]['error_type'], 'HTTPError')
                self.assertNotIn('private', json.dumps(errors))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.patches = [patch.object(cache, 'CACHE_DIR', self.root / 'cache'),
                        patch.object(vector_index, 'INDEX_DIR', self.root / 'index'),
                        patch.object(chunk_store, 'INDEX_DIR', self.root / 'index')]
        for item in self.patches:
            item.start()
        shared_client.cache_clear()
        self.fixture = FixtureRuntime(delay=0.001)
        self.fixture.__enter__()

    def tearDown(self):
        self.fixture.__exit__()
        shared_client.cache_clear()
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def report(self, **kwargs):
        return api.equity_report('MSFT', **kwargs)

    def test_shared_index_one_summary_and_batch_preserve_evidence(self):
        with patch.object(workflow, 'build_or_load_index', wraps=workflow.build_or_load_index) as build:
            report = self.report()
        self.assertEqual(report['status'], 'complete')
        self.assertEqual(build.call_count, 1)
        self.assertEqual(self.fixture.counts['executive_calls'], 1)
        self.assertEqual(self.fixture.counts['llm_calls'], 14)
        self.assertEqual(self.fixture.counts['embedding_requests'], 2)
        self.assertEqual(len(report['sections']), 4)
        self.assertEqual(report['filing']['report_date'], '2025-09-30')
        for section in report['sections']:
            self.assertTrue(section['citations'])
            for citation in section['citations']:
                evidence = api.filing_chunk('MSFT', report['filing']['form'], report['filing']['filing_date'],
                                            citation['chunk_id'], report['filing']['index_id'])
                self.assertTrue(evidence['found'])
        telemetry = report['_telemetry']
        self.assertEqual(len(telemetry['calls']), 16)
        self.assertTrue(telemetry['usage_complete'])
        self.assertGreater(telemetry['estimated_cost_usd'], 0)

    def test_query_batch_mapping_and_cache(self):
        vectors = embed_questions(['query one', 'query two', 'query three'])
        self.assertEqual(len(vectors), 3)
        self.assertNotEqual(vectors[0], vectors[1])
        self.assertEqual(embed_questions(['query three', 'query one']), [vectors[2], vectors[0]])
        self.assertEqual(self.fixture.counts['embedding_requests'], 1)

    def test_rag_query_evidence_mapping(self):
        original = workflow.retrieve_evidence
        batches = []
        def retrieve(*args):
            evidence, citations = original(*args)
            # A distinct evidence ID for each query exposes any cross-question reuse.
            marker = f'query_evidence_{len(batches)}'
            batches.append(marker)
            return [{'chunk_id': marker, 'text': marker}], [
                {'chunk_id': marker, 'section': 'fixture', 'source_url': 'https://example.test'}]
        def generate(question, evidence, citations):
            i = workflow.QUESTIONS.index(question)
            self.assertEqual(evidence[0]['chunk_id'], f'query_evidence_{i}')
            self.assertEqual(citations[0]['chunk_id'], evidence[0]['chunk_id'])
            return {'answer': '- ' + evidence[0]['text'], 'citations': citations}
        with patch.object(workflow, 'retrieve_evidence', side_effect=retrieve), patch.object(workflow, 'generate_answer', side_effect=generate):
            report = self.report()
        for i, section in enumerate(report['sections']):
            self.assertEqual(section['citations'][0]['chunk_id'], f'query_evidence_{i}')

    def test_final_synthesis_runs_after_analysis_and_includes_financing(self):
        original = workflow.generate_one_page_summary
        captured = []
        def summary(*args, **kwargs):
            captured.append(kwargs['rag_sections'])
            self.assertEqual(self.fixture.counts['llm_calls'], 13)
            return original(*args, **kwargs)
        with patch.object(workflow, 'generate_one_page_summary', side_effect=summary):
            self.report()
        self.assertEqual(len(captured), 1)
        self.assertTrue(captured[0]['capex_financing']['financing_and_capital_allocation'])
        self.assertEqual(len(captured[0]['swot']), 4)

    def test_report_hit_and_reindex_and_refresh(self):
        first = self.report()
        self.fixture.counts.clear()
        cached = self.report()
        self.assertEqual(cached['cache_status'], 'hit')
        self.assertEqual(dict(self.fixture.counts), {})
        self.assertEqual(first['report_id'], cached['report_id'])
        self.assertNotEqual(first['request_id'], cached['request_id'])
        self.assertEqual(cached['_telemetry']['calls'], [])
        refreshed = self.report(refresh=True)
        self.assertEqual(refreshed['cache_status'], 'refresh')
        self.assertEqual(self.fixture.counts['embedding_requests'], 0)
        self.assertEqual(self.fixture.counts['http_calls'], 1)  # news only; immutable filing reused
        self.fixture.counts.clear()
        reindexed = self.report(reindex=True)
        self.assertEqual(reindexed['cache_status'], 'refresh')
        self.assertEqual(self.fixture.counts['embedding_requests'], 1)
        self.assertEqual(self.fixture.counts['executive_calls'], 1)

    def test_identical_concurrent_misses_single_flight(self):
        with patch.object(workflow, 'build_or_load_index', wraps=workflow.build_or_load_index) as build:
            with ThreadPoolExecutor(max_workers=6) as pool:
                reports = list(pool.map(lambda _: self.report(), range(6)))
        self.assertEqual(build.call_count, 1)
        self.assertEqual(self.fixture.counts['executive_calls'], 1)
        self.assertEqual(self.fixture.counts['fmp_calls'], 4)
        self.assertEqual(len({r['report_id'] for r in reports}), 1)

    def test_concurrent_reindex_and_refresh_coalesce(self):
        self.report()
        self.fixture.counts.clear()
        barrier = threading.Barrier(4)
        def generate(_):
            barrier.wait()
            return self.report(refresh=True, reindex=True)
        with ThreadPoolExecutor(max_workers=4) as pool:
            reports = list(pool.map(generate, range(4)))
        self.assertEqual(self.fixture.counts['embedding_requests'], 1)
        self.assertEqual(self.fixture.counts['executive_calls'], 1)
        self.assertEqual(len({r['report_id'] for r in reports}), 1)

    def test_atomic_cache_single_flight_across_processes(self):
        # Exercise OS locks independently of provider doubles or Python thread locks.
        code = '''import sys, time
from pathlib import Path
from backend.services import cache
cache.CACHE_DIR = Path(sys.argv[1])
def load():
    with (cache.CACHE_DIR / 'loads.txt').open('a') as f: f.write('load\\n')
    time.sleep(0.05)
    return {'ok': True}
assert cache.remember('process_test', {}, load)['value']['ok']
'''
        processes = [subprocess.Popen([sys.executable, '-B', '-c', code, str(cache.CACHE_DIR)],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(3)]
        for process in processes:
            out, err = process.communicate(timeout=20)
            self.assertEqual(process.returncode, 0, err.decode())
        self.assertEqual((cache.CACHE_DIR / 'loads.txt').read_text().splitlines(), ['load'])

    def test_ttl_news_parameters_and_filing_change(self):
        first = self.report()
        workflow.cached_news('MSFT', days=2, limit=3)
        workflow.cached_news('MSFT', days=3, limit=3)
        self.assertEqual(len(list(cache.CACHE_DIR.glob('news_v2_*.json'))), 3)
        for path in cache.CACHE_DIR.glob('news_v2_*.json'):
            os.utime(path, (0, 0))
        self.fixture.counts.clear()
        self.assertEqual(self.report()['cache_status'], 'miss')
        self.assertEqual(self.fixture.counts['http_calls'], 1)
        original = self.fixture.metadata
        def amended(*args, **kwargs):
            row = original(*args, **kwargs)
            return {**row, 'form': '10-Q/A', 'accession_number': '0000000001-25-000002'}
        with patch.object(self.fixture, 'metadata', side_effect=amended):
            second = self.report(refresh=True)
        self.assertNotEqual(first['filing']['index_id'], second['filing']['index_id'])
        self.assertTrue(api.filing_chunk('MSFT', '10-Q', first['filing']['filing_date'],
                                        first['sections'][0]['citations'][0]['chunk_id'], first['filing']['index_id'])['found'])

    def test_unchanged_metadata_check_does_not_invalidate_report(self):
        first = self.report()
        for path in cache.CACHE_DIR.glob('filing_metadata_*.json'):
            os.utime(path, (0, 0))
        self.fixture.counts.clear()
        second = self.report()
        self.assertEqual(second['cache_status'], 'hit')
        self.assertEqual(first['report_id'], second['report_id'])
        self.assertEqual(self.fixture.counts['sec_metadata_checks'], 1)
        self.assertEqual(self.fixture.counts['llm_calls'], 0)

    def test_index_invalidation_dimensions_and_corruption(self):
        report = self.report()
        manifest = vector_index.INDEX_DIR / report['filing']['index_id'] / 'manifest.json'
        manifest.write_text('{}')
        self.fixture.counts.clear()
        self.report(refresh=True)
        self.assertEqual(self.fixture.counts['embedding_requests'], 1)
        old = vector_index.index_identity('MSFT', '10-Q', '2025-11-01', [{'text': 'one'}])
        with override_setting('embedding_dimensions', 9):
            new = vector_index.index_identity('MSFT', '10-Q', '2025-11-01', [{'text': 'one'}])
        self.assertNotEqual(cache.digest(old), cache.digest(new))

    def test_failure_isolation_redaction_and_partial_not_cached(self):
        with patch.object(workflow, '_ask_from_filing_chunks', side_effect=RuntimeError('apiKey=DO-NOT-EXPOSE')):
            report = self.report()
        self.assertEqual(report['status'], 'partial')
        self.assertEqual(len(report['_errors']), 8)
        self.assertNotIn('DO-NOT-EXPOSE', json.dumps(report))
        self.assertTrue(report['sections'][0]['citations'])
        self.assertTrue(api.build_equity_pdf(report).startswith(b'%PDF'))
        self.assertEqual(list(cache.CACHE_DIR.glob('equity_report_v3_*.json')), [])
        self.assertEqual(self.report()['status'], 'complete')

    def test_source_failure_and_schema_failure_return_partial(self):
        with patch.object(workflow, 'latest_metadata', side_effect=RuntimeError('key=secret')):
            report = self.report()
        self.assertEqual(report['status'], 'partial')
        self.assertEqual(self.fixture.counts['executive_calls'], 0)
        self.assertEqual(report['filing']['source_url'], None)
        with patch.object(workflow, 'generate_one_page_summary', return_value={
                'as_of': '2025-11-01', 'bullets': [], '_meta': {'failed': True}}):
            report = self.report()
        self.assertEqual(report['status'], 'partial')
        self.assertEqual(report['_errors'][0]['step'], 'executive_synthesis')

    def test_api_schema_and_pdf_snapshot_do_not_regenerate(self):
        with TestClient(api.app) as client:
            response = client.get('/equity_report', params={'ticker': 'MSFT'})
            self.assertEqual(response.status_code, 200, response.text)
            report = response.json()
            self.assertIn('_errors', report)
            self.assertIn('_timings_ms', report)
            self.assertEqual(response.headers['X-Request-ID'], report['request_id'])
            self.fixture.counts.clear()
            pdf = client.get('/equity_report.pdf', params={'ticker': 'MSFT', 'report_id': report['report_id'],
                                                          'refresh': 'true', 'reindex': 'true'})
            self.assertEqual(pdf.status_code, 200, pdf.text[:100] if pdf.status_code != 200 else '')
            self.assertTrue(pdf.content.startswith(b'%PDF'))
            self.assertEqual(dict(self.fixture.counts), {})
            mismatch = client.get('/equity_report.pdf', params={'ticker': 'AAPL', 'report_id': report['report_id']})
            self.assertEqual(mismatch.status_code, 404)
            self.assertEqual(client.get('/report', params={'ticker': 'MSFT'}).status_code, 200)
            chunks = client.get('/filings/latest/chunks', params={'ticker': 'MSFT'})
            self.assertEqual(chunks.status_code, 200)
            self.assertTrue(chunks.json()['chunks'])
            news = client.get('/news', params={'ticker': 'MSFT', 'days': 2, 'limit': 3})
            self.assertFalse(news.json()['cached'])
            news_hit = client.get('/news', params={'ticker': 'MSFT', 'days': 2, 'limit': 3})
            self.assertTrue(news_hit.json()['cached'])

    def test_input_validation_blocks_paths_and_invalid_parameters(self):
        with TestClient(api.app) as client:
            for params in ({'ticker': '../../secret'}, {'ticker': 'MSFT', 'days': '-1'},
                           {'ticker': 'MSFT', 'limit': '101'}):
                self.assertEqual(client.get('/news', params=params).status_code, 422)
            self.assertEqual(client.post('/report', json={'ticker': '../secret'}).status_code, 422)
        self.assertEqual(dict(self.fixture.counts), {})
        with self.assertRaises(ValueError):
            cache.load_cache('../../secret')

    def test_budget_deadline_and_cancellation(self):
        trace = Trace()
        with override_setting('max_calls', 1):
            trace.reserve(settings.model, 100, 100)
            with self.assertRaises(BudgetExceeded):
                trace.reserve(settings.model, 100, 100)
        trace = Trace(started=time.monotonic() - settings.deadline - 1)
        token = current_trace.set(trace)
        try:
            values, errors = execution.parallel({'late': lambda: 'not called'})
            self.assertEqual(values, {})
            self.assertTrue(errors)
            self.assertEqual(self.report()['status'], 'partial')
        finally:
            current_trace.reset(token)
        trace = Trace()
        trace.cancelled.set()
        token = current_trace.set(trace)
        try:
            with self.assertRaises(RequestCancelled):
                LLMClient().summarize('fixture', 'fixture')
            with self.assertRaises(RequestCancelled):
                cache.save_cache('cancelled.json', {})
            self.assertFalse((cache.CACHE_DIR / 'cancelled.json').exists())
        finally:
            current_trace.reset(token)

    def test_http_disconnect_and_task_cancellation(self):
        async def exercise(disconnect):
            trace = Trace()
            token = current_trace.set(trace)
            entered = threading.Event()
            def slow(*args):
                entered.set()
                trace.cancelled.wait(2)
                return {}
            request = NS(is_disconnected=lambda: asyncio.sleep(0, result=disconnect))
            try:
                with patch.object(api, 'equity_report', side_effect=slow):
                    task = asyncio.create_task(api.equity_report_http(request, 'MSFT'))
                    if disconnect:
                        with self.assertRaises(api.HTTPException) as raised:
                            await task
                        self.assertEqual(raised.exception.status_code, 499)
                    else:
                        while not entered.is_set():
                            await asyncio.sleep(0.001)
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    self.assertTrue(trace.cancelled.is_set())
            finally:
                trace.cancelled.set()
                current_trace.reset(token)
        asyncio.run(exercise(True))
        asyncio.run(exercise(False))

    def test_deadline_endpoint_returns_partial_and_capacity_is_bounded(self):
        import httpx
        async def exercise():
            release = threading.Event()
            entered = threading.Event()
            def slow(ticker, *args):
                entered.set()
                release.wait(0.1)
                return workflow.deadline_report(ticker, current_trace.get())
            transport = httpx.ASGITransport(app=api.app)
            try:
                with patch.object(api, 'admission', threading.BoundedSemaphore(1)), patch.object(api, 'equity_report', side_effect=slow):
                    async with httpx.AsyncClient(transport=transport, base_url='http://fixture') as client:
                        first = asyncio.create_task(client.get('/equity_report', params={'ticker': 'MSFT'}))
                        while not entered.is_set():
                            await asyncio.sleep(0.001)
                        # Health stays responsive while the synchronous provider work is running.
                        health = await client.get('/health')
                        self.assertEqual(health.status_code, 200)
                        second = await client.get('/equity_report', params={'ticker': 'AAPL'})
                        self.assertEqual(second.status_code, 503)
                        # Force the request deadline without waiting the default 180 seconds.
                        with override_setting('deadline', 0.005):
                            response = await first
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.json()['status'], 'partial')
                        self.assertEqual(response.json()['_errors'][0]['error_type'], 'BudgetExceeded')
            finally:
                release.set()
                # Let the in-flight fixture leave the bounded worker before cleanup.
                await asyncio.sleep(0.01)
        asyncio.run(exercise())

    def test_transient_retry_is_bounded_and_permanent_errors_not_retried(self):
        import requests
        attempts = []
        def transient():
            attempts.append(1)
            if len(attempts) == 1:
                response = NS(status_code=429, headers={'Retry-After': '0'})
                raise requests.HTTPError(response=response)
            return 'ok'
        with patch.object(execution, 'pause'):
            self.assertEqual(execution.retry_call('fixture', transient), 'ok')
        self.assertEqual(len(attempts), 2)
        permanent = NS(status_code=403, headers={})
        with patch.object(execution, 'pause') as sleep:
            with self.assertRaises(requests.HTTPError):
                execution.retry_call('fixture', lambda: (_ for _ in ()).throw(requests.HTTPError(response=permanent)))
            sleep.assert_not_called()

    def test_cost_telemetry_cached_tokens_and_unknown_usage(self):
        trace = Trace()
        reserved = trace.reserve(settings.model, 1000, 100)
        trace.usage(settings.model, NS(prompt_tokens=1000, completion_tokens=100,
                                      prompt_tokens_details=NS(cached_tokens=500)), reserved)
        self.assertAlmostEqual(trace.snapshot()['estimated_cost_usd'], 0.0001725)
        trace.usage(settings.model, None, (0, 0))
        self.assertFalse(trace.snapshot()['usage_complete'])

    def test_deterministic_metrics(self):
        growth = revenue_cagr([SeriesPoint(2024, 100), SeriesPoint(2025, 110)])
        self.assertAlmostEqual(growth[0], 0.1)
        self.assertEqual(growth[1], 1)
        self.assertIsNone(revenue_cagr([SeriesPoint(2024, 0), SeriesPoint(2025, 10)]))
        self.assertIsNone(operating_margin(10, 0))
        self.assertIsNone(net_debt_to_ebitda(20, 10, 0))
        self.assertEqual(net_debt_to_ebitda(5, 10, 5), -1)


if __name__ == '__main__':
    unittest.main()
