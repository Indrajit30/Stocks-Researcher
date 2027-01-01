"""Offline local-job contracts, reconnect, lifecycle and operational safeguards."""
import json
import asyncio
import threading
import time
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

from tests import test_phase3 as phase3
from backend import main as api
from backend import job_routes
from backend.schemas.jobs import JobRequest
from backend.schemas.research import ResearchResponse
from backend.services.jobs import JobStore, TERMINAL
from backend.services.operations import operations, rate_gate, ready
from backend.services.telemetry import Trace, emit


@contextmanager
def policy(**changes):
    previous = {key: getattr(operations, key) for key in changes}
    try:
        for key, value in changes.items(): object.__setattr__(operations, key, value)
        with rate_gate.lock: rate_gate.windows.clear()
        yield
    finally:
        for key, value in previous.items(): object.__setattr__(operations, key, value)
        with rate_gate.lock: rate_gate.windows.clear()


class Phase4Tests(unittest.TestCase):
    def setUp(self):
        phase3.Phase3Tests.setUp(self)
        self.store = JobStore(self.root / 'jobs.sqlite3')
        self.route_patch = patch.object(job_routes, 'job_store', self.store)
        self.route_patch.start()
        self.store_patch = patch('backend.services.jobs.job_store', self.store)
        self.store_patch.start()
        with rate_gate.lock: rate_gate.windows.clear()

    def tearDown(self):
        for trace in list(self.store.traces.values()): trace.cancelled.set()
        deadline = time.monotonic() + 3
        while self.store.traces and time.monotonic() < deadline: time.sleep(.005)
        self.assertFalse(self.store.traces, 'Test left a worker running')
        self.route_patch.stop()
        self.store_patch.stop()
        phase3.Phase3Tests.tearDown(self)

    def body(self, **updates):
        request = phase3.Phase3Tests.request(self, **updates)
        return {'kind': 'research', 'research': request.model_dump(mode='json')}

    def wait(self, client, job_id):
        for _ in range(300):
            response = client.get(f'/research/jobs/{job_id}')
            self.assertEqual(response.status_code, 200, response.text)
            if response.json()['status'] in TERMINAL: return response.json()
            time.sleep(.005)
        self.fail('Job did not complete')

    def test_job_result_sse_replay_and_pdf_preserve_sync_contract(self):
        with TestClient(api.app) as client:
            response = client.post('/research/jobs', json=self.body(), headers={'Idempotency-Key': 'request_1234'})
            self.assertEqual(response.status_code, 202, response.text)
            job_id = response.json()['id']
            job = self.wait(client, job_id)
            self.assertEqual(job['status'], 'complete')
            self.assertEqual(job['result']['claims'][0]['numbers'][0]['value'], '110')
            self.assertEqual(job['result']['telemetry']['calls'], [])
            full = client.get(f'/research/jobs/{job_id}/events')
            self.assertIn('event: final', full.text)
            self.assertIn('event: section', full.text)
            self.assertIn('"verification":"supported"', full.text)
            sequences = [int(line[4:]) for line in full.text.splitlines() if line.startswith('id: ')]
            self.assertEqual(sequences, list(range(1, job['seq'] + 1)))
            replay = client.get(f'/research/jobs/{job_id}/events', headers={'Last-Event-ID': str(sequences[-2])})
            self.assertEqual(replay.text.count('id: '), 1)
            self.assertIn(f'id: {sequences[-1]}', replay.text)
            self.assertEqual(client.get(f'/research/jobs/{job_id}/events?after={job["seq"] + 1}').status_code, 409)
            self.assertEqual(client.get(f'/research/jobs/{job_id}/events?after=-1').status_code, 422)
            rid = job['result']['research_id']
            self.assertTrue(client.get(f'/research/{rid}.pdf?ticker=MSFT').content.startswith(b'%PDF'))
            self.assertEqual(client.post('/research', json=self.body()['research']).status_code, 200)

    def test_duplicate_submission_is_exactly_one_job_and_conflicts_fail(self):
        with TestClient(api.app) as client:
            headers = {'Idempotency-Key': 'same_request_123'}
            first = client.post('/research/jobs', json=self.body(), headers=headers).json()
            second = client.post('/research/jobs', json=self.body(), headers=headers).json()
            self.assertEqual(first['id'], second['id'])
            conflict = client.post('/research/jobs', json=self.body(as_of='2025-05-16'), headers=headers)
            self.assertEqual(conflict.status_code, 409)
            self.wait(client, first['id'])
            with self.store.connect() as conn: self.assertEqual(conn.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 1)

    def test_cancel_does_not_publish_late_result_or_rerun_on_reconnect(self):
        entered, release = threading.Event(), threading.Event()
        def slow(request):
            entered.set(); release.wait(1)
            return ResearchResponse(request_id='stub', ticker='MSFT', as_of=request.as_of, mode='standard', status='abstained', answer='Unavailable')
        with patch('backend.services.research_graph.run_research', side_effect=slow) as run, TestClient(api.app) as client:
            try:
                job_id = client.post('/research/jobs', json=self.body()).json()['id']
                self.assertTrue(entered.wait(1))
                self.assertEqual(client.delete(f'/research/jobs/{job_id}').json()['status'], 'cancelled')
                text = client.get(f'/research/jobs/{job_id}/events').text
                self.assertIn('cancelled', text)
                self.assertNotIn('event: final', text)
                self.assertEqual(run.call_count, 1)
                self.assertIsNone(client.get(f'/research/jobs/{job_id}').json()['result'])
            finally: release.set()

    def test_stream_heartbeat_and_disconnect_keeps_job_running(self):
        self.store.initialize()
        request = JobRequest.model_validate(self.body())
        from backend.services.execution import admission
        # Keep the worker running while the stream sends a real heartbeat.
        release = threading.Event()
        def slow(req):
            release.wait(2)
            return ResearchResponse(request_id='stub', ticker='MSFT', as_of=req.as_of, mode='standard', status='abstained', answer='Unavailable')
        with policy(heartbeat_seconds=.01), patch('backend.services.research_graph.run_research', side_effect=slow), TestClient(api.app) as client:
            job_id = client.post('/research/jobs', json=self.body()).json()['id']
            timer = threading.Timer(.35, release.set); timer.start()
            try:
                response = client.get(f'/research/jobs/{job_id}/events')
                self.assertIn(': heartbeat', response.text)
                self.assertIn('event: final', response.text)
                self.assertEqual(self.store.get(job_id, 'local-workspace')['status'], 'abstained')
            finally: release.set(); timer.join()

    def test_restart_and_ttl_are_persisted_without_paid_reexecution(self):
        with TestClient(api.app) as client:
            job_id = client.post('/research/jobs', json=self.body()).json()['id']
            self.wait(client, job_id)
            reopened = JobStore(self.store.path)
            self.assertEqual(reopened.get(job_id, 'local-workspace')['status'], 'complete')
            with reopened.connect() as conn: conn.execute("UPDATE jobs SET status='running', result=NULL WHERE id=?", (job_id,))
            recovered = JobStore(self.store.path)
            self.assertEqual(recovered.get(job_id, 'local-workspace')['status'], 'failed')
            self.assertIn('WorkerRestart', json.dumps(recovered.events(job_id, 'local-workspace')[0]))
            with recovered.connect() as conn: conn.execute('UPDATE jobs SET expires=0 WHERE id=?', (job_id,))
            with self.assertRaises(HTTPException) as error: recovered.get(job_id, 'local-workspace')
            self.assertEqual(error.exception.status_code, 404)
            with recovered.connect() as conn: self.assertEqual(conn.execute('SELECT COUNT(*) FROM job_events').fetchone()[0], 0)

    def test_auth_covers_stream_results_pdf_and_legacy_endpoints(self):
        token = 'test-workspace-token-with-at-least-32-characters'
        with policy(auth_token=token), TestClient(api.app) as client:
            self.assertEqual(client.get('/health').status_code, 200)
            for path in ('/metrics', '/equity_report?ticker=MSFT', '/research/abc.pdf?ticker=MSFT', '/research/jobs/abc/events'):
                denied = client.get(path)
                self.assertEqual(denied.status_code, 401)
                self.assertNotIn(token, denied.text)
            self.assertEqual(client.post('/research/jobs', json=self.body()).status_code, 401)
            headers = {'Authorization': 'Bearer ' + token}
            job_id = client.post('/research/jobs', json=self.body(), headers=headers).json()['id']
            # Store ownership is checked even after authentication.
            with self.assertRaises(HTTPException): self.store.get(job_id, 'another-owner')
            self.assertEqual(client.get(f'/research/jobs/{job_id}', headers=headers).status_code, 200)

    def test_rate_limit_input_errors_cors_and_readiness_are_safe(self):
        with policy(rate_per_minute=2), TestClient(api.app) as client:
            self.assertEqual(client.get('/health').status_code, 200)
            self.assertEqual(client.get('/health').status_code, 200)
            limited = client.get('/health')
            self.assertEqual(limited.status_code, 429)
            self.assertIn('Retry-After', limited.headers)
            self.assertIn('X-Request-ID', limited.headers)
        with policy(expensive_per_minute=1), TestClient(api.app) as client:
            self.assertEqual(client.post('/research/jobs', json={'kind': 'unknown', 'secret': 'DONT-ECHO'}).status_code, 422)
            self.assertEqual(client.post('/research/jobs', json=self.body()).status_code, 429)
        with policy(), TestClient(api.app) as client:
            invalid = client.post('/research/jobs', json={'kind': 'unknown', 'secret': 'DONT-ECHO'})
            self.assertNotIn('DONT-ECHO', invalid.text)
            self.assertEqual(client.post('/research/jobs', content='x' * 32769).status_code, 413)
            allowed = client.options('/research/jobs', headers={'Origin': 'http://localhost:5173', 'Access-Control-Request-Method': 'POST'})
            self.assertEqual(allowed.headers.get('Access-Control-Allow-Origin'), 'http://localhost:5173')
            denied = client.options('/research/jobs', headers={'Origin': 'https://unlisted.test', 'Access-Control-Request-Method': 'POST'})
            self.assertNotIn('Access-Control-Allow-Origin', denied.headers)
            self.assertEqual(client.get('/ready').status_code, 200)
            self.assertEqual(client.get('/metrics').json()['scope'], 'process_since_start')
            with patch('backend.services.config.pricing_table', side_effect=ValueError()):
                self.assertFalse(ready()['pricing'])

    def test_report_jobs_emit_provisional_sections_and_same_report_pdf(self):
        with TestClient(api.app) as client:
            response = client.post('/research/jobs', json={'kind': 'report', 'ticker': 'MSFT'})
            self.assertEqual(response.status_code, 202, response.text)
            job = self.wait(client, response.json()['id'])
            self.assertEqual(job['status'], 'complete')
            events = client.get(f'/research/jobs/{job["id"]}/events').text
            self.assertIn('"verification":"provisional"', events)
            self.assertEqual(len(job['result']['sections']), 4)
            self.assertEqual(self.fixture.counts['executive_calls'], 1)
            report_id = job['result']['report_id']
            pdf = client.get(f'/equity_report.pdf?ticker=MSFT&report_id={report_id}')
            self.assertTrue(pdf.content.startswith(b'%PDF'))

    def test_storage_and_stream_capacity_fail_before_work(self):
        with policy(job_max_records=1), TestClient(api.app) as client:
            first = client.post('/research/jobs', json=self.body()).json()
            self.wait(client, first['id'])
            self.assertEqual(client.post('/research/jobs', json=self.body()).status_code, 503)
            slots = self.store.stream_slots
            for _ in range(operations.max_streams): self.assertTrue(slots.acquire(blocking=False))
            try: self.assertEqual(client.get(f'/research/jobs/{first["id"]}/events').status_code, 503)
            finally:
                for _ in range(operations.max_streams): slots.release()

    def test_metadata_export_never_includes_documents_or_credentials(self):
        from backend.services.telemetry_export import export_trace
        from unittest.mock import MagicMock
        tracer = MagicMock()
        trace = Trace(); trace.event('source', cache='hit', document='DO-NOT-EXPORT', api_key='SECRET')
        with patch('backend.services.telemetry_export.exporter', return_value=tracer): export_trace(trace)
        serialized = str(tracer.mock_calls)
        self.assertNotIn('DO-NOT-EXPORT', serialized)
        self.assertNotIn('SECRET', serialized)
        self.assertIn('request.id', serialized)

    def test_disconnect_closes_only_stream_and_reconnect_does_not_resubmit(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        release = threading.Event()
        def slow(req):
            release.wait(2)
            return ResearchResponse(request_id='stub', ticker='MSFT', as_of=req.as_of, mode='standard', status='abstained', answer='Unavailable')
        with patch('backend.services.research_graph.run_research', side_effect=slow) as run:
            job = self.store.submit(JobRequest.model_validate(self.body()), 'local-workspace')
            async def disconnect():
                request = SimpleNamespace(state=SimpleNamespace(owner='local-workspace'), is_disconnected=AsyncMock(side_effect=[False, True]))
                response = await job_routes.events(job['id'], request, after=0, last_event_id=None)
                return [part async for part in response.body_iterator]
            try:
                self.assertTrue(asyncio.run(disconnect()))
                self.assertFalse(self.store.traces[job['id']].cancelled.is_set())
                self.assertNotIn(self.store.get(job['id'], 'local-workspace')['status'], TERMINAL)
                self.assertEqual(run.call_count, 1)
            finally: release.set()

    def test_worker_errors_are_safe_and_admission_prevents_unbounded_queue(self):
        with patch('backend.services.research_graph.run_research', side_effect=RuntimeError('DO-NOT-EXPOSE-CREDENTIAL')), TestClient(api.app) as client:
            job_id = client.post('/research/jobs', json=self.body()).json()['id']
            self.assertEqual(self.wait(client, job_id)['status'], 'failed')
            events = client.get(f'/research/jobs/{job_id}/events').text
            self.assertNotIn('DO-NOT-EXPOSE-CREDENTIAL', events)
            self.assertIn('RuntimeError', events)
        from backend.services.execution import admission
        from backend.services.config import settings
        for _ in range(settings.max_reports): self.assertTrue(admission.acquire(blocking=False))
        try:
            with TestClient(api.app) as client: self.assertEqual(client.post('/research/jobs', json=self.body()).status_code, 503)
        finally:
            for _ in range(settings.max_reports): admission.release()

    def test_labeled_metrics_handle_abstention_units_and_small_samples(self):
        from backend.services.evaluation import numeric_equal, retrieval_metrics, wilson
        metrics = retrieval_metrics(['wrong', 'correct', 'correct'], ['correct'], k=3)
        self.assertEqual(metrics['recall_at_k'], 1)
        self.assertEqual(metrics['mrr_at_k'], .5)
        self.assertIsNone(retrieval_metrics([], [])['recall_at_k'])
        self.assertTrue(numeric_equal('100.00001', '100'))
        self.assertFalse(numeric_equal('nan', '100'))
        interval = wilson(12, 12)
        self.assertLess(interval[0], .8)
        self.assertEqual(interval[1], 1)

    def test_second_worker_process_cannot_recover_a_live_workers_jobs(self):
        import subprocess
        import sys
        self.store.initialize()
        source = '''
import sys
from fastapi import HTTPException
from backend.services.jobs import JobStore
try:
    JobStore(sys.argv[1]).initialize()
except HTTPException as exc:
    assert exc.status_code == 503
    print('second worker rejected')
else:
    raise AssertionError('a second process acquired the local job catalog')
'''
        child = subprocess.run([sys.executable, '-B', '-c', source, str(self.store.path)], capture_output=True, text=True, timeout=5)
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertIn('second worker rejected', child.stdout)
