"""Content-addressed FAISS storage. Commit manifest last, under a per-key lock."""
import json
import time
from pathlib import Path

import faiss
import numpy as np

from backend.services.cache import atomic_write, digest, key_lock, normalize_ticker, safe_component
from backend.services.config import settings
from backend.services.embeddings import EmbeddingsClient
from backend.services.telemetry import current_trace, timed

INDEX_DIR = Path('data/index')


def _paths(ticker, form, filing_date):
    name = f"{normalize_ticker(ticker)}_{safe_component(form.replace('/', '_'))}_{safe_component(filing_date)}"
    return INDEX_DIR / f'{name}.faiss', INDEX_DIR / f'{name}.meta.json'


def index_identity(ticker, form, filing_date, chunks):
    return {'ticker': normalize_ticker(ticker), 'form': form, 'filing_date': filing_date,
            'chunks_hash': digest(chunks), 'parser': settings.parser_version,
            'chunker': settings.chunk_version, 'embedding_model': settings.embedding_model,
            'dimensions': settings.embedding_dimensions, 'format': 'faiss-ip-v2'}


def build_or_load_index(ticker, form, filing_date, chunks, force_rebuild=False):
    identity = index_identity(ticker, form, filing_date, chunks)
    version = digest(identity)
    root = INDEX_DIR / version
    with key_lock(f'index_{version}.json'):
        with timed('index_read_build'):
            try:
                manifest = json.loads((root / 'manifest.json').read_text())
                index_bytes = (root / 'index.faiss').read_bytes()
                meta = json.loads((root / 'chunks.json').read_text())
                trace = current_trace.get()
                needs_force = force_rebuild and (trace is None or manifest.get('built_at', 0) < trace.started_wall)
                if needs_force or manifest['identity'] != identity or digest(meta) != manifest['meta_hash']:
                    raise ValueError('Rebuild required')
                if digest(index_bytes.hex()) != manifest['index_hash']:
                    raise ValueError('Index checksum mismatch')
                index = faiss.deserialize_index(np.frombuffer(index_bytes, dtype='uint8'))
                if index.d != settings.embedding_dimensions or index.ntotal != len(meta):
                    raise ValueError('Index dimensions/count mismatch')
                if current_trace.get():
                    current_trace.get().event('index', cache='hit', index_id=version)
                return index, meta
            except (OSError, ValueError, KeyError, RuntimeError):
                pass
            if not chunks:
                raise ValueError('Cannot index empty chunks')
            embeddings = EmbeddingsClient().embed_texts([c['text'] for c in chunks])
            vectors = np.array(embeddings, dtype='float32')
            if vectors.ndim != 2 or vectors.shape != (len(chunks), settings.embedding_dimensions) or not np.isfinite(vectors).all():
                raise ValueError('Invalid embedding vectors')
            faiss.normalize_L2(vectors)
            index = faiss.IndexFlatIP(vectors.shape[1])
            index.add(vectors)
            index_bytes = faiss.serialize_index(index).tobytes()
            atomic_write(root / 'index.faiss', index_bytes)
            atomic_write(root / 'chunks.json', json.dumps(chunks).encode())
            atomic_write(root / 'manifest.json', json.dumps({'identity': identity, 'meta_hash': digest(chunks),
                                                            'index_hash': digest(index_bytes.hex()), 'built_at': time.time()}).encode())
            # Legacy chunk endpoint can still resolve reports lacking the new index_id.
            _, old_meta = _paths(ticker, form, filing_date)
            atomic_write(old_meta, json.dumps(chunks).encode())
            if current_trace.get():
                current_trace.get().event('index', cache='rebuild' if force_rebuild else 'miss', index_id=version)
            return index, chunks


def search_index(index, meta, query_embedding, top_k=6):
    with timed('retrieval'):
        query = np.array([query_embedding], dtype='float32')
        if query.shape[1] != index.d or not np.isfinite(query).all():
            raise ValueError('Invalid query embedding')
        faiss.normalize_L2(query)
        scores, ids = index.search(query, top_k)
        return [{'score': float(score), 'chunk_id': meta[idx]['chunk_id'], 'section': meta[idx]['section'],
                 'text': meta[idx]['text']} for score, idx in zip(scores[0], ids[0]) if idx >= 0]
