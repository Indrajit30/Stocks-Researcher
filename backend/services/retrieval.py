"""Filtered FAISS/BM25 retrieval with rank fusion and optional local reranking."""
import math
import re
import threading
from collections import Counter
from datetime import date, datetime, time, timezone
from functools import lru_cache
from pathlib import Path

import faiss
import numpy as np

from backend.schemas.evidence import Evidence, FilingFilters
from backend.services.cache import digest, load_cache, save_cache, versioned_key
from backend.services.config import settings
from backend.services.execution import checkpoint
from backend.services.telemetry import timed

RRF_K = 60
_rerank_lock = threading.Lock()


def tokens(text):
    return re.findall(r'[a-z0-9]+(?:[.-][a-z0-9]+)*', text.casefold())


@lru_cache(maxsize=4)
def _bm25_corpus(texts):
    corpus = [Counter(tokens(text)) for text in texts]
    lengths = [sum(row.values()) for row in corpus]
    avg = sum(lengths) / max(1, len(lengths)) or 1
    frequencies = Counter(term for row in corpus for term in set(row))
    return corpus, lengths, avg, frequencies


def bm25_rank(chunks, question, limit=20):
    if not chunks:
        return []
    corpus, lengths, avg, frequencies = _bm25_corpus(tuple(row['text'] for row in chunks))
    query = set(tokens(question))
    scored = []
    for i, row in enumerate(corpus):
        counts = row
        score = 0.0
        for term in query:
            freq = counts[term]
            if not freq:
                continue
            idf = math.log(1 + (len(corpus) - frequencies[term] + 0.5) / (frequencies[term] + 0.5))
            score += idf * freq * 2.5 / (freq + 1.5 * (0.25 + 0.75 * lengths[i] / avg))
        if score > 0:
            scored.append((i, score))
    return sorted(scored, key=lambda row: (-row[1], row[0]))[:limit]


def reciprocal_rank_fusion(rankings, k=RRF_K):
    if k <= 0:
        raise ValueError('RRF constant must be positive')
    scores = Counter()
    for ranking in rankings:
        for rank, identifier in enumerate(dict.fromkeys(ranking), 1):
            scores[identifier] += 1 / (k + rank)
    return sorted(scores.items(), key=lambda row: (-row[1], str(row[0])))


def available(metadata, as_of):
    """Date requests mean inclusive UTC day-end; never infer availability from period."""
    try:
        cutoff = date.fromisoformat(str(as_of))
        if date.fromisoformat(metadata['filing_date']) > cutoff:
            return False
        if metadata.get('report_date') and date.fromisoformat(metadata['report_date']) > cutoff:
            return False
        if metadata.get('accepted_at'):
            accepted = datetime.fromisoformat(metadata['accepted_at'].replace('Z', '+00:00'))
            # Unzoned acceptance timestamps are not safe for temporal research.
            if accepted.tzinfo is None or accepted > datetime.combine(cutoff, time.max, timezone.utc):
                return False
        return True
    except (KeyError, TypeError, ValueError):
        return False


def allowed(chunk, filters):
    md = chunk.get('metadata', {})
    section = chunk['section']
    aliases = {'item_1a': 'risk_factors', 'part_ii_item_1a': 'risk_factors'}
    return (md.get('ticker') == filters.ticker and available(md, filters.as_of)
            and md.get('doc_type') in filters.forms
            and (not filters.period_end or md.get('report_date') == filters.period_end.isoformat())
            and (not filters.sections or aliases.get(section, section) in filters.sections)
            and bool(md.get('cik') and md.get('accession_number') and md.get('url')))


def local_model_signature():
    root = Path(settings.reranker_path)
    if not settings.reranker_path or not root.is_dir() or not settings.reranker_revision:
        return None
    files = [(str(path.relative_to(root)), path.stat().st_size, path.stat().st_mtime_ns)
             for path in sorted(root.rglob('*')) if path.is_file()]
    return digest({'path': str(root.resolve()), 'revision': settings.reranker_revision, 'files': files})


@lru_cache(maxsize=1)
def load_local_reranker(path, signature):
    from sentence_transformers import CrossEncoder
    return CrossEncoder(path, device='cpu', local_files_only=True, trust_remote_code=False, max_length=512)


