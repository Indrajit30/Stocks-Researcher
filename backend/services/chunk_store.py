# backend/services/chunk_store.py
from __future__ import annotations
import json
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from backend.services.cache import digest
from backend.services.vector_index import _paths

INDEX_DIR = Path("data/index")

def load_chunk_meta(ticker: str, form: str, filing_date: str, index_id=None) -> List[Dict]:
    if index_id:
        import re
        if not re.fullmatch(r'[0-9a-f]{64}', index_id):
            raise ValueError('Invalid index identifier')
        root = INDEX_DIR / index_id
        manifest = json.loads((root / 'manifest.json').read_text())
        identity = manifest['identity']
        if (identity['ticker'], identity['form'], identity['filing_date']) != (ticker.upper(), form, filing_date):
            raise ValueError('Evidence scope mismatch')
        chunks = json.loads((root / 'chunks.json').read_text())
        if digest(chunks) != manifest['meta_hash']:
            raise ValueError('Evidence checksum mismatch')
        return chunks
    _, path = _paths(ticker, form, filing_date)
    if not path.exists():
        return []
    return json.loads(path.read_text())

def get_chunk_by_id(
    ticker: str, form: str, filing_date: str, chunk_id: str, index_id=None
) -> Optional[Dict]:
    meta = load_chunk_meta(ticker, form, filing_date, index_id)
    for ch in meta:
        if ch.get("chunk_id") == chunk_id:
            return ch
    return None
