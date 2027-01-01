"""Single-process bounded local jobs with SQLite events/status/result persistence.

Not a durable distributed queue: interrupted jobs fail safely on process restart.
"""
import contextvars
import atexit
import fcntl
import json
import re
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException

from backend.services import cache
from backend.services.cache import digest
from backend.services.execution import admission, orchestrators
from backend.services.operations import operations, metrics
from backend.services.progress import progress_sink
from backend.services.telemetry import Trace, current_trace, emit

TERMINAL = {'complete', 'partial', 'abstained', 'clarification_required', 'failed', 'cancelled'}
_process_owners = {}
_process_lock = threading.Lock()


@atexit.register
def close_process_locks():
    # Keep exclusion for the process lifetime, then close before file finalizers.
    # Executor workers are joined by Python before ordinary atexit callbacks.
    for _, handle in _process_owners.values():
        handle.close()
    _process_owners.clear()


class JobStore:
    def __init__(self, path=None):
        self.path = Path(path) if path else cache.CACHE_DIR.parent / 'jobs.sqlite3'
        self.lock = threading.RLock()
        self.traces = {}
        self.initialized = False
        self.stream_slots = threading.BoundedSemaphore(operations.max_streams)

    @contextmanager
    def connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('PRAGMA journal_mode=WAL')
            with conn:
                yield conn
        finally:
            conn.close()

    def initialize(self):
        with self.lock:
            if self.initialized:
                return
            with _process_lock:
                key = str(self.path.resolve())
                if key not in _process_owners or _process_owners[key][0] != os.getpid():
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    handle = self.path.with_suffix('.worker.lock').open('a')
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        handle.close()
                        raise HTTPException(503, 'Local jobs require one worker process per data volume.') from None
                    _process_owners[key] = (os.getpid(), handle)
            with self.connect() as conn:
                conn.executescript('''
                    CREATE TABLE IF NOT EXISTS jobs (
                        id TEXT PRIMARY KEY, owner TEXT NOT NULL, request_key TEXT NOT NULL,
                        request_hash TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL,
                        created REAL NOT NULL, updated REAL NOT NULL, expires REAL NOT NULL,
                        request_id TEXT NOT NULL, result TEXT, seq INTEGER NOT NULL DEFAULT 0);
                    CREATE UNIQUE INDEX IF NOT EXISTS job_dedup ON jobs(owner, request_key);
                    CREATE TABLE IF NOT EXISTS job_events (
                        job_id TEXT NOT NULL, seq INTEGER NOT NULL, event TEXT NOT NULL,
                        PRIMARY KEY(job_id,seq));
                ''')
                # Only safe with one service process, documented/enforced in container.
                interrupted = conn.execute("SELECT id FROM jobs WHERE status IN ('queued','running')").fetchall()
                for row in interrupted:
                    self._append(conn, row['id'], {'type': 'error', 'stage': 'worker', 'status': 'failed',
                        'error_type': 'WorkerRestart', 'message': 'Worker restarted; submit a new request.'}, status='failed')
            self.initialized = True

    def cleanup(self, conn):
        expired = conn.execute('SELECT id FROM jobs WHERE expires <= ?', (time.time(),)).fetchall()
        for row in expired:
            trace = self.traces.get(row['id'])
            if trace:
                trace.cancelled.set()
            conn.execute('DELETE FROM job_events WHERE job_id=?', (row['id'],))
            conn.execute('DELETE FROM jobs WHERE id=?', (row['id'],))
        # Expiry must persist even when the caller then raises a 404/409.
        conn.commit()

    def _append(self, conn, job_id, event, *, status=None, result=None):
        row = conn.execute('SELECT seq,status FROM jobs WHERE id=?', (job_id,)).fetchone()
        if not row or row['status'] in TERMINAL:
            return
        # Bounded progress history; always reserve room for terminal state/result.
        if row['seq'] >= 500 and status not in TERMINAL:
            return
        seq = row['seq'] + 1
        event = {**event, 'seq': seq, 'job_id': job_id, 'at': time.time()}
        conn.execute('INSERT INTO job_events VALUES (?,?,?)', (job_id, seq, json.dumps(event)))
        conn.execute('UPDATE jobs SET seq=?,updated=?,status=?,result=COALESCE(?,result) WHERE id=?',
            (seq, time.time(), status or row['status'], json.dumps(result) if result is not None else None, job_id))

    def append(self, job_id, event, **kwargs):
        with self.lock, self.connect() as conn:
            self._append(conn, job_id, event, **kwargs)

    def submit(self, request, owner, idempotency_key=None):
        self.initialize()
        payload = request.model_dump(mode='json')
        request_hash = digest(payload)
        # A retry key is explicit. New keys intentionally allow a new paid run.
        if idempotency_key is not None and not re.fullmatch(r'[A-Za-z0-9_-]{8,100}', idempotency_key):
            raise HTTPException(422, 'Invalid Idempotency-Key.')
        key = idempotency_key or uuid.uuid4().hex
        with self.lock, self.connect() as conn:
            self.cleanup(conn)
            old = conn.execute('SELECT * FROM jobs WHERE owner=? AND request_key=?', (owner, key)).fetchone()
            if old:
                if old['request_hash'] != request_hash:
                    raise HTTPException(409, 'Idempotency-Key already used with a different request.')
                return self._public(old)
            if conn.execute('SELECT COUNT(*) FROM jobs').fetchone()[0] >= operations.job_max_records:
                raise HTTPException(503, 'Job storage capacity reached; retry after expiry.')
            if not admission.acquire(blocking=False):
                raise HTTPException(503, 'Research capacity reached; retry later.', headers={'Retry-After': '5'})
            job_id, now, trace = uuid.uuid4().hex, time.time(), Trace()
            try:
                conn.execute('INSERT INTO jobs(id,owner,request_key,request_hash,kind,status,created,updated,expires,request_id) VALUES (?,?,?,?,?,?,?,?,?,?)',
                    (job_id, owner, key, request_hash, request.kind, 'queued', now, now, now + operations.job_ttl, trace.request_id))
                self._append(conn, job_id, {'type': 'stage', 'stage': 'queue', 'status': 'queued'})
                conn.commit()
                self.traces[job_id] = trace
                future = orchestrators.submit(contextvars.copy_context().run, self._run, job_id, request, trace)
                future.add_done_callback(lambda _: admission.release())
            except Exception:
                self.traces.pop(job_id, None)
                admission.release()
                self._append(conn, job_id, {'type': 'error', 'stage': 'queue', 'status': 'failed',
                    'error_type': 'WorkerUnavailable', 'message': 'Worker could not accept this job.'}, status='failed')
                conn.commit()
                raise
        return self.get(job_id, owner)

    def _run(self, job_id, request, trace):
        token = current_trace.set(trace)
        sink = progress_sink.set(lambda event: self.append(job_id, event))
        status = 'failed'
        try:
            trace.check()
            self.append(job_id, {'type': 'stage', 'stage': 'worker', 'status': 'running'}, status='running')
            if request.kind == 'report':
                from backend.services.report_workflow import get_report
                result = get_report(request.ticker, request.refresh, request.reindex)
            else:
                from backend.services.research_graph import run_research
                result = run_research(request.research).model_dump(mode='json')
            trace.check()
            status = result.get('status', 'complete')
            self.append(job_id, {'type': 'final', 'stage': 'finalize', 'status': status,
                'result_url': f'/research/jobs/{job_id}', 'verification': 'see_claim_status'}, status=status, result=result)
        except Exception as exc:
            status = 'cancelled' if trace.cancelled.is_set() else 'failed'
            self.append(job_id, {'type': 'error', 'stage': 'worker', 'status': status,
                'error_type': type(exc).__name__, 'message': 'Job stopped; submit a new request if needed.'}, status=status)
        finally:
            metrics.record_job(status, trace)
            progress_sink.reset(sink)
            emit(trace)
            current_trace.reset(token)
            with self.lock:
                self.traces.pop(job_id, None)

    def _public(self, row):
        return {key: row[key] for key in ('id', 'kind', 'status', 'created', 'updated', 'expires', 'request_id', 'seq')} | {
            'result': json.loads(row['result']) if row['result'] is not None else None}

    def get(self, job_id, owner):
        self.initialize()
        if not re.fullmatch('[0-9a-f]{32}', job_id):
            raise HTTPException(404, 'Job not found.')
        with self.lock, self.connect() as conn:
            self.cleanup(conn)
            row = conn.execute('SELECT * FROM jobs WHERE id=? AND owner=?', (job_id, owner)).fetchone()
            if not row:
                raise HTTPException(404, 'Job not found or expired.')
            return self._public(row)

    def events(self, job_id, owner, after=0):
        job = self.get(job_id, owner)
        if after > job['seq']:
            raise HTTPException(409, 'Event cursor is ahead of this job.')
        with self.lock, self.connect() as conn:
            rows = conn.execute('SELECT event FROM job_events WHERE job_id=? AND seq>? ORDER BY seq', (job_id, after)).fetchall()
            return [json.loads(row[0]) for row in rows], job

    def cancel(self, job_id, owner):
        job = self.get(job_id, owner)
        if job['status'] in TERMINAL:
            return job
        with self.lock:
            trace = self.traces.get(job_id)
            if trace:
                trace.cancelled.set()
            self.append(job_id, {'type': 'error', 'stage': 'worker', 'status': 'cancelled',
                'error_type': 'Cancelled', 'message': 'Job cancelled by the requester.'}, status='cancelled')
        return self.get(job_id, owner)


job_store = JobStore()
