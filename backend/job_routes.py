"""Resumable SSE is a view of persisted events; disconnect never cancels a job."""
import asyncio
import json
import time

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from backend.schemas.jobs import JobRequest
from backend.services.jobs import TERMINAL, job_store
from backend.services.operations import operations

router = APIRouter(prefix='/research/jobs')


@router.post('', status_code=202)
async def submit(body: JobRequest, request: Request, idempotency_key: str | None = Header(default=None)):
    from backend.services.config import settings
    if body.kind == 'research' and not settings.research_enabled:
        raise HTTPException(503, 'Question research is disabled.')
    job = await asyncio.to_thread(job_store.submit, body, request.state.owner, idempotency_key)
    from backend.services.telemetry import current_trace
    trace = current_trace.get()
    if trace:
        trace.event('job', job_id=job['id'], worker_request_id=job['request_id'])
    return job


@router.get('/{job_id}')
async def status(job_id: str, request: Request):
    return await asyncio.to_thread(job_store.get, job_id, request.state.owner)


@router.delete('/{job_id}')
async def cancel(job_id: str, request: Request):
    return await asyncio.to_thread(job_store.cancel, job_id, request.state.owner)


@router.get('/{job_id}/events')
async def events(job_id: str, request: Request, after: int = Query(default=0, ge=0),
                 last_event_id: str | None = Header(default=None)):
    try:
        cursor = int(last_event_id) if last_event_id is not None else after
        if cursor < 0:
            raise ValueError()
    except ValueError:
        raise HTTPException(422, 'Invalid event cursor.') from None
    # Validate before sending HTTP 200; prevent cross-owner existence leaks.
    await asyncio.to_thread(job_store.events, job_id, request.state.owner, cursor)
    if not job_store.stream_slots.acquire(blocking=False):
        raise HTTPException(503, 'Stream capacity reached.', headers={'Retry-After': '5'})

    async def stream():
        nonlocal cursor
        heartbeat = time.monotonic()
        try:
            while not await request.is_disconnected():
                try:
                    rows, job = await asyncio.to_thread(job_store.events, job_id, request.state.owner, cursor)
                except HTTPException:
                    yield 'event: expired\ndata: {"status":"expired"}\n\n'
                    return
                for row in rows:
                    cursor = row['seq']
                    yield f"id: {cursor}\nevent: {row['type']}\ndata: {json.dumps(row, separators=(',', ':'))}\n\n"
                if job['status'] in TERMINAL:
                    return
                if time.monotonic() - heartbeat >= operations.heartbeat_seconds:
                    yield ': heartbeat\n\n'
                    heartbeat = time.monotonic()
                await asyncio.sleep(0.15)
        finally:
            job_store.stream_slots.release()

    return StreamingResponse(stream(), media_type='text/event-stream',
        headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no', 'X-Content-Type-Options': 'nosniff'})
