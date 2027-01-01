from __future__ import annotations

import json
from datetime import date
from typing import Optional

import asyncio
import contextvars
import logging
import time

from fastapi import FastAPI, Query, Request, HTTPException
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from backend.services.operations import identity, metrics as operational_metrics, operations, rate_gate, ready
from backend.services.cache import normalize_ticker, versioned_key
from backend.services.config import settings
from backend.services.execution import admission, orchestrators
from backend.services.report_workflow import get_report, cached_news, stored_report, deadline_report
from backend.services.telemetry import Trace, current_trace, emit, timed
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator

from backend.schemas.equity_report import EquityReport

from backend.services.cache import make_key, load_cache, save_cache
from backend.services.metrics import SeriesPoint, revenue_cagr, operating_margin, net_debt_to_ebitda
from backend.services.providers import get_company_profile, get_financial_snapshot

from backend.services.filings import get_latest_filing_html, latest_metadata
from backend.services.ingestion import ingest


from backend.services.chunk_store import get_chunk_by_id
from backend.services.pdf_report import build_equity_pdf

from backend.services.llm import LLMClient



from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="Stock Intelligence API", version="0.4.0")
from backend.phase2_routes import router as phase2_router
app.include_router(phase2_router)
from backend.phase3_routes import router as phase3_router
app.include_router(phase3_router)
from backend.job_routes import router as job_router
app.include_router(job_router)

logging.basicConfig(level=logging.INFO)


@app.middleware('http')
async def request_telemetry(request: Request, call_next):
    trace = Trace()
    token = current_trace.set(trace)
    start = time.monotonic()
    try:
        request.state.owner = identity(request) if request.url.path not in ('/health', '/ready') and request.method != 'OPTIONS' else 'probe'
        # No forwarded-IP trust; a reverse proxy must enforce its own edge limits.
        principal = request.state.owner if operations.auth_token else (request.client.host if request.client else 'local')
        rate_gate.check(principal)
        expensive = (request.method == 'POST' or request.url.path in ('/equity_report', '/report', '/equity_report.pdf', '/filings/latest', '/filings/latest/chunks', '/filings/history', '/news', '/news/summary'))
        if expensive:
            rate_gate.check(principal, expensive=True)
        if request.method == 'POST':
            length = request.headers.get('content-length')
            if length is None:
                raise HTTPException(411, 'Content-Length is required.')
            if not 0 <= int(length) <= 32768:
                raise HTTPException(413, 'Request body is too large.')
        # Validate all legacy entry points before their filesystem or provider access.
        if 'ticker' in request.query_params:
            normalize_ticker(request.query_params['ticker'])
        if 'days' in request.query_params and not 1 <= int(request.query_params['days']) <= 30:
            raise ValueError('Invalid news window')
        if 'limit' in request.query_params and not 1 <= int(request.query_params['limit']) <= 100:
            raise ValueError('Invalid news limit')
        response = await call_next(request)
    except HTTPException as exc:
        response = JSONResponse({'detail': exc.detail}, status_code=exc.status_code, headers=exc.headers)
    except ValueError:
        response = JSONResponse({'detail': 'Invalid request parameters.'}, status_code=422)
    except Exception as exc:
        trace.event('http', error_type=type(exc).__name__)
        response = JSONResponse({'detail': 'Request failed; retry later or check configuration.'}, status_code=503)
    finally:
        trace.timings['http_response'] = round((time.monotonic() - start) * 1000, 3)
        operational_metrics.record(response.status_code if 'response' in locals() else 500, trace)
        emit(trace)
        current_trace.reset(token)
    response.headers['X-Request-ID'] = trace.request_id
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    # Pydantic's default includes input values; do not echo source/user secrets.
    return JSONResponse({'detail': 'Invalid request fields; check the API schema.',
                         'fields': [list(error['loc']) for error in exc.errors()[:12]]}, status_code=422)


# CORS wraps authentication/errors too, so allowed clients can read a 401/429.
app.add_middleware(CORSMiddleware, allow_origins=list(operations.cors_origins), allow_credentials=False,
    allow_methods=['GET', 'POST', 'DELETE', 'OPTIONS'],
    allow_headers=['Authorization', 'Content-Type', 'Idempotency-Key', 'Last-Event-ID', 'ngrok-skip-browser-warning'],
    expose_headers=['X-Request-ID', 'Retry-After'])


class ReportRequest(BaseModel):
    ticker: str = Field(..., examples=["MSFT"])
    refresh: bool = False

    @field_validator('ticker')
    @classmethod
    def validate_ticker(cls, value):
        return normalize_ticker(value)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get('/ready')
