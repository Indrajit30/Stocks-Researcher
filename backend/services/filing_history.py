"""Bounded SEC history and versioned per-filing indices, with no historical leakage."""
import os

import faiss
import numpy as np

from backend.schemas.evidence import FilingSearchRequest
from backend.services.cache import digest, normalize_ticker, remember
from backend.services.config import settings
from backend.services.execution import checkpoint
from backend.services.filing_summary_vector import embed_questions
from backend.services.ingestion import ingest
from backend.services.retrieval import available, retrieve
from backend.services.sec_client import SECClient
from backend.services.vector_index import build_or_load_index, index_identity


def history_metadata(ticker, as_of, forms=None, limit=None, refresh=False):
    ticker = normalize_ticker(ticker)
    forms = forms or ['10-Q', '10-Q/A', '10-K', '10-K/A']
    limit = limit or settings.history_limit
    return remember('filing_history_v2', {'ticker': ticker, 'as_of': str(as_of), 'forms': sorted(forms),
                    'limit': limit, 'archives': settings.history_archives},
                    lambda: SECClient(os.getenv('SEC_USER_AGENT', '')).filing_history(
                        ticker, forms, as_of, limit, settings.history_archives),
                    ttl=settings.filing_check_ttl, refresh=refresh)


def load_history(ticker, as_of, forms=None, limit=None, period_end=None):
    ticker = normalize_ticker(ticker)
    entry = history_metadata(ticker, as_of, forms, limit)
    filings, chunks, vectors, errors = [], [], [], []
    for row in entry['value']:
        checkpoint()
        if row.get('ticker') != ticker or not available(row, as_of):
            continue
        if period_end and row.get('report_date') != str(period_end):
            continue
        try:
            ingested = ingest({'value': row})
            filing = ingested['filing']
            index, meta = build_or_load_index(ticker, filing['form'], filing['filing_date'], ingested['chunks'])
            if len(chunks) + len(meta) > 5000:
                raise ValueError('Bounded history chunk limit exceeded')
            version = digest(index_identity(ticker, filing['form'], filing['filing_date'], ingested['chunks']))
            scoped = [{**chunk, 'metadata': {**chunk['metadata'], 'index_id': version}} for chunk in meta]
            chunks.extend(scoped)
            vectors.extend(index.reconstruct(i) for i in range(index.ntotal))
            filings.append({**filing, 'index_id': version, 'chunks': scoped, 'sections': ingested['sections']})
        except Exception as exc:
            errors.append({'step': 'history_ingestion', 'accession_number': row['accession_number'],
                           'error_type': type(exc).__name__, 'message': 'Filing unavailable; history is incomplete.'})
    combined = faiss.IndexFlatIP(settings.embedding_dimensions)
    if vectors:
        combined.add(np.asarray(vectors, dtype='float32'))
    return combined, chunks, filings, errors


def search_history(request):
    request = request if isinstance(request, FilingSearchRequest) else FilingSearchRequest.model_validate(request)
    index, chunks, filings, errors = load_history(request.ticker, request.as_of, request.forms, request.history_limit, request.period_end)
    if chunks:
        result = retrieve(index, chunks, embed_questions([request.question])[0], request.question, request,
                          mode=request.mode or settings.retrieval_mode, top_k=request.top_k, use_reranker=request.rerank)
    else:
        result = {'evidence': [], 'mode': request.mode or settings.retrieval_mode,
                  'context_token_upper_bound': 0, 'warnings': ['No eligible indexed filings available.']}
    return {**result, 'ticker': request.ticker, 'as_of': request.as_of.isoformat(),
            'status': 'partial' if errors else 'complete', 'errors': errors,
            'filings': [{key: value for key, value in row.items() if key not in ('chunks', 'sections')} for row in filings]}