def rerank(question, rows):
    signature = local_model_signature()
    if signature is None:
        return None
    key = versioned_key('rerank_v1', {'model': signature, 'query': question,
                        'evidence': [(row['evidence_id'], digest(row['text'])) for row in rows], 'max_length': 512})
    cached = load_cache(key)
    if isinstance(cached, list) and len(cached) == len(rows) and all(isinstance(value, (int, float)) and math.isfinite(value) for value in cached):
        return cached
    try:
        checkpoint()
        while not _rerank_lock.acquire(timeout=0.05):
            checkpoint()
        try:
            with timed('local_rerank'):
                model = load_local_reranker(settings.reranker_path, signature)
                scores = np.asarray(model.predict([(question, row['text']) for row in rows], batch_size=8, show_progress_bar=False))
                checkpoint()
                if scores.shape != (len(rows),) or not np.isfinite(scores).all():
                    return None
                result = [float(value) for value in scores]
        finally:
            _rerank_lock.release()
        save_cache(key, result)
        return result
    except (ImportError, OSError, ValueError, RuntimeError):
        return None


def retrieve(index, chunks, query_embedding, question, filters, *, mode='dense', top_k=6, use_reranker=False, max_tokens=None):
    filters = filters if isinstance(filters, FilingFilters) else FilingFilters.model_validate(filters)
    if mode not in ('dense', 'hybrid') or not 1 <= top_k <= 8:
        raise ValueError('Invalid retrieval mode/limit')
    query = np.asarray([query_embedding], dtype='float32')
    if query.shape != (1, index.d) or not np.isfinite(query).all() or np.linalg.norm(query) == 0:
        raise ValueError('Invalid query vector')
    budget = settings.retrieval_max_tokens if max_tokens is None else max_tokens
    if not isinstance(budget, int) or budget <= 0:
        raise ValueError('Invalid context token budget')
    with timed('filtered_retrieval'):
        eligible, seen = [], set()
        for i, row in enumerate(chunks):
            identifier = row.get('evidence_id') or row.get('metadata', {}).get('evidence_id')
            if identifier and identifier not in seen and allowed(row, filters):
                seen.add(identifier)
                eligible.append(i)
        if not eligible:
            return {'evidence': [], 'mode': mode, 'context_token_upper_bound': 0, 'warnings': []}
        # Filter before top-k: irrelevant issuers or future filings cannot crowd out
        # eligible candidates. Reconstructing the subset never re-embeds documents.
        filtered = [chunks[i] for i in eligible]
        if len(eligible) == len(chunks):
            scoped = index
        else:
            scoped = faiss.IndexFlatIP(index.d)
            scoped.add(np.asarray([index.reconstruct(i) for i in eligible], dtype='float32'))
        faiss.normalize_L2(query)
        scores, indices = scoped.search(query, min(settings.retrieval_candidates, len(eligible)))
        dense = [(int(i), float(score)) for score, i in zip(scores[0], indices[0]) if i >= 0]
        lexical = bm25_rank(filtered, question, settings.retrieval_candidates) if mode == 'hybrid' else []
        if mode == 'hybrid':
            ranking = reciprocal_rank_fusion([[i for i, _ in dense], [i for i, _ in lexical]])
        else:
            ranking = dense
        rank_scores = dict(ranking)
        order = [i for i, _ in ranking][:2 * settings.retrieval_candidates]
        warnings, rerank_scores = [], {}
        method = mode
        if use_reranker:
            values = rerank(question, [filtered[i] for i in order])
            if values is None:
                warnings.append('Local reranker unavailable; dense retrieval retained.')
                order, method = [i for i, _ in dense], 'dense_fallback'
            else:
                rerank_scores = dict(zip(order, values))
                order.sort(key=lambda i: (-rerank_scores[i], i))
                method += '_reranked'
        result, consumed = [], 0
        for i in order:
            row = filtered[i]
            md = row['metadata']
            # UTF-8 bytes are a conservative bound on text tokens, not billing usage.
            size = len(row['text'].encode('utf-8')) + 64
            if consumed + size > budget:
                continue
            result.append(Evidence(
                evidence_id=row['evidence_id'], chunk_id=row['chunk_id'], ticker=md['ticker'], cik=md['cik'],
                accession_number=md['accession_number'], form=md['doc_type'], filing_date=md['filing_date'],
                period_end=md.get('report_date'), accepted_at=md.get('accepted_at'), source_url=md['url'],
                section=row['section'], locator=md['locator'], text=row['text'], retrieval_method=method,
                index_id=md.get('index_id'), scores={**({'dense': dict(dense)[i]} if i in dict(dense) else {}),
                    **({'bm25': dict(lexical)[i]} if i in dict(lexical) else {}),
                    **({'rrf': rank_scores[i]} if mode == 'hybrid' and method != 'dense_fallback' else {}),
                    **({'reranker': rerank_scores[i]} if i in rerank_scores else {})}).model_dump(mode='json'))
            consumed += size
            if len(result) == top_k:
                break
        if not result and order:
            warnings.append('No complete passage fits the configured context bound.')
        return {'evidence': result, 'mode': method, 'context_token_upper_bound': consumed, 'warnings': warnings}
