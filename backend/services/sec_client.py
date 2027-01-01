# backend/services/sec_client.py
from __future__ import annotations
import requests
from backend.services.http_client import get
from backend.services.cache import remember
from typing import Any, Dict, Optional
from datetime import date
import re

class SECError(Exception):
    pass

class SECClient:
    """
    Uses SEC data APIs on data.sec.gov.
    SEC expects a descriptive User-Agent identifying your app + contact.
    """
    BASE_DATA = "https://data.sec.gov"
    TICKER_MAP_URL = "https://www.sec.gov/files/company_tickers.json"

    def __init__(self, user_agent: str, timeout: int = 30):
        if not user_agent or "@" not in user_agent:
            # not strictly required, but strongly recommended for fair access
            raise SECError("Set a descriptive SEC User-Agent like: 'StockIntel (your_email@domain.com)'")
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"})
        self.timeout = timeout

    def get_json(self, url: str) -> Any:
        r = get(url, headers=dict(self.session.headers), timeout=self.timeout)
        if not r.ok:
            raise SECError(f"HTTP {r.status_code} from SEC: {r.text[:200]}")
        return r.json()

    def ticker_to_cik(self, ticker: str) -> str:
        data = remember('sec_ticker_map', {}, lambda: self.get_json(self.TICKER_MAP_URL), ttl=86400)['value']
        t = ticker.upper()
        for _, row in data.items():
            if row.get("ticker", "").upper() == t:
                cik_int = int(row["cik_str"])
                return str(cik_int).zfill(10)  # SEC submissions use zero-padded CIK
        raise SECError(f"CIK not found for ticker={ticker}")

    def company_submissions(self, cik_padded_10: str) -> Dict[str, Any]:
        url = f"{self.BASE_DATA}/submissions/CIK{cik_padded_10}.json"
        return self.get_json(url)

    def latest_filing(self, ticker: str, form_type: str = "10-Q") -> Dict[str, Any]:
        cik = self.ticker_to_cik(ticker)
        sub = self.company_submissions(cik)

        recent = sub.get("filings", {}).get("recent", {})
        forms = recent.get("form", [])
        accession = recent.get("accessionNumber", [])
        primary_doc = recent.get("primaryDocument", [])
        filing_date = recent.get("filingDate", [])

        for i, f in enumerate(forms):
            if f in (form_type, form_type + '/A'):
                return {
                    "cik": cik,
                    "form": f,
                    "filing_date": filing_date[i],
                    "accession_number": accession[i],
                    "primary_document": primary_doc[i],
                    "report_date": (recent.get('reportDate') or [None] * len(forms))[i],
                    "accepted_at": (recent.get('acceptanceDateTime') or [None] * len(forms))[i],
                }

        raise SECError(f"No {form_type} found for {ticker}")

    def filing_history(self, ticker, forms, as_of, limit=8, archives=2):
        from backend.services.cache import normalize_ticker
        ticker = normalize_ticker(ticker)
        if not 1 <= limit <= 16 or not 0 <= archives <= 4 or set(forms) - {'10-Q', '10-Q/A', '10-K', '10-K/A'}:
            raise ValueError('Invalid history bounds/forms')
        cutoff = date.fromisoformat(str(as_of))
        if cutoff > date.today():
            raise ValueError('Future as-of')
        cik = self.ticker_to_cik(ticker)
        submission = self.company_submissions(cik)
        sources = [submission.get('filings', {}).get('recent', {})]

        def select():
            rows = {}
            for source in sources:
                for i, form in enumerate(source.get('form', [])):
                    try:
                        filed = source['filingDate'][i]
                        end = (source.get('reportDate') or [None] * len(source['form']))[i]
                        if form not in forms or date.fromisoformat(filed) > cutoff or end and date.fromisoformat(end) > cutoff:
                            continue
                        acc = source['accessionNumber'][i]
                        rows[acc] = {'ticker': ticker, 'cik': cik, 'form': form, 'filing_date': filed,
                                     'report_date': end, 'accession_number': acc, 'primary_document': source['primaryDocument'][i],
                                     'accepted_at': (source.get('acceptanceDateTime') or [None] * len(source['form']))[i]}
                    except (KeyError, IndexError, TypeError, ValueError):
                        continue
            return sorted(rows.values(), key=lambda row: (row['filing_date'], row['accession_number']), reverse=True)[:limit]

        checked = 0
        for archive in sorted(submission.get('filings', {}).get('files', []), key=lambda item: item.get('filingTo', ''), reverse=True):
            if len(select()) >= limit or checked >= archives:
                break
            if archive.get('filingFrom', '9999-12-31') > cutoff.isoformat():
                continue
            name = archive.get('name', '')
            if not re.fullmatch(r'CIK\d{10}-submissions-\d+\.json', name):
                continue
            sources.append(self.get_json(f'{self.BASE_DATA}/submissions/{name}'))
            checked += 1
        return select()

    def company_facts(self, cik):
        if not re.fullmatch(r'\d{10}', cik):
            raise ValueError('Invalid CIK')
        return self.get_json(f'{self.BASE_DATA}/api/xbrl/companyfacts/CIK{cik}.json')
