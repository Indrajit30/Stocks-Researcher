"""Check metadata separately from downloading immutable accession content."""
import os
import re
from urllib.parse import urlsplit

from backend.services.cache import digest, normalize_ticker, remember
from backend.services.config import settings
from backend.services.http_client import get
from backend.services.sec_client import SECClient
from backend.services.telemetry import timed


def latest_metadata(ticker, form_type='10-Q', refresh=False):
    ticker = normalize_ticker(ticker)
    if form_type not in ('10-Q', '10-K', '10-Q/A', '10-K/A', '8-K'):
        raise ValueError('Unsupported filing form')
    ua = os.getenv('SEC_USER_AGENT', 'StockIntel (your_email@example.com)')
    with timed('sec_metadata'):
        return remember('filing_metadata', {'ticker': ticker, 'form': form_type},
                        lambda: SECClient(ua).latest_filing(ticker, form_type=form_type),
                        ttl=settings.filing_check_ttl, refresh=refresh)


def filing_from_metadata(meta):
    row = meta['value']
    accession = row['accession_number']
    cik = str(int(row['cik']))
    document = row['primary_document']
    if not re.fullmatch(r'[A-Za-z0-9_./-]+', document) or '..' in document or document.startswith('/') or urlsplit(document).scheme:
        raise ValueError('Invalid SEC primary document')
    if not accession.replace('-', '').isdigit():
        raise ValueError('Invalid SEC accession')
    url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}/{document}"

    def download():
        with timed('sec_download'):
            html = get(url, headers={'User-Agent': os.getenv('SEC_USER_AGENT', '')}).text
        if not html.strip():
            raise ValueError('Empty filing')
        return {**row, 'url': url, 'html': html, 'content_hash': digest(html)}
    return remember('filing_raw', {'accession': accession, 'url': url}, download)['value']


def get_latest_filing_html(ticker, form_type='10-Q', refresh=False):
    return filing_from_metadata(latest_metadata(ticker, form_type, refresh))
