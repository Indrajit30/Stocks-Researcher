#!/usr/bin/env python3
"""Offline retrieval ablation on authored, labeled synthetic finance examples."""
import argparse
import hashlib
import json
import os
import platform
import statistics
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', type=Path, default=ROOT / 'evals/phase2_retrieval.json')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--repeats', type=int, default=5)
    parser.add_argument('--rerank', action='store_true', help='Use only an already-installed local cross-encoder')
    parser.add_argument('--live-embeddings', action='store_true', help='Explicit opt-in to paid embeddings of this authored corpus')
    parser.add_argument('--max-cost-usd', type=float, help='Required OpenAI estimate cap for --live-embeddings, at most $0.10')
    args = parser.parse_args()
    if not 1 <= args.repeats <= 100:
        parser.error('repeats must be 1..100')
    if args.live_embeddings:
        if args.max_cost_usd is None or not 0 < args.max_cost_usd <= 0.1:
            parser.error('--live-embeddings requires 0 < --max-cost-usd <= 0.10')
        os.environ['REPORT_MAX_COST_USD'] = str(args.max_cost_usd)
    import faiss
    import numpy as np
    from backend.schemas.evidence import FilingFilters
    from backend.services import cache
    from backend.services.config import settings
    from backend.services.retrieval import local_model_signature, retrieve
    data = json.loads(args.dataset.read_text())
    live_trace, embedding_ms = None, None
    corpus_vectors = [item['vector'] for item in data['corpus']]
    query_vectors = [query['vector'] for query in data['queries']]
    if args.live_embeddings:
        from backend.services.embeddings import EmbeddingsClient
        from backend.services.telemetry import Trace, current_trace
        live_trace = Trace()
        context = current_trace.set(live_trace)
        try:
            start = time.perf_counter()
            vectors = EmbeddingsClient().embed_texts(
                [item['text'] for item in data['corpus']] + [query['question'] for query in data['queries']])
            embedding_ms = (time.perf_counter() - start) * 1000
            corpus_vectors = vectors[:len(data['corpus'])]
            query_vectors = vectors[len(data['corpus']):]
        finally:
            current_trace.reset(context)
    chunks = []
    for item in data['corpus']:
        chunks.append({'chunk_id': item['id'], 'evidence_id': 'ev_' + item['id'], 'text': item['text'],
                       'section': item['topic'], 'metadata': {'ticker': 'MSFT', 'cik': '0000000001',
                        'doc_type': '10-Q', 'filing_date': '2025-05-01', 'report_date': '2025-03-31',
                        'accession_number': '0000000001-25-000001', 'url': 'https://example.test/synthetic-filing',
                        'locator': item['id']}})
    matrix = np.asarray(corpus_vectors, dtype='float32')
    faiss.normalize_L2(matrix)
    index = faiss.IndexFlatIP(matrix.shape[1]); index.add(matrix)
    filters = FilingFilters(ticker='MSFT', as_of='2025-06-01')
    modes = [('phase1_style_dense', 'dense', False), ('hybrid_no_reranker', 'hybrid', False)]
    if args.rerank:
        modes.append(('hybrid_local_reranker' if local_model_signature() else 'reranker_unavailable_dense_fallback', 'hybrid', True))
    results = []
    with tempfile.TemporaryDirectory() as temp:
        cache.CACHE_DIR = Path(temp)
        for label, mode, use_reranker in modes:
            rows = []
            for query, query_vector in zip(data['queries'], query_vectors):
                durations = []
                for _ in range(args.repeats):
                    start = time.perf_counter()
                    result = retrieve(index, chunks, query_vector, query['question'], filters,
                                      mode=mode, top_k=6, use_reranker=use_reranker)
                    durations.append((time.perf_counter() - start) * 1000)
                ids = [row['chunk_id'] for row in result['evidence']]
                gold = set(query['relevant_ids'])
                reciprocal_rank = next((1 / rank for rank, identifier in enumerate(ids, 1) if identifier in gold), 0)
                rows.append({'query_id': query['id'], 'retrieved_ids': ids, 'relevant_ids': sorted(gold),
                             'recall_at_6': len(gold & set(ids)) / len(gold), 'reciprocal_rank': reciprocal_rank,
                             'median_ms': round(statistics.median(durations), 4), 'individual_ms': durations,
                             'context_token_upper_bound': result['context_token_upper_bound'],
                             'actual_mode': result['mode'], 'warnings': result['warnings']})
            results.append({'mode': label, 'queries': len(rows),
                            'recall_at_6': statistics.mean(row['recall_at_6'] for row in rows),
                            'mrr_at_6': statistics.mean(row['reciprocal_rank'] for row in rows),
                            'median_query_ms': statistics.median(row['median_ms'] for row in rows),
                            'mean_context_token_upper_bound': statistics.mean(row['context_token_upper_bound'] for row in rows),
                            'rows': rows})
    artifact = {'date_utc': datetime.now(timezone.utc).isoformat(), 'dataset': data['version'],
                'dataset_sha256': hashlib.sha256(args.dataset.read_bytes()).hexdigest(),
                'retrieval_source_sha256': hashlib.sha256((ROOT / 'backend/services/retrieval.py').read_bytes()).hexdigest(),
                'platform': platform.platform(), 'python': platform.python_version(), 'candidates_per_retriever': settings.retrieval_candidates,
                'k': 6, 'repeats_per_query': args.repeats, 'results': results,
                'embedding_method': settings.embedding_model if args.live_embeddings else 'fixed synthetic topic vectors',
                'embedding_ms': embedding_ms, 'embedding_usage': live_trace.snapshot() if live_trace else None,
                'real_api_calls': len(live_trace.calls) if live_trace else 0,
                'actual_billed_cost_usd': None if live_trace else 0,
                'estimated_cost_usd': live_trace.snapshot()['estimated_cost_usd'] if live_trace else 0,
                'provider_input_tokens': sum(call['input_tokens'] or 0 for call in live_trace.calls) if live_trace else 0,
                'provider_output_tokens': 0,
                'limits': 'Authored synthetic finance examples, not a production or real-filing quality estimate. Default vectors are synthetic topic vectors; real embeddings require explicit opt-in. Context uses a conservative UTF-8 byte token bound. No answer generation or judge; no p95 for 16 unique queries.'}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(artifact, indent=2) + '\n')
    print(json.dumps([{key: result[key] for key in ('mode', 'queries', 'recall_at_6', 'mrr_at_6', 'median_query_ms')} for result in results]))


if __name__ == '__main__':
    main()
