# backend/services/chunking.py
from __future__ import annotations
from dataclasses import dataclass
from typing import List
import re

@dataclass
class Chunk:
    chunk_id: str
    section: str
    start: int
    end: int
    text: str

def chunk_text(section: str, text: str, chunk_size: int = 4000, overlap: int = 400) -> List[Chunk]:
    """
    Splits text into overlapping chunks.
    chunk_size/overlap are in characters (fast + good enough for Day 4).
    """
    chunks: List[Chunk] = []
    if chunk_size <= 0 or overlap < 0 or overlap >= chunk_size:
        raise ValueError('Invalid chunk size or overlap')
    if '[TABLE ' in text:
        # Tables repeat their heading/unit rows in each continuation. General text
        # retains the legacy overlap; rows too wide to fit are explicitly bounded.
        spans = list(re.finditer(r'\[TABLE (\d+)\]\n(.*?)\n\[/TABLE \1\]', text, re.S))
        cursor = 0
        for table in spans:
            for child in chunk_text(section, text[cursor:table.start()], chunk_size, overlap):
                chunks.append(Chunk(f'{section}-{len(chunks)}', section, cursor + child.start, cursor + child.end, child.text))
            rows = table.group(2).splitlines()
            heading_count = 0
            while heading_count < len(rows) and rows[heading_count].startswith(('Table context:', 'Caption:', 'Table header:')):
                heading_count += 1
            if not heading_count:
                heading_count = min(2, len(rows))
            prefix = '\n'.join(rows[:heading_count])
            body = rows[heading_count:]
            current = prefix
            for row in body:
                # Never silently cut a numeric row. Oversized rows form their own
                # chunk and retrieval's context bound will abstain on them.
                if len(current) + len(row) + 1 > chunk_size and current != prefix:
                    chunks.append(Chunk(f'{section}-{len(chunks)}', section, table.start(), table.end(), current))
                    current = prefix
                current += '\n' + row
            if current.strip():
                chunks.append(Chunk(f'{section}-{len(chunks)}', section, table.start(), table.end(), current))
            cursor = table.end()
        if spans:
            for child in chunk_text(section, text[cursor:], chunk_size, overlap):
                chunks.append(Chunk(f'{section}-{len(chunks)}', section, cursor + child.start, cursor + child.end, child.text))
            return chunks
    n = len(text)
    i = 0
    idx = 0
    while i < n:
        j = min(i + chunk_size, n)
        chunk_str = text[i:j].strip()
        if chunk_str:
            chunks.append(
                Chunk(
                    chunk_id=f"{section}-{idx}",
                    section=section,
                    start=i,
                    end=j,
                    text=chunk_str,
                )
            )
            idx += 1
        if j == n:
            break
        i = max(0, j - overlap)
    return chunks