def readiness():
    checks = ready()
    return JSONResponse({'status': 'ready' if all(checks.values()) else 'unavailable', 'checks': checks},
                        status_code=200 if all(checks.values()) else 503)


@app.get('/metrics')
def metrics():
    return operational_metrics.snapshot()

@app.post("/report")
def report(req: ReportRequest):
    ticker = req.ticker.upper()
    asof = date.today().isoformat()

    cache_key = make_key("report_minimal", ticker, asof=asof)

    if not req.refresh:
        cached = load_cache(cache_key, ttl_seconds=24 * 3600)
        if cached:
            return {"cached": True, **cached}

    profile = get_company_profile(ticker)
    fin = get_financial_snapshot(ticker)

    series = [
        SeriesPoint(year=int(x["year"]), value=float(x["value"]))
        for x in fin.get("revenue_series", [])
        if x.get("year") is not None and x.get("value") is not None
    ]
    latest = fin.get("latest", {}) or {}

    growth = revenue_cagr(series, max_years=10) if series else None
    cagr_10y = growth[0] if growth else None

    op_margin: Optional[float] = None
    if latest.get("revenue") is not None and latest.get("operating_income") is not None:
        op_margin = operating_margin(float(latest["operating_income"]), float(latest["revenue"]))

    nd_ebitda: Optional[float] = None
    if latest.get("total_debt") is not None and latest.get("cash_and_equiv") is not None and latest.get("ebitda") is not None:
        nd_ebitda = net_debt_to_ebitda(
            float(latest["total_debt"]),
            float(latest["cash_and_equiv"]),
            float(latest["ebitda"]),
        )

    payload = {
        "asof": asof,
        "company": profile,
        "metrics": {
            "revenue_cagr_10y": cagr_10y,
            "operating_margin": op_margin,
            "net_debt_to_ebitda": nd_ebitda,
        },
    }

    save_cache(cache_key, payload)
    return {"cached": False, **payload}


@app.get("/report")
def report_get(ticker: str = Query(...), refresh: bool = Query(False)):
    return report(ReportRequest(ticker=ticker, refresh=refresh))


# -------------------------
# Filing endpoints (keep)
# -------------------------
@app.get("/filings/latest")
def latest_filing(ticker: str, form: str = "10-Q"):
    filing = get_latest_filing_html(ticker, form_type=form)
    html = filing["html"]
    preview = html[:5000]
    return {
        "ticker": ticker.upper(),
        "form": filing["form"],
        "filing_date": filing["filing_date"],
        "url": filing["url"],
        "html_preview": preview,
        "html_chars": len(html),
    }


@app.get("/filings/latest/chunks")
def latest_filing_chunks(ticker: str, form: str = "10-Q", refresh: bool = False):
    ticker = normalize_ticker(ticker)
    ingested = ingest(latest_metadata(ticker, form, refresh=refresh))
    filing = ingested['filing']
    return {'cached': ingested['cache_status'] in ('hit', 'coalesced'), 'ticker': ticker,
            'form': filing['form'], 'filing_date': filing['filing_date'], 'source_url': filing['url'],
            'clean_chars': ingested['clean_chars'], 'sections_found': ingested['sections_found'],
            'num_chunks': len(ingested['chunks']), 'chunks': ingested['chunks'][:50]}


# -------------------------
# MAIN: Equity report (extended)
# -------------------------
def equity_report(ticker: str, refresh: bool = False, reindex: bool = False):
    return get_report(ticker=ticker, refresh=refresh, reindex=reindex)


@app.get('/equity_report', response_model=EquityReport)
async def equity_report_http(request: Request, ticker: str, refresh: bool = False, reindex: bool = False):
    ticker = normalize_ticker(ticker)
    trace = current_trace.get()
    slots = admission
    if not slots.acquire(blocking=False):
        raise HTTPException(503, 'Report capacity reached; retry later.')
    try:
        future = orchestrators.submit(contextvars.copy_context().run, equity_report, ticker, refresh, reindex)
    except Exception:
        slots.release()
        raise
    future.add_done_callback(lambda _: slots.release())
    wrapped = asyncio.wrap_future(future)
    wrapped.add_done_callback(lambda result: result.exception() if not result.cancelled() else None)
    try:
        while not wrapped.done():
            if await request.is_disconnected():
                trace.cancelled.set()
                future.cancel()
                raise HTTPException(499, 'Request cancelled.')
            if trace.remaining() <= 0:
                trace.cancelled.set()
                future.cancel()
                return deadline_report(ticker, trace)
            await asyncio.wait({wrapped}, timeout=0.05)
        return await wrapped
    except asyncio.CancelledError:
        trace.cancelled.set()
        future.cancel()
        raise


