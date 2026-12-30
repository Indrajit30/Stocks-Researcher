"""Versioned local ingestion shared by report requests; no scheduler required."""
from backend.services.cache import remember
from backend.services.chunking import chunk_text
from backend.services.config import settings
from backend.services.filings import filing_from_metadata
from backend.services.html_to_text import html_to_clean_text
from backend.services.sectioner import split_into_sections
from backend.services.telemetry import timed


def ingest(meta):
    filing = filing_from_metadata(meta)
    identity = {'accession': filing['accession_number'], 'content_hash': filing['content_hash'],
                'parser': settings.parser_version, 'chunker': settings.chunk_version}

    def parse():
        with timed('parsing_chunking'):
            clean = html_to_clean_text(filing['html'])
            sections = split_into_sections(clean)
            chunks = []
            for section, text in sections.items():
                for chunk in chunk_text(section, text):
                    chunks.append({'chunk_id': chunk.chunk_id, 'section': section, 'text': chunk.text,
                                   'start': chunk.start, 'end': chunk.end,
                                   'metadata': {'doc_type': filing['form'], 'filing_date': filing['filing_date'],
                                                'report_date': filing.get('report_date'), 'url': filing['url'],
                                                'accession_number': filing['accession_number']}})
            if not chunks:
                raise ValueError('No filing chunks')
            return {'sections': sections, 'chunks': chunks, 'clean_chars': len(clean)}
    with timed('ingestion'):
        entry = remember('filing_parsed', identity, parse)
        parsed = entry['value']
    return {'filing': {k: v for k, v in filing.items() if k != 'html'},
            'chunks': parsed['chunks'], 'identity': identity, 'clean_chars': parsed['clean_chars'],
            'sections_found': list(parsed['sections']), 'cache_status': entry['_cache_status']}
