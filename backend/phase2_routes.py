"""Additive, read-only source research APIs. Existing report routes are retained."""
from datetime import date
import asyncio
import contextvars

from fastapi import APIRouter, Query, Request, HTTPException

from backend.schemas.evidence import FilingCompareRequest, FilingFilters, FilingSearchRequest
from backend.schemas.financial import CompanyRequest, FinancialRequest
from backend.services.filing_history import history_metadata, search_history
from backend.services.financial_facts import financial_metric, refresh_facts
from backend.services.temporal import compare_filings
from backend.services.execution import admission, orchestrators
from backend.services.telemetry import BudgetExceeded, current_trace

router = APIRouter()


async def bounded_read(request, function, *args, on_deadline=None):
    trace = current_trace.get()
    if not admission.acquire(blocking=False):
        raise HTTPException(503, 'Research capacity reached; retry later.')
    try:
        future = orchestrators.submit(contextvars.copy_context().run, function, *args)
    except Exception:
        admission.release()
        raise
    future.add_done_callback(lambda _: admission.release())
    result = asyncio.wrap_future(future)
    result.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
    try:
        while not result.done():
            if await request.is_disconnected():
                trace.cancelled.set(); future.cancel()
                raise HTTPException(499, 'Research request cancelled.')
            if trace.remaining() <= 0:
                trace.cancelled.set(); future.cancel()
                if on_deadline:
                    return on_deadline()
                raise HTTPException(504, 'Research deadline exceeded; no complete result available.')
            await asyncio.wait({result}, timeout=0.05)
        return await result
    except BudgetExceeded:
        if on_deadline:
            return on_deadline()
        raise HTTPException(504, 'Research budget exhausted; no complete result available.') from None
    except asyncio.CancelledError:
        trace.cancelled.set(); future.cancel()
        raise


@router.get('/filings/history')
async def filing_history(request: Request, ticker: str, as_of: date | None = None, limit: int = Query(8, ge=1, le=16)):
    filters = FilingFilters(ticker=ticker, as_of=as_of or date.today())
    entry = await bounded_read(request, history_metadata, filters.ticker, filters.as_of, filters.forms, limit)
    return {'ticker': filters.ticker, 'as_of': filters.as_of, 'filings': entry['value'],
            'bounded_history': True, 'limit': limit}


@router.post('/filings/search')
async def filing_search(body: FilingSearchRequest, request: Request):
    return await bounded_read(request, search_history, body)


@router.post('/filings/compare')
async def filing_compare(body: FilingCompareRequest, request: Request):
    return await bounded_read(request, compare_filings, body)


@router.post('/financials/ingest')
async def financial_ingest(body: CompanyRequest, request: Request, refresh: bool = False):
    # Remote operation is a read-only SEC request; local writes are cache ingestion.
    return await bounded_read(request, refresh_facts, body.ticker, refresh)


@router.post('/financials/metric')
async def financial_query(body: FinancialRequest, request: Request, refresh: bool = False):
    return await bounded_read(request, financial_metric, body, refresh)