@app.get("/filings/chunk")
def filing_chunk(ticker: str, form: str, filing_date: str, chunk_id: str, index_id: Optional[str] = None):
    ticker = ticker.upper()
    ch = get_chunk_by_id(ticker, form, filing_date, chunk_id, index_id=index_id)
    if not ch:
        return {
            "found": False,
            "message": "Chunk not found. Generate the report to create its evidence index.",
        }
    return {
        "found": True,
        "ticker": ticker,
        "form": form,
        "filing_date": filing_date,
        "chunk_id": chunk_id,
        "section": ch.get("section"),
        "text": ch.get("text", "")[:12000],
    }


# -------------------------
# PDF export (keep)
# -------------------------
@app.get("/equity_report.pdf")
async def equity_report_pdf(request: Request, ticker: str, refresh: bool = False, reindex: bool = False, report_id: Optional[str] = None):
    ticker = normalize_ticker(ticker)
    try:
        report = await asyncio.to_thread(stored_report, report_id, ticker) if report_id else await equity_report_http(request, ticker, refresh, reindex)
    except FileNotFoundError:
        raise HTTPException(404, 'Report snapshot not found.') from None
    def render():
        with timed('pdf'):
            return build_equity_pdf(report)
    pdf_bytes = await asyncio.to_thread(render)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{ticker.upper()}_report.pdf"'},
    )


# -------------------------
# News endpoints (fix summary)
# -------------------------
@app.get("/news")
def news(ticker: str, days: int = 7, limit: int = 30, refresh: bool = False):
    ticker = normalize_ticker(ticker)
    if not 1 <= days <= 30 or not 1 <= limit <= 100:
        raise HTTPException(422, 'Invalid news window or limit.')
    entry = cached_news(ticker, days=days, limit=limit, refresh=refresh)
    return {'cached': entry['_cache_status'] in ('hit', 'coalesced'),
            'asof': date.today().isoformat(), 'ticker': ticker, 'articles': entry['value']}


@app.get("/news/summary")
def news_summary(ticker: str, days: int = 7, limit: int = 25, refresh: bool = False):
    ticker = ticker.upper()
    asof = date.today().isoformat()

    news_entry = cached_news(ticker, days=days, limit=limit, refresh=refresh)
    cache_key = versioned_key('news_summary_v2', {'ticker': normalize_ticker(ticker), 'days': days,
                            'limit': limit, 'asof': asof, 'model': settings.model, 'prompt': settings.prompt_version,
                            'news_revision': news_entry['revision'], 'news_fetched_at': news_entry['fetched_at']})
    if not refresh:
        cached = load_cache(cache_key, ttl_seconds=settings.news_ttl)
        if cached:
            return {"cached": True, **cached}

    articles = news_entry["value"]

    # compact context
    lines = []
    for i, a in enumerate(articles[:12], start=1):
        lines.append(
            f"[{i}] {a.get('publishedDate','')} | {a.get('site','')} | {a.get('title','')}\n"
            f"URL: {a.get('url','')}\n"
            f"Snippet: { (a.get('text') or '')[:350] }\n"
        )
    context = "\n".join(lines) if lines else "No articles found."

    system = (
        "You are a buy-side analyst. Summarize ONLY from the provided news items. "
        "Be factual. If unclear, say so. Output ONLY valid JSON."
    )
    user = f"""
Ticker: {ticker}
Window: last {days} days

News items:
{context}

Output JSON with keys:
- top_themes: 3-6 bullets
- catalysts: 3-6 bullets
- risks: 3-6 bullets
- notable_articles: list of {{"id": number, "title": "...", "why_it_matters": "..."}}
"""

    llm = LLMClient()
    raw = llm.summarize(system, user)

    try:
        summary_json = json.loads(raw)
    except Exception:
        # graceful fallback
        summary_json = {
            "top_themes": ["LLM returned non-JSON output"],
            "catalysts": [],
            "risks": [],
            "notable_articles": [],

        }

    payload = {
        "ticker": ticker,
        "asof": asof,
        "days": days,
        "summary": summary_json,
        "citations": [
            {"id": i + 1, "url": a.get("url"), "title": a.get("title"), "publishedDate": a.get("publishedDate")}
            for i, a in enumerate(articles[:12])
        ],
    }
    save_cache(cache_key, payload)
    return {"cached": False, **payload}
