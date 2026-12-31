"""Lexical search of existing checksummed chunks. Never fetches or embeds text."""
import json
import re
from pathlib import Path

from backend.schemas.evidence import Evidence, FilingSearchRequest
from backend.services import vector_index
from backend.services.cache import digest
from backend.services.config import settings
from backend.services.execution import checkpoint
from backend.services.retrieval import allowed, bm25_rank

MAX_DIRECTORIES = 512
MAX_CHUNK_BYTES = 8_000_000
MAX_CHUNKS = 5000


def cached_search(request):
    request = request if isinstance(request, FilingSearchRequest) else FilingSearchRequest.model_validate(request)
    warnings = ['Local-only lexical search; no source refresh, query embedding or reranker was used.']
    candidates, chunks = [], []
    root = vector_index.INDEX_DIR
    if root.exists():
        directories = []
        for child in root.iterdir():
            checkpoint()
            if not child.is_symlink() and child.is_dir() and re.fullmatch('[0-9a-f]{64}', child.name):
                directories.append(child)
            if len(directories) > MAX_DIRECTORIES:
                return {'ticker': request.ticker, 'as_of': str(request.as_of), 'status': 'unknown', 'mode': 'bm25_cached',
                        'evidence': [], 'warnings': warnings + ['Cached index catalog exceeds the local scan bound.'], 'errors': []}
        for directory in sorted(directories):
            checkpoint()
            try:
                manifest_path = directory / 'manifest.json'
                if manifest_path.is_symlink() or manifest_path.stat().st_size > 65536:
                    continue
                manifest = json.loads(manifest_path.read_text())
                identity = manifest['identity']
                if digest(identity) != directory.name or identity['ticker'] != request.ticker:
                    continue
                if (identity.get('parser') != settings.parser_version or identity.get('chunker') != settings.chunk_version
                        or identity['form'] not in request.forms or identity['filing_date'] > str(request.as_of)):
                    continue
                candidates.append((identity['filing_date'], directory.name, manifest))
            except (OSError, ValueError, TypeError, KeyError):
                warnings.append('Some cached manifests were unavailable or invalid.')
        versions = {}
        for filed, _, manifest in candidates:
            key = (manifest['identity']['form'], filed)
            versions.setdefault(key, set()).add(manifest['identity'].get('chunks_hash'))
        ambiguous = {key for key, hashes in versions.items() if len(hashes) > 1}
        seen_filings, seen_evidence = set(), set()
        for _, identifier, manifest in sorted(candidates, reverse=True):
            checkpoint()
            identity = manifest['identity']
            if (identity['form'], identity['filing_date']) in ambiguous:
                warnings.append('Multiple cached content versions share a form/date; no version was guessed.')
                continue
            path = root / identifier / 'chunks.json'
            try:
                if path.is_symlink() or path.stat().st_size > MAX_CHUNK_BYTES:
                    warnings.append('A cached chunk file exceeded the local bound or was a link.'); continue
                rows = json.loads(path.read_text())
                if (not isinstance(rows, list) or len(rows) > MAX_CHUNKS
                        or manifest['identity'].get('chunks_hash') != manifest['meta_hash']
                        or digest(rows) != manifest['meta_hash']):
                    raise ValueError('Cached chunk checksum/count mismatch')
                scoped = [row for row in rows if allowed(row, request)]
                if not scoped:
                    continue
                accessions = {row['metadata']['accession_number'] for row in scoped}
                if len(accessions) != 1 or accessions <= seen_filings:
                    continue
                if len(seen_filings) >= request.history_limit:
                    break
                if len(chunks) + len(scoped) > MAX_CHUNKS:
                    warnings.append('Cached history exceeds the local chunk bound.'); break
                seen_filings.update(accessions)
                for row in scoped:
                    if row.get('evidence_id') and row['evidence_id'] not in seen_evidence:
                        chunks.append({**row, 'index_id': identifier}); seen_evidence.add(row['evidence_id'])
            except (OSError, ValueError, TypeError, KeyError):
                warnings.append('Some cached chunks were unavailable or invalid.')
    evidence, used = [], 0
    for index, score in bm25_rank(chunks, request.question, limit=min(40, settings.retrieval_candidates)):
        checkpoint()
        row, metadata = chunks[index], chunks[index]['metadata']
        size = len(row['text'].encode())
        if size > 8000 or used + size > settings.retrieval_max_tokens:
            warnings.append('Some evidence exceeded the context bound and was omitted.'); continue
        evidence.append(Evidence(evidence_id=row['evidence_id'], chunk_id=row['chunk_id'],
            ticker=metadata['ticker'], cik=metadata['cik'], accession_number=metadata['accession_number'],
            form=metadata['doc_type'], filing_date=metadata['filing_date'], period_end=metadata.get('report_date'),
            accepted_at=metadata.get('accepted_at'), source_url=metadata['url'], section=row['section'],
            locator=metadata['locator'], text=row['text'], retrieval_method='bm25_cached',
            scores={'bm25': score}, index_id=row['index_id']).model_dump(mode='json'))
        used += size
        if len(evidence) == request.top_k:
            break
    return {'ticker': request.ticker, 'as_of': str(request.as_of), 'status': 'complete' if evidence else 'unknown',
            'mode': 'bm25_cached', 'evidence': evidence, 'warnings': sorted(set(warnings)),
            'context_token_upper_bound': used, 'errors': []}
