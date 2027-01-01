"""Bounded question research and immutable PDF snapshots; no job/streaming API."""
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from backend.phase2_routes import bounded_read
from backend.schemas.research import ResearchRequest, ResearchResponse
from backend.services.cache import normalize_ticker
from backend.services.config import settings
from backend.services.research_graph import run_research, stored_research
from backend.services.research_pdf import build_research_pdf
from backend.services.research_budget import ResearchBudget
from backend.services.telemetry import current_trace, timed

router = APIRouter()


@router.post('/research', response_model=ResearchResponse)
async def research(body: ResearchRequest, request: Request):
    if not settings.research_enabled:
        raise HTTPException(503, 'Question research is disabled.')
    ResearchBudget(body, current_trace.get())
    def deadline():
        trace = current_trace.get()
        return ResearchResponse(request_id=trace.request_id, ticker=body.ticker, as_of=body.as_of,
            mode=body.mode, status='abstained', answer='No supported answer completed within the request deadline.',
            stages=['validate', 'finalize'], errors=[{'step': 'deadline', 'error_type': 'BudgetExceeded',
                'message': 'Research deadline or budget exceeded; incomplete statements were omitted.'}], telemetry=trace.snapshot())
    return await bounded_read(request, run_research, body, on_deadline=deadline)


@router.get('/research/{research_id}.pdf')
async def research_pdf(research_id: str, ticker: str, request: Request):
    ticker = normalize_ticker(ticker)
    def render():
        try:
            response = stored_research(research_id, ticker)
        except FileNotFoundError:
            raise HTTPException(404, 'Research snapshot not found.') from None
        with timed('research_pdf'):
            return build_research_pdf(response)
    content = await bounded_read(request, render)
    return Response(content, media_type='application/pdf', headers={'Content-Disposition': f'attachment; filename="{ticker}_research.pdf"'})
